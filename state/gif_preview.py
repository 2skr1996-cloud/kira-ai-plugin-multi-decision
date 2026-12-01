"""动图「效果预览」的示例素材库（G21 / G22，用户 m24259）。

动图设置里「消耗预估」下面加一个「效果预览」：点开左边竖排 3 张动图循环播放，
右边对应 9 / 16 / 25 三档拼图缩略图。素材不随插件分发——刚装好时一张都没有，
点「下载示例」才从仓库拉到 plugin_data/<插件>/gif_preview/；每一槽都能换成用户
自己的图片，换完右边的拼图跟着重算。

拼图直接调 window/manager.py 的 _grid_jpeg，跟真实出图同一套帧数 / 边长 / 质量
（R13：断言打真实函数，不另写一份算法）。
"""

from __future__ import annotations

import base64
import io
import logging
import os
import urllib.error
import urllib.request
from pathlib import Path

_GRID_FN = None


def _grid_fn():
    """拼图算法等到真要拼的时候再导。

    window/manager.py 顶层就 import 宿主的 core 包，模块一加载就把它拖进来，
    本模块在插件外（测试、离线脚本）就再也导不动了。
    """
    global _GRID_FN
    if _GRID_FN is not None:
        return _GRID_FN
    try:  # 插件包内正常路径
        from ..window.manager import _grid_jpeg
    except Exception:  # pragma: no cover - 只有脱离插件包单独加载时才会走到
        import sys as _sys

        _sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from window.manager import _grid_jpeg  # type: ignore
    _GRID_FN = _grid_jpeg
    return _GRID_FN
    return _GRID_FN


_IDXS_FN = None


def _idxs_fn():
    """选帧（关键帧去重 + 时间分档）跟拼图一起延迟导，理由同 _grid_fn。"""
    global _IDXS_FN
    if _IDXS_FN is not None:
        return _IDXS_FN
    try:  # 插件包内正常路径
        from ..window.manager import _grid_idxs
    except Exception:  # pragma: no cover - 只有脱离插件包单独加载时才会走到
        import sys as _sys

        _sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from window.manager import _grid_idxs  # type: ignore
    _IDXS_FN = _grid_idxs
    return _IDXS_FN


_COUNTS_FN = None


def _counts_fn():
    """三档各能拼多少格，跟选帧一起延迟导，理由同 _grid_fn。"""
    global _COUNTS_FN
    if _COUNTS_FN is not None:
        return _COUNTS_FN
    try:  # 插件包内正常路径
        from ..window.manager import _grid_counts
    except Exception:  # pragma: no cover - 只有脱离插件包单独加载时才会走到
        import sys as _sys

        _sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from window.manager import _grid_counts  # type: ignore
    _COUNTS_FN = _grid_counts
    return _COUNTS_FN
logger = logging.getLogger(__name__)

# 用户 m24259：左边固定三张，一槽一张。
SLOT_COUNT = 3
# 右侧三档：9 / 16 / 25 格。
WANTS = (9, 16, 25)
# 用户自己传的图可能挺大（他那边最大的示例动图 14MB），给到 32MB 就够。
MAX_UPLOAD = 32 * 1024 * 1024
# 仓库里放示例动图的位置。先试 preview-assets 分支（这样它们不进安装包），
# 再退回 main / master 的 demo/preview/——两条路都能用，用户放哪边都能下到。
DEFAULT_REPO = "https://raw.githubusercontent.com/2skr1996-cloud/kira-ai-plugin-multi-decision"
_ALLOWED_EXT = (".gif", ".webp", ".png", ".jpg", ".jpeg")


def demo_urls(n: int, repo: str = DEFAULT_REPO) -> list:
    """第 n 槽的候选下载地址，按顺序试，第一个 200 的赢。"""
    return [
        "%s/preview-assets/%d.gif" % (repo, n),
        "%s/main/demo/preview/%d.gif" % (repo, n),
        "%s/master/demo/preview/%d.gif" % (repo, n),
    ]


def _ext_of(name: str) -> str:
    ext = os.path.splitext(str(name or ""))[1].lower()
    return ext if ext in _ALLOWED_EXT else ""


