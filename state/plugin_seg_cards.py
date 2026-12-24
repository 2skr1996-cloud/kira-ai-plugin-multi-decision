"""插件注入段：发现、建卡、取正文、原样放回。

用户 m20722 / m23037 / m09699：别的插件往 system_prompt / user_prompt 里塞的段，
第一次见到就登记（见 state/plugin_segs.py），布局侧据此自动补一张只读卡；装配时
两侧都按布局放回本轮原始 Prompt，user 插件段排在整批窗口消息之后。

这里只放「跟布局无关」的那部分——判据、发现、建卡、取样本、拼 part、收集原始对象。
真正插进 _render / apply_reply 的分支仍留在 prompt_layout.py：它们要动 parts 列表
和 request.system_prompt，属于布局装配本身。
"""

import copy
import os
import time

from core.logging_manager import get_logger

from .plugin_segs import FRAMEWORK_NAMES, MAX_SEGS, STALE_DAYS
from .plugin_seg_owners import PluginSegOwners
from .sids import normalize_sid
from .subagent_reply_modules import PRESET_LIST_MODULE, RETIRED_SYSTEM_MODULES

logger = get_logger("multi_decision", "orange")


class PluginSegCards:
    """挂在 PromptLayouts 上，借用它的 plugin / _sources / _applied / _text。"""

    def __init__(self, layouts):
        self.layouts = layouts
        self.owners = PluginSegOwners(self)

    # ---------- 判据 ----------

    def registry(self):
        """登记清单（state/plugin_segs.py 的 PluginSegs）；插件没挂上时是 None。"""
        return getattr(self.layouts.plugin, "plugin_segs", None)

    def is_known(self, name):
        """用户 m20722：这个名字是不是已经建过卡的插件注入段。"""
        reg = self.registry()
        if reg is None:
            return False
        try:
            return str(name or "") in reg.names()
        except Exception:
            logger.exception("[multi-decision] 读插件注入段清单失败，按未知段处理")
            return False

    @staticmethod
    def is_framework(name):
        """用户 m20722：框架自己的段名——按布局走，不在布局里就照旧丢。"""
        return str(name or "") in FRAMEWORK_NAMES

    def owns_system(self, name):
        name = str(name or "").strip()
        # R54（G1）：工具说明并回 tools 段后，旧稿里的 tools_advice 也是本插件自己的
        # 内部段——既不算插件注入，也不该由别人的布局接回 system。
        if name == "tools_advice":
            return True
        if name == PRESET_LIST_MODULE or name in RETIRED_SYSTEM_MODULES:
            return True
        reg = getattr(self.layouts.plugin, "prompt_modules", None)
        location = getattr(reg, "location", None)
        return callable(location) and location(name) == "system"

    # ---------- 发现 ----------

    @staticmethod
    def _own_ids(request):
        """本插件在 apply_reply / finalize 里自己建的 Prompt 对象身份（R54 · G1）。"""
        ids = getattr(request, "_mdp_own_prompt_ids", None)
        return ids if isinstance(ids, (set, frozenset)) else ()

    def note(self, request):
        """用户 m20722：把这一轮不认识的段名记进清单，布局侧据此补卡。

        用户 m23037：system_prompt 与 user_prompt 都扫——Alife 的记忆块塞在 user_prompt
        里，以前只认 system，所以页面上一直看不见它。位置分开记，卡片才知道去哪儿找正文。

        用户 2026-12-17：先给已经在清单里的段续上 last_seen，再处理新段；满 64 个且
        有超过 30 天没出现的旧段时，最旧的旧段连同已保存布局里的旧卡一起清掉。
        """
        reg = self.registry()
        if reg is None:
            return
        entries = []
        own = self._own_ids(request)
        for attr, loc in (("system_prompt", "system"), ("user_prompt", "user")):
            for p in getattr(request, attr, []) or []:
                # 自家造的 tools / persona / module Prompt 不是别的插件注入段。
                if id(p) in own:
                    continue
                name = str(getattr(p, "name", "") or "")
                if self.owns_system(name) or not reg.is_plugin_name(name):
                    continue
                try:
                    body = self.layouts._text(p)
                except Exception:
                    body = ""
                # 用户 m09215：正文样本一起记下来，预览换会话时才有东西顶位。
                entries.append((name, loc, body))
        if not entries:
            self.sweep_disabled()
            return
        try:
            known = set(reg.names())
        except Exception:
            logger.exception("[multi-decision] 读插件注入段清单失败，本轮按首次见到处理")
            known = set()
        # 已经在清单里的段先续期：同一轮里仍出现的旧段不能被当成「超过 30 天没出现」清掉。
        for name, loc, body in entries:
            if name in known:
                reg.note(name, len(body), loc, body)
        seen = {name for name, _, _ in entries}
        for name, loc, body in entries:
            if name in known:
                continue
            self._note_new(reg, seen, name, loc, body)
        self.sweep_disabled(protect=seen)

    def _note_new(self, reg, seen, name, loc, body):
        """登记新段；满额且有足够旧段可清时，先清最旧旧段和旧卡再登记。"""
        try:
            if name in set(reg.names()):
                reg.note(name, len(body), loc, body)
                return
            active = len(reg.names())
        except Exception:
            logger.exception("[multi-decision] 读插件注入段清单失败，按首次见到处理")
            reg.note(name, len(body), loc, body)
            return
        if active < MAX_SEGS:
            reg.note(name, len(body), loc, body)
            return
        try:
            stale = reg.stale_names(protect=seen | {name})
        except Exception:
            logger.exception("[multi-decision] 查找可清理旧插件注入段失败，按原逻辑保留")
            stale = []
        need = active - MAX_SEGS + 1
        if len(stale) >= need:
            if self._cleanup_and_add(reg, stale[:need], (name, loc, body)):
                return
        # 没有足量旧段可清，或清理失败：保持原有兜底——只警告、不建卡。
        reg.note(name, len(body), loc, body)

    def sweep_disabled(self, protect=()):
        """来源插件停用或卸载后，清掉它的登记与所有布局里的同名旧卡。

        下一轮回复（note）和打开提示词页/装配布局（ensure_cards）都会顺手检查；
        认主失败、插件管理器拿不到或清理失败时一律保持原样。
        """
        reg = self.registry()
        if reg is None:
            return []
        # R54（G1）：历史上被误登记成插件注入的内部保留名（例如 tools_advice）也要
        # 走同一套双备份清理；它们不是用户模块，不能被 protect 挡住。
        invalid = self._invalid_registry_names(reg)
        evict = []
        try:
            self.owners.resolve(reg)
            evict = list(self.owners.disabled_names(reg, protect=protect))
        except Exception:
            logger.exception("[multi-decision] 检查插件注入段来源失败，保持原样")
        for name in invalid:
            if name not in evict:
                evict.append(name)
        if not evict:
            return []
        if not self._cleanup(reg, evict):
            return []
        return evict

    @staticmethod
    def _invalid_registry_names(reg):
        """plugin_segs.json 里不再属于合法插件段的已落盘条目（含旧 tools_advice）。"""
        try:
            data = getattr(reg, "_data", None)
            segs = data.get("segs") if isinstance(data, dict) else None
            if not isinstance(segs, dict):
                return []
            out = []
            for key, value in segs.items():
                stored = value.get("name") if isinstance(value, dict) else key
                if not reg.is_plugin_name(key) or not reg.is_plugin_name(stored):
                    out.append(str(key))
            return list(dict.fromkeys(out))
        except Exception:
            logger.debug("[multi-decision] 检查插件注入段旧登记失败", exc_info=True)
            return []

    def _cleanup_and_add(self, reg, evict_names, entry):
        """满额清理：先双备份，再删旧登记/旧卡并登记新段，写盘失败回滚。"""
        return self._cleanup(reg, evict_names, add_entry=entry)

    def _cleanup(self, reg, evict_names, add_entry=None):
        """清理旧登记与所有布局里的同名旧卡；先双备份校验，写盘失败回滚。"""
        layouts = self.layouts
        paths = [p for p in (getattr(reg, "path", None), getattr(layouts, "path", None))
                 if p is not None]
        snap_reg = copy.deepcopy(reg._data)
        owner_ids = sorted({str((reg.info(n) or {}).get("owner") or "") for n in evict_names} - {""})
        existed, originals, backups = {}, {}, []
        try:
            for path in paths:
                existed[path] = path.is_file()
                if existed[path]:
                    originals[path] = path.read_bytes()
            backups = self._backup_cleanup_files(paths, originals)
            if reg.drop_names(evict_names) != list(evict_names):
                raise OSError("要清理的旧段已变化")
            if add_entry is not None:
                name, loc, body = add_entry
                if not reg.note(name, len(body), loc, body, save=False):
                    raise OSError("清理后新段仍未登记")
            new_layouts, removed_cards = self._without_plugin_seg_cards(layouts._data, evict_names)
            if not reg.save():
                raise OSError("插件注入段清单写入失败")
            if removed_cards:
                layouts._write(layouts.path, new_layouts)
        except Exception as exc:
            reg._data = snap_reg
            self._restore_cleanup_files(paths, existed, originals)
            logger.warning("[multi-decision] 插件注入段自动清理失败，保留原登记和旧卡：%s",
                           exc, exc_info=True)
            return False
        if removed_cards:
            layouts._data = new_layouts
        if add_entry is not None:
            logger.info("[multi-decision] 插件注入段已满 %d 个，自动清理 %d 个超过 %d 天没出现的旧段（%s）；%s 已登记；备份：%s",
                        MAX_SEGS, len(evict_names), STALE_DAYS, "、".join(evict_names), add_entry[0],
                        "、".join(str(b) for b in backups))
        else:
            logger.info("[multi-decision] 来源插件（%s）已停用或卸载，自动清理 %d 个插件注入段（%s）；备份：%s",
                        "、".join(owner_ids) or "未知", len(evict_names), "、".join(evict_names),
                        "、".join(str(b) for b in backups))
        return True

    @staticmethod
    def _backup_cleanup_files(paths, originals):
        """清理前备份 plugin_segs.json 与 prompt_layouts.json；校验不过就中止。"""
        stamp = str(time.time_ns())
        made = []
        try:
            for path in paths:
                if path not in originals:
                    continue
                original = originals[path]
                backup = path.with_name(f"{path.name}.before-cleanup-{stamp}.bak")
                with backup.open("xb") as fp:
                    made.append(backup)
                    fp.write(original)
                if backup.read_bytes() != original:
                    raise OSError("备份校验失败：%s" % backup)
            for path, original in originals.items():
                if not path.is_file() or path.read_bytes() != original:
                    raise OSError("清理前原文件已变化：%s" % path)
            return made
        except Exception:
            for backup in made:
                try:
                    backup.unlink()
                except OSError:
                    pass
            raise

    @staticmethod
    def _without_plugin_seg_cards(data, names):
        """返回删掉指定旧段卡片后的布局数据；不动其它模块与其它段。"""
        target = {str(n) for n in (names or ()) if str(n)}
        layouts = data.get("layouts") if isinstance(data, dict) else None
        if not target or not isinstance(layouts, dict):
            return data, 0
        removed, changed = 0, False
        new_layouts = {}
        for scope, per_kind in layouts.items():
            if not isinstance(per_kind, dict):
                new_layouts[scope] = per_kind
                continue
            new_kinds = {}
            for kind, doc in per_kind.items():
                if isinstance(doc, dict) and isinstance(doc.get("modules"), list):
                    mods = doc["modules"]
                    kept = [m for m in mods if not (
                        isinstance(m, dict)
                        and str(m.get("type") or "") == "plugin_seg"
                        and str(m.get("key") or "") in target)]
                    if len(kept) != len(mods):
                        doc = dict(doc)
                        doc["modules"] = kept
                        removed += len(mods) - len(kept)
                        changed = True
                new_kinds[kind] = doc
            new_layouts[scope] = new_kinds
        if not changed:
            return data, 0
        out = dict(data)
        out["layouts"] = new_layouts
        return out, removed

    @staticmethod
    def _restore_cleanup_files(paths, existed, originals):
        for path in paths:
            if not existed.get(path):
                if path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        logger.exception("[multi-decision] 回滚新建文件失败：%s", path)
                continue
            original = originals.get(path)
            if original is None:
                continue
            try:
                if not path.is_file() or path.read_bytes() != original:
                    PluginSegCards._write_bytes_atomic(path, original)
            except Exception:
                logger.exception("[multi-decision] 回滚插件注入段清理文件失败：%s", path)

    @staticmethod
    def _write_bytes_atomic(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".restore-{os.getpid()}-{time.time_ns()}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def note_late(self, sid):
        """用户 m09537：响应时再扫一遍段名。

        排在咱们后面跑的插件，注入的段在钩子那一刻还看不见；等模型回话时
        request 上已经是最终形态，这时候补扫一次，卡片下一轮就能出现。
        """
        got = self.layouts._applied.get(normalize_sid(sid))
        if not got:
            return
        try:
            # note() 内部按 request._mdp_own_prompt_ids 跳过自家 Prompt；这里仍然
            # 走同一入口，避免响应时把本插件刚造的 tools 段当成插件注入。
            self.note(got[0])
        except Exception:
            logger.debug("[multi-decision] 响应时补扫插件注入段失败", exc_info=True)

    # ---------- 建卡 ----------

    def ensure_cards(self, kind, doc):
        """用户 m20722：别的插件注入过的段，各补一张只读卡。

        名字来自 plugin_segs.json（第一次见到时登记）。已经有的卡保留——用户挪过的位置
        不动；新卡按登记顺序接在「工具说明」后面，跟记忆插件那张卡同一处。

        用户 m23037：注入在 user_prompt 里的段（Alife 的记忆块）也建卡，但位置不一样——
        它们跟动态段一样拼在本轮消息里，所以排在动态段前面，不跟 system 那批挤在一起。
        """
        # 打开提示词页/每次装配前，先把来源插件已停用或卸载的旧段和旧卡清掉。
        gone = self.sweep_disabled()
        if gone:
            wrapped = {"layouts": {"_": {"_": doc}}}
            pruned, _removed = self._without_plugin_seg_cards(wrapped, gone)
            doc = pruned["layouts"]["_"]["_"]
        # 延迟导入：prompt_layout 在模块级 import 本文件，这里再在模块级反向 import 会成环。
        from .prompt_layout import module, type_label

        # 用户 m09986 第 7 条：决策也建卡，默认关着——那一路请求是插件自己拼的，
        # 没有别的插件往里注入，卡片里放的是上一次抓到的正文；要不要让判断模型看见由用户决定。
        # 用户本轮图4：JEV 提示词不注入插件——JEV 布局不建卡，旧布局里已有的也读时摘掉。
        # 用户 m10826：位置照登记表走，不再一律塞进 system——回复那边怎么分，这两路就怎么分。
        default_on = kind == "reply"
        if not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        if kind == "jev":
            kept = [m for m in mods
                    if not (isinstance(m, dict) and str(m.get("type") or "") == "plugin_seg")]
            if len(kept) == len(mods):
                return doc
            out = dict(doc)
            out["modules"] = kept
            return out
        # 用户 m11246：输出格式拆成 format:struct 这类块以后，登记表曾把框架自己的提示词块
        # 当成插件注入段，布局里于是多出一排「插件注入 · format:*」卡。它们不是插件段——
        # 读的时候直接丢掉（只读迁移，不回写盘），登记表那边也不再收 format:* 名字。
        cleaned = [m for m in mods
                   if not (isinstance(m, dict) and str(m.get("type") or "") == "plugin_seg"
                           and str(m.get("key") or "").startswith("format:"))]
        dropped = len(cleaned) != len(mods)
        mods = cleaned
        reg = self.registry()
        if reg is None:
            return doc
        try:
            wanted = []
            for name in reg.names():
                if not name or self.owns_system(name):
                    continue
                info = reg.info(name) or {}
                loc = "user" if str(info.get("location") or "").strip().lower() == "user" else "system"
                wanted.append((name, loc))
        except Exception:
            logger.exception("[multi-decision] 取插件注入段清单失败，布局按原样")
            return doc
        if not wanted and not dropped:
            return doc
        locs = dict(wanted)
        # 已有卡：注入位置跟着清单走（插件改了实现时卡片要跟着换），其余字段一律不动。
        rest = []
        moved_sys, moved_user = [], []
        for m in mods:
            if isinstance(m, dict) and str(m.get("type") or "") == "plugin_seg":
                want = locs.get(str(m.get("key") or ""))
                if want and str(m.get("location") or "system") != want:
                    # 用户 m10826：位置真的变了就顺手挪到对应那一侧——以前决策/JEV 一律按
                    # system 排，现在按登记表分，老卡不能留在原地（JEV 那三张原本落在动态段后面）。
                    m = dict(m, location=want)
                    (moved_user if want == "user" else moved_sys).append(m)
                    continue
            rest.append(m)
        # 用户 m10826：算「已经有卡」要看原清单——位置变了的卡已经从 rest 里摘出去等着重排，
        # 拿 rest 算会把它当成缺卡，同一段建出第二张。
        have = {str(m.get("key") or "") for m in mods
                if isinstance(m, dict) and str(m.get("type") or "") == "plugin_seg"}
        missing = [(n, loc) for n, loc in wanted if n not in have]
        if not missing and rest == mods and not dropped:
            return doc
        out = dict(doc)
        used = {str(m.get("id") or "") for m in rest if isinstance(m, dict)}
        added_sys, added_user = moved_sys, moved_user
        for name, loc in missing:
            mid, n = "plugin-seg-" + name, 2
            while mid in used:
                mid = "plugin-seg-%s-%d" % (name, n)
                n += 1
            used.add(mid)
            card = module(mid, "plugin_seg", type_label("plugin_seg", name), name, "", default_on, loc)
            (added_user if loc == "user" else added_sys).append(card)
        if added_sys:
            # 用户 m10826：JEV 布局里没有「工具说明」这一块，以前找不到就落到最末尾
            # （排在动态段后面，看着像注进动态段）。没有 tools 就接在实时窗口/动态段之前。
            at = len(rest)
            for i, m in enumerate(rest):
                if str(m.get("type") or "") == "tools":
                    at = i + 1
                    break
            else:
                for i, m in enumerate(rest):
                    if str(m.get("type") or "") in ("realtime_marker", "dynamic", "system_memory",
                                                    "system_time", "system_dynamic"):
                        at = i
                        break
            rest[at:at] = added_sys
        if added_user:
            at = len(rest)
            for i, m in enumerate(rest):
                if str(m.get("type") or "") == "dynamic":
                    at = i
                    break
            rest[at:at] = added_user
        out["modules"] = rest
        return out

    # ---------- 渲染 ----------

    def sample(self, sid, key):
        """预览用：这一轮没抓到真实正文时，拿上一次抓到的正文顶位。

        用户 m09215：先按会话找（最准），找不到再退回登记表里存的那份样本——
        切到没发过请求的会话、或者刚重载还没抓过，卡片就不会空成 0 字。
        """
        src = self.layouts._sources.get(normalize_sid(sid)) or {}
        for row in src.get("rows") or []:
            if str((row or {}).get("name") or "") == key:
                got = str(row.get("text") or "")
                if got.strip():
                    return got
                break
        reg = self.registry()
        if reg is not None:
            try:
                return str((reg.info(key) or {}).get("sample") or "")
            except Exception:
                logger.debug("[multi-decision] 取插件注入段样本失败：%s", key, exc_info=True)
        return ""

    @staticmethod
    def heading(key):
        """用户 m09986 第 2 条：注入段正文前面补一行小标题，形如「## Alife_rules」。

        名字就取段名、首字母大写——跟框架自己写的「## Tools 说明」一个长相，
        模型一眼能看出这一段是谁给的。
        """
        name = str(key or "").strip()
        if not name:
            return ""
        return "## " + name[:1].upper() + name[1:]

    def part(self, m, sid, context=None, kind=""):
        """用户 m20722：别的插件注入的段——正文原样放回，这里只决定它放在哪。

        有原始 Prompt 对象就带 passthrough，装配时原样 extend 回去（不重造，保留它自己的
        render_template / persist / end）；没有就只给预览看上一轮抓到的正文。

        Reply user slots place the original objects after the live messages.
        """
        key = str(m.get("key") or "")
        loc = "user" if str(m.get("location") or "").strip().lower() == "user" else "system"
        ctx = context or {}
        pool = ctx.get("plugin_segs_user") if loc == "user" else ctx.get("plugin_segs")
        live = list((pool or {}).get(key) or [])
        text = ""
        for p in live:
            try:
                got = self.layouts._text(p)
            except Exception:
                logger.debug("[multi-decision] 插件注入段 %s 取正文失败", key, exc_info=True)
                got = ""
            text = (text + "\n\n" + got).strip() if text else got
        sample_only = not bool(live)
        if sample_only:
            text = self.sample(sid, key)
        body = text
        head = self.heading(key)
        part = {"id": m["id"], "label": m["label"], "name": key or "plugin_seg",
                "type": "plugin_seg",
                "text": (head + "\n" + body) if (head and body) else body,
                "chars": len(body), "heading": head,
                "sample_only": sample_only, "location": loc}
        if loc == "user":
            # 拼在本轮消息里，不进 system 预览正文。
            part["dynamic"] = True
            # Reply consumes the original Prompt by name, not a second text copy.
            if kind in ("decision", "jev"):
                part["inject"] = True
        elif live:
            part["passthrough"] = live
        return part

    # ---------- 装配 ----------

    def collect(self, request):
        """按名字收好原始 Prompt 对象，返回 (system 那批, user 那批)。

        system 那批要原样放回（passthrough），user 那批要能按卡片开关摘掉。
        """
        sys_map, user_map = {}, {}
        for p in list(getattr(request, "system_prompt", []) or []):
            nm = str(getattr(p, "name", "") or "")
            if self.is_known(nm):
                sys_map.setdefault(nm, []).append(p)
        for p in list(getattr(request, "user_prompt", []) or []):
            nm = str(getattr(p, "name", "") or "")
            if self.is_known(nm):
                user_map.setdefault(nm, []).append(p)
        return sys_map, user_map

    @staticmethod
    def off_user_keys(doc):
        """卡片关掉的 user 侧注入段——装配完要从本轮消息里摘掉。"""
        return {str(m.get("key") or "") for m in (doc.get("modules") or [])
                if str(m.get("type") or "") == "plugin_seg"
                and str(m.get("location") or "") == "user"
                and not m.get("enabled", True)}
