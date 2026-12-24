"""插件注入段的来源识别与停用检查。

宿主不会告诉本插件「这一段是哪个插件加的」。只改本插件、不动宿主时，能自动认出
归属的办法是：第一次见到某个段名时，去其它已安装插件的文件里找这个字面量。恰好
只有一个插件写了它，才把那个插件记成来源；找不到或有多处重名就不认主，也不清理。

认主后，每次处理回复或打开提示词页时顺手查来源插件还开着没：停用或卸载了就由
PluginSegCards 的清理事务删掉它的登记和所有已保存布局里的同名旧卡（先双备份、
校验、失败回滚）。插件重新启用并再次注入时，会自动重新登记建卡。
"""

from __future__ import annotations

import ast
import io
import os
import re
import time
import tokenize
from pathlib import Path

from core.logging_manager import get_logger

logger = get_logger("multi_decision", "orange")

#: 只扫可能写着段名的代码/配置文件，不扫二进制。
SCAN_EXTS = frozenset({
    ".py", ".json", ".yaml", ".yml", ".toml", ".ini", ".txt",
    ".js", ".ts", ".vue", ".html",
})
#: 缓存、测试、备份、虚拟环境里的同名文字不算来源。
SKIP_DIRS = frozenset({
    "__pycache__", ".git", ".svn", "node_modules", "tests", "test",
    "backups", "backup", "tmp", ".venv", "venv",
})
MAX_FILE_BYTES = 1024 * 1024
MAX_FILES_PER_PLUGIN = 500
#: 认不到主时缓存多久（秒）；插件列表变化会立即失效重扫。
SCAN_TTL = 600


def _literal_pattern(name):
    """按完整段名匹配，避免 my_aiimg_progress 撞上 aiimg_progress。"""
    return re.compile(r"(?<![A-Za-z0-9_.:-])" + re.escape(str(name)) + r"(?![A-Za-z0-9_.:-])")


_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", None)


def _string_literal_value(raw):
    """去前缀与引号，拿到字符串 token 的正文（f-string / 普通串都按正文匹配）。"""
    text = str(raw or "")
    m = re.match(r"(?is)^[rubfRUBF]{0,3}(?P<quote>'''|\"\"\"|'|\")(?P<body>.*)(?P=quote)$", text)
    return m.group("body") if m else text


def _python_string_values(text):
    """取 Python 源码里真正的非 docstring 字符串常量；COMMENT 等一律忽略。

    先用 ast.parse 精确跳过模块 / 类 / 函数体首条纯字符串表达式的 docstring，
    再收集其余 Constant 字符串（f-string 里的字面片段也是 Constant）；只有语法
    不完整等解析失败时才回退 tokenize，仍失败返回 None 交调用方扫全文。
    """
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return _python_tokenize_values(text)
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            first = body[0] if body else None
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                skip.add(id(first.value))
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in skip]


def _python_tokenize_values(text):
    """语法解析失败时的词法兜底：取 STRING token 正文与 f-string 片段。"""
    values = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.STRING:
                values.append(_string_literal_value(tok.string))
            elif _FSTRING_MIDDLE is not None and tok.type == _FSTRING_MIDDLE:
                values.append(tok.string)
    except Exception:
        # 语法不完整 / 编码异常：交给调用方回退到原文本扫描，绝不因为认主把回复打崩。
        return None
    return values