class GifPreview:
    """三槽示例动图 + 用户替换 + 三档拼图。所有方法都可能阻塞，调用方丢线程池。"""

    def __init__(self, data_dir):
        self.root = Path(str(data_dir)) / "gif_preview"
        # 用户 m08564：三档格数要解码整张动图才算得出，按文件指纹缓存，换图后自动失效。
        self._counts_cache = {}

    # ---------- 路径 ----------
    def _ensure(self):
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("[multi-decision] 建预览素材目录失败：%s", exc)

    def _user_path(self, n):
        try:
            for p in sorted(self.root.glob("slot%d.user.*" % int(n))):
                if p.is_file():
                    return p
        except OSError:
            return None
        return None

    def _demo_path(self, n):
        p = self.root / ("slot%d.demo.gif" % int(n))
        return p if p.is_file() else None

    def _active(self, n):
        return self._user_path(n) or self._demo_path(n)

    # ---------- 读图信息 ----------
    @staticmethod
    def _describe(path):
        from PIL import Image

        out = {"name": path.name, "bytes": 0}
        try:
            out["bytes"] = int(path.stat().st_size)
        except OSError:
            pass
        try:
            im = Image.open(path)
            out["width"], out["height"] = int(im.size[0]), int(im.size[1])
            frames = int(getattr(im, "n_frames", 1) or 1)
            total = 0
            for i in range(min(frames, 400)):
                im.seek(i)
                total += int(im.info.get("duration", 0) or 0)
            out["frames"] = frames
            out["seconds"] = round(total / 1000.0, 1)
        except Exception as exc:
            out["error"] = "读不出图片信息（%s）" % type(exc).__name__
        return out

    # ---------- 对外 ----------
    def status(self):
        slots = []
        for n in range(1, SLOT_COUNT + 1):
            user, demo = self._user_path(n), self._demo_path(n)
            item = {"slot": n, "source": "user" if user else ("demo" if demo else "none")}
            path = user or demo
            if path is not None:
                item.update(self._describe(path))
            slots.append(item)
        return {
            "ok": True,
            "slots": slots,
            "wants": list(WANTS),
            "any": any(s.get("source") != "none" for s in slots),
        }
    def counts(self, n):
        """这一槽 9 / 16 / 25 三档各能拼出多少格（用户 m08564）。

        选帧要解码整张动图，算一次要几秒；按「路径 + 修改时间 + 大小」缓存，
        换图 / 恢复示例之后文件变了，自然重算。
        """
        path = self._active(n)
        if path is None:
            return None
        try:
            st = path.stat()
            key = (str(path), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None
        hit = self._counts_cache.get(key)
        if hit is not None:
            return dict(hit)
        from PIL import Image

        im = Image.open(path)
        frames = int(getattr(im, "n_frames", 1) or 1)
        out = _counts_fn()(im, frames, WANTS)
        # 只丢同一张图的旧条目：整表清空会把别的槽刚算好的结果也扔掉，
        # 三槽一起取时等于每次都要重算（实测 3.3s 一直不降）。
        for old in [k for k in self._counts_cache if k[0] == key[0]]:
            self._counts_cache.pop(old, None)
        if len(self._counts_cache) >= 12:
            self._counts_cache.clear()
        self._counts_cache[key] = dict(out)
        return dict(out)

    def counts_all(self):
        """三槽一起给；没有图的槽不出现在结果里。"""
        out = {}
        for n in range(1, SLOT_COUNT + 1):
            try:
                got = self.counts(n)
            except Exception as exc:
                logger.warning("[multi-decision] 算预览格数失败（slot=%s）：%s", n, exc)
                continue
            if got:
                out[str(n)] = got
        return {"ok": True, "counts": out}

    def read(self, n):
        """取原图字节，返回 (bytes, mime)；没有就 (None, None)。"""
        path = self._active(n)
        if path is None:
            return None, None
        try:
            blob = path.read_bytes()
        except OSError:
            return None, None
        ext = path.suffix.lower()
        mime = {
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
        }.get(ext, "application/octet-stream")
        return blob, mime

    def save_user(self, n, blob, name=""):
        """用户传上来的替换图：先验能不能打开，再落盘，旧的那份换掉。"""
        from PIL import Image

        n = int(n)
        if n < 1 or n > SLOT_COUNT:
            return {"ok": False, "error": "槽位不对"}
        blob = bytes(blob or b"")
        if not blob:
            return {"ok": False, "error": "没有收到图片数据"}
        if len(blob) > MAX_UPLOAD:
            return {"ok": False, "error": "图片太大（上限 32MB）"}
        try:
            probe = Image.open(io.BytesIO(blob))
            probe.size  # 真读一次头，坏文件在这里就炸
        except Exception as exc:
            return {"ok": False, "error": "这不是能识别的图片（%s）" % type(exc).__name__}
        ext = _ext_of(name) or {
            "GIF": ".gif", "WEBP": ".webp", "PNG": ".png", "JPEG": ".jpg",
        }.get(str(probe.format or "").upper(), "")
        if not ext:
            return {"ok": False, "error": "只支持 GIF / WebP / PNG / JPEG"}
        self._ensure()
        try:
            for old in self.root.glob("slot%d.user.*" % n):
                try:
                    old.unlink()
                except OSError:
                    pass
            target = self.root / ("slot%d.user%s" % (n, ext))
            target.write_bytes(blob)
        except OSError as exc:
            logger.warning("[multi-decision] 保存预览替换图失败：%s", exc)
            return {"ok": False, "error": "写不进磁盘"}
        item = {"slot": n, "source": "user"}
        item.update(self._describe(target))
        return {"ok": True, "slot": item}

    def reset(self, n):
        """恢复成仓库那版；用户那张删掉，仓库那张不动。"""
        n = int(n)
        if n < 1 or n > SLOT_COUNT:
            return {"ok": False, "error": "槽位不对"}
        removed = 0
        for old in self.root.glob("slot%d.user.*" % n) if self.root.is_dir() else []:
            try:
                old.unlink()
                removed += 1
            except OSError:
                pass
        return {"ok": True, "slot": n, "removed": removed}

    def download(self, slots=None, repo: str = DEFAULT_REPO, timeout: float = 20.0):
        """从仓库把示例动图拉下来。一槽失败不影响别的槽。"""
        self._ensure()
        todo = [int(x) for x in (slots or range(1, SLOT_COUNT + 1))]
        out = []
        for n in todo:
            if n < 1 or n > SLOT_COUNT:
                continue
            got = None
            errs = []
            for url in demo_urls(n, repo):
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "kira-ai-plugin-multi-decision"})
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        if int(getattr(resp, "status", 200)) != 200:
                            errs.append("%s → %s" % (url, getattr(resp, "status", "?")))
                            continue
                        blob = resp.read(MAX_UPLOAD + 1)
                except urllib.error.HTTPError as exc:
                    errs.append("%s → %s" % (url, exc.code))
                    continue
                except Exception as exc:
                    errs.append("%s → %s" % (url, type(exc).__name__))
                    continue
                if not blob or len(blob) > MAX_UPLOAD:
                    errs.append("%s → 体积异常" % url)
                    continue
                try:
                    from PIL import Image

                    Image.open(io.BytesIO(blob)).size
                except Exception:
                    errs.append("%s → 不是图片" % url)
                    continue
                got = (url, blob)
                break
            if got is None:
                out.append({"slot": n, "ok": False, "error": "仓库里还没放这张", "tried": errs})
                continue
            try:
                target = self.root / ("slot%d.demo.gif" % n)
                target.write_bytes(got[1])
            except OSError as exc:
                out.append({"slot": n, "ok": False, "error": "写不进磁盘（%s）" % type(exc).__name__})
                continue
            item = {"slot": n, "ok": True, "url": got[0]}
            item.update(self._describe(target))
            out.append(item)
        ok = all(x.get("ok") for x in out) if out else False
        return {"ok": ok, "results": out}

    def grid(self, n, want=9, tile=256, quality=90):
        """按当前档位拼一张，返回 (jpeg 字节, 列, 行, 实际帧数)；失败给 (None, 原因)。"""
        from PIL import Image

        n = int(n)
        if n < 1 or n > SLOT_COUNT:
            return None, "槽位不对"
        want = int(want or 9)
        if want not in WANTS:
            want = 9
        path = self._active(n)
        if path is None:
            return None, "这一槽还没有图片"
        try:
            im = Image.open(path)
            frames = int(getattr(im, "n_frames", 1) or 1)
            # 用户 m28912：预览跟真实出图用同一套选帧，不然预览还是等距抽、照样出重复帧。
            idxs = _idxs_fn()(im, frames, want)
            jpeg, cols, rows, k = _grid_fn()(
                im,
                frames,
                tile=int(tile or 256),
                quality=int(quality or 90),
                want=want,
                idxs=idxs,
            )
            return (jpeg, cols, rows, k), None
        except Exception as exc:
            logger.warning("[multi-decision] 预览拼图失败（slot=%s）：%s", n, exc)
            return None, "拼图失败（%s）" % type(exc).__name__


def decode_upload(body) -> tuple:
    """把页面发来的 base64 解成字节；顺便认一下文件名。"""
    data = str((body or {}).get("data") or "")
    if data.startswith("data:"):
        # data:image/gif;base64,xxxx
        try:
            data = data.split(",", 1)[1]
        except IndexError:
            data = ""
    if not data:
        return b"", ""
    try:
        blob = base64.b64decode(data, validate=False)
    except Exception:
        return b"", ""
    return blob, str((body or {}).get("name") or "")
