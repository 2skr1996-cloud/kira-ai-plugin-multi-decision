"""仓库版本快照（用户 m30814 第 8 条）。

首页健康条要在「运行正常」和「本次运行」之间显示当前版本与仓库最新 tag。
GitHub 的 /releases/latest 在这个仓库返回 404（没有 latest release），所以用
/releases?per_page=1 取列表第一项。列表接口返回 JSON 数组，而 GitHubRepos._get_json
只接受 dict，会把数组丢成 {}；这里继承它并放宽返回类型，超时、响应大小上限和
请求头沿用父类配置，不另起一套抓取逻辑。

缓存写 plugin_data/repo_version.json，按 Asia/Shanghai 日期每天 0 点后刷新一次。
snapshot() 只读内存里的缓存，需要刷新时起 daemon 线程，绝不在 /health 请求里等
GitHub；失败保留上一次的 repo，stale=True，同一天不再重试。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.request import Request, urlopen

from .github_repo import GitHubRepos, _API, _UA

logger = logging.getLogger(__name__)

# 上海没有夏令时，用固定 +08:00 比 zoneinfo 稳（Windows 上不一定带 tzdata）
_TZ = timezone(timedelta(hours=8))
_GH_REPO_RE = re.compile(r"github\.com/([^/?#\s]+)/([^/?#\s]+)", re.I)
_RELEASE_API = _API + "/repos/%s/%s/releases?per_page=1"
_CACHE_FILE = "repo_version.json"
_DEFAULT_TIMEOUT = 4.0


class _ReleaseRepo(GitHubRepos):
    """只放宽 _get_json 的返回类型：/releases 返回 list，父类只留 dict。"""

    def _get_json(self, api: str):  # type: ignore[override]
        req = Request(api, headers={
            "User-Agent": _UA,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        with urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read(self.max_bytes)
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return {}
        return data if isinstance(data, (dict, list)) else {}


class RepoVersion:
    """当前版本（manifest.json）与仓库最新 release tag 的只读快照。"""

    def __init__(
        self,
        data_dir,
        *,
        manifest_path=None,
        timeout: float = _DEFAULT_TIMEOUT,
        fetcher: Optional[Callable[[], str]] = None,
        now: Optional[Callable[[], datetime]] = None,
    ):
        self._dir = Path(data_dir)
        self._cache_path = self._dir / _CACHE_FILE
        self._manifest_path = (Path(manifest_path) if manifest_path
                               else Path(__file__).resolve().parents[1] / "manifest.json")
        # GitHubRepos 只用来复用 timeout / max_bytes / 请求头配置；_get_json 不落盘
        self._client = _ReleaseRepo(self._dir, filename="github_releases.json", timeout=timeout)
        self._fetcher = fetcher
        self._now = now or (lambda: datetime.now(_TZ))
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = self._read_cache()
        self._thread: Optional[threading.Thread] = None
        self._refreshing = False

    # ---------- 对外 ----------
    def snapshot(self) -> dict:
        """给 /health 的同步快照：只读缓存，需要时在后台刷新，不阻塞调用方。"""
        today = self._today()
        current = self._manifest_version()
        with self._lock:
            state = dict(self._state)
            need = self._needs_refresh_locked(today)
            if need and not self._refreshing:
                self._refreshing = True
                start = True
            else:
                start = False
        if start:
            self._start_thread()
        return {
            "current": current or str(state.get("current") or ""),
            "repo": str(state.get("repo") or ""),
            "stale": bool(state.get("stale")),
            "checked_at": int(state.get("checked_at") or 0),
        }

    def refresh(self, force: bool = False) -> dict:
        """同步刷新一次（测试/手动用）；日常由 snapshot() 起后台线程调用。"""
        today = self._today()
        with self._lock:
            if not force and not self._needs_refresh_locked(today):
                return self._public_locked()
            self._refreshing = True
        repo = ""
        error = ""
        try:
            repo = self._fetch_repo()
        except Exception as exc:  # 网络/限流/解析都只记一笔，保留旧值
            error = "%s: %s" % (type(exc).__name__, exc)
            logger.warning("[multi-decision] 取仓库最新版本失败：%s", error)
        with self._lock:
            old = dict(self._state)
            new = {
                "current": self._manifest_version() or str(old.get("current") or ""),
                "repo": str(repo or old.get("repo") or ""),
                "checked_at": int(time.time()),
                "day": today,
                "stale": bool(error),
                "error": error,
            }
            self._state = new
            self._save_locked(new)
            out = self._public_locked()
            self._refreshing = False
        return out

    def wait_idle(self, timeout: float = 3.0) -> bool:
        """等后台线程结束；测试用，生产不调用。"""
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
            return not thread.is_alive()
        return True

    # ---------- 内部 ----------
    def _public_locked(self) -> dict:
        return {
            "current": str(self._state.get("current") or ""),
            "repo": str(self._state.get("repo") or ""),
            "stale": bool(self._state.get("stale")),
            "checked_at": int(self._state.get("checked_at") or 0),
        }

    def _today(self) -> str:
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=_TZ)
        return now.astimezone(_TZ).strftime("%Y-%m-%d")

    def _needs_refresh_locked(self, today: str) -> bool:
        if self._refreshing:
            return False
        if not self._state:
            return True
        return str(self._state.get("day") or "") != today

    def _start_thread(self) -> None:
        def run():
            try:
                self.refresh(force=True)
            except Exception as exc:  # refresh 自己会兜住网络错误，这里只兜未知异常
                logger.warning("[multi-decision] 仓库版本后台刷新异常：%s", exc)
                with self._lock:
                    self._refreshing = False

        thread = threading.Thread(target=run, name="kira-repo-version", daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()

    def _manifest(self) -> dict:
        try:
            data = json.loads(self._manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _manifest_version(self) -> str:
        return str(self._manifest().get("version") or "").strip()

    def _repo_slug(self) -> str:
        raw = str(self._manifest().get("repo") or "")
        match = _GH_REPO_RE.search(raw)
        if not match:
            return ""
        return "%s/%s" % (match.group(1), match.group(2).removesuffix(".git"))

    def _fetch_repo(self) -> str:
        if self._fetcher is not None:
            return str(self._fetcher() or "").strip()
        slug = self._repo_slug()
        if not slug:
            raise RuntimeError("manifest.json 没有仓库地址")
        data = self._client._get_json(_RELEASE_API % tuple(slug.split("/", 1)))
        if isinstance(data, list) and data:
            first = data[0] if isinstance(data[0], dict) else {}
            tag = str(first.get("tag_name") or "").strip()
            if tag:
                return tag
            raise RuntimeError("release 没有 tag_name")
        if isinstance(data, dict) and data.get("message"):
            raise RuntimeError(str(data.get("message"))[:160])
        raise RuntimeError("GitHub 没有返回 release")

    def _read_cache(self) -> dict:
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _save_locked(self, data: dict) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = Path(str(self._cache_path) + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._cache_path)
        except Exception as exc:
            logger.warning("[multi-decision] 写仓库版本缓存失败：%s", exc)