class PluginSegOwners:
    """找段名的来源插件，并判断来源插件是否还启用。"""

    def __init__(self, cards):
        self.cards = cards
        self._cache = {}

    # ---------- 宿主插件信息（duck typing；拿不到就什么都不做） ----------

    def _plugin(self):
        return getattr(getattr(self.cards, "layouts", None), "plugin", None)

    def manager(self):
        ctx = getattr(self._plugin(), "ctx", None)
        return getattr(ctx, "plugin_mgr", None)

    def _self_ids(self, mgr):
        plugin = self._plugin()
        ids = set()
        mod = str(getattr(type(plugin), "__module__", "") or "")
        fn = getattr(mgr, "get_plugin_id_for_module", None) if mgr is not None else None
        if callable(fn) and mod:
            try:
                got = fn(mod)
                if got:
                    ids.add(str(got))
            except Exception:
                logger.debug("[multi-decision] 查本插件 ID 失败", exc_info=True)
        for attr in ("plugin_id", "plugin_name"):
            got = getattr(plugin, attr, None)
            if isinstance(got, str) and got.strip():
                ids.add(got.strip())
        # 插件根目录名通常就是插件 ID；隔离测试目录名不同时，下面还会按路径排除本插件。
        ids.add(Path(__file__).resolve().parent.parent.name)
        return ids

    def _installed(self, mgr):
        """已安装插件 {id: 根目录}（排除自己）；拿不到列表时返回 None。"""
        fn = getattr(mgr, "list_plugins", None)
        if not callable(fn):
            return None
        try:
            rows = list(fn() or ())
        except Exception:
            logger.debug("[multi-decision] 读取已安装插件列表失败", exc_info=True)
            return None
        self_ids = self._self_ids(mgr)
        self_root = Path(__file__).resolve().parent.parent
        out = {}
        for info in rows:
            if isinstance(info, dict):
                pid = info.get("plugin_id") or info.get("id") or ""
            else:
                pid = getattr(info, "plugin_id", "") or getattr(info, "id", "")
            pid = str(pid or "").strip()
            if not pid or pid in self_ids:
                continue
            root = self._plugin_root(mgr, pid)
            if root is not None:
                try:
                    resolved = root.resolve()
                    if resolved == self_root or self_root in resolved.parents:
                        continue
                except OSError:
                    pass
            out[pid] = root
        return out

    @staticmethod
    def _plugin_root(mgr, pid):
        for name in ("get_plugin_module_path", "get_plugin_module_dir"):
            fn = getattr(mgr, name, None)
            if not callable(fn):
                continue
            try:
                got = fn(pid)
            except Exception:
                got = None
            if got:
                return Path(got)
        return None

    # ---------- 扫描认主 ----------

    @staticmethod
    def _iter_files(root):
        if root is None:
            return
        count = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames
                if d.lower() not in SKIP_DIRS and not d.startswith(".")
            )
            for filename in sorted(filenames):
                if os.path.splitext(filename)[1].lower() not in SCAN_EXTS:
                    continue
                path = Path(dirpath) / filename
                try:
                    if path.stat().st_size > MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                count += 1
                if count > MAX_FILES_PER_PLUGIN:
                    return
                yield path

    def _scan_plugin(self, root, pattern):
        for path in self._iter_files(root):
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if path.suffix.lower() == ".py":
                values = _python_string_values(text)
                if values is None:
                    # tokenize 失败才回退全文（含注释）扫描，保持容错。
                    if pattern.search(text):
                        return True
                elif any(pattern.search(value) for value in values):
                    return True
            elif pattern.search(text):
                return True
        return False

    def enabled_signature(self, mgr, installed=None):
        """当前已启用插件集合；缓存 / 负缓存按它失效，插件启停立即重算。"""
        fn = getattr(mgr, "is_plugin_enabled", None)
        if not callable(fn):
            return ()
        if installed is None:
            installed = self._installed(mgr)
            if installed is None:
                return ()
        enabled = []
        for pid in sorted(installed):
            try:
                if fn(pid) is not False:
                    enabled.append(pid)
            except Exception:
                # 查不到状态时按「未明确停用」处理，与 is_plugin_enabled(...) is not False 同口径。
                enabled.append(pid)
        return tuple(enabled)

    def _scan(self, name, installed):
        try:
            pattern = _literal_pattern(name)
        except re.error:
            return ""
        hits = []
        for pid in sorted(installed):
            root = installed.get(pid)
            if root is None:
                continue
            if self._scan_plugin(root, pattern):
                hits.append(pid)
                if len(hits) > 1:
                    return ""
        return hits[0] if len(hits) == 1 else ""

    def resolve(self, reg, names=None):
        """给还没有 owner 的登记段补来源并写回登记表；只是补信息，不改卡片。"""
        mgr = self.manager()
        if mgr is None or reg is None:
            return {}
        installed = self._installed(mgr)
        if installed is None:
            return {}
        try:
            todo = [str(n) for n in (names if names is not None else reg.names())]
        except Exception:
            logger.debug("[multi-decision] 读取待认主的注入段失败", exc_info=True)
            return {}
        todo = [n for n in todo
                if n and not str((reg.info(n) or {}).get("owner") or "").strip()]
        if not todo:
            return {}
        sig = (tuple(sorted((pid, str(root or "")) for pid, root in installed.items())),
               self.enabled_signature(mgr, installed))
        now = time.time()
        found, changed = {}, False
        for name in todo:
            cached = self._cache.get(name)
            if cached and cached.get("sig") == sig and now - float(cached.get("at") or 0) < SCAN_TTL:
                owner = str(cached.get("owner") or "")
            else:
                owner = self._scan(name, installed)
                self._cache[name] = {"owner": owner, "at": now, "sig": sig}
            if not owner:
                continue
            try:
                if reg.set_owner(name, owner, save=False):
                    changed = True
                found[name] = owner
            except Exception:
                logger.debug("[multi-decision] 记录插件注入段来源失败：%s", name, exc_info=True)
        if changed:
            try:
                if not reg.save():
                    logger.warning("[multi-decision] 插件注入段来源记录落盘失败，下次再认")
            except Exception:
                logger.warning("[multi-decision] 插件注入段来源记录落盘失败，下次再认", exc_info=True)
        return found

    # ---------- 查来源插件是否还开着 ----------

    @staticmethod
    def _plugin_disabled(mgr, owner, installed):
        """来源插件停用或卸载返回 True；确认不了（方法缺失/报错）返回 False，不乱清。"""
        if owner in installed:
            try:
                enabled = mgr.is_plugin_enabled(owner)
            except Exception:
                logger.debug("[multi-decision] 查来源插件开关失败：%s", owner, exc_info=True)
                return False
            if enabled is False:
                return True
            info_fn = getattr(mgr, "get_plugin_info", None)
            if callable(info_fn):
                try:
                    info = info_fn(owner)
                except Exception:
                    info = None
                if info is not None and str(getattr(info, "status", "") or "") == "disabled":
                    return True
            return False
        # 不在已安装列表里：再确认一次确实卸载了，避免列表暂时不全时误删。
        has = getattr(mgr, "has_plugin", None)
        if callable(has):
            try:
                if has(owner):
                    return False
            except Exception:
                logger.debug("[multi-decision] 查来源插件是否安装失败：%s", owner, exc_info=True)
                return False
        info_fn = getattr(mgr, "get_plugin_info", None)
        if callable(info_fn):
            try:
                if info_fn(owner) is not None:
                    return False
            except Exception:
                logger.debug("[multi-decision] 查来源插件信息失败：%s", owner, exc_info=True)
                return False
        return True

    def disabled_names(self, reg, protect=()):
        """来源插件已停用或已卸载的登记段名；本轮仍出现的段名放在 protect 里不动。"""
        mgr = self.manager()
        if mgr is None or reg is None:
            return []
        installed = self._installed(mgr)
        if installed is None:
            return []
        keep = {str(x) for x in (protect or ())}
        try:
            names = list(reg.names())
        except Exception:
            logger.debug("[multi-decision] 读取插件注入段清单失败", exc_info=True)
            return []
        out = []
        for name in names:
            if name in keep:
                continue
            item = reg.info(name) or {}
            owner = str(item.get("owner") or "").strip()
            if not owner:
                continue
            if self._plugin_disabled(mgr, owner, installed):
                out.append(name)
        return out
