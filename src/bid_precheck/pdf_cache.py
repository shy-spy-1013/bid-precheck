"""Worker 本地 PDF 单飞磁盘缓存（F4）。

目标：一份 2505 页的标书会拆成 2505 条 parse_page 任务；本地临时缓存同一份文件，
并发线程同时需要同一份文件时只从对象存储下载一次（single-flight），
并按容量上限与空闲 TTL 淘汰、Worker 退出时清理。
"""

from __future__ import annotations

import atexit
import fcntl
import logging
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

from .storage import ObjectStorage

logger = logging.getLogger(__name__)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_WORKER_LOCK = re.compile(r"\.(worker-[0-9]+-[0-9a-f]{32})\.lock")
_KEY = r"[0-9a-f-]{36}_[0-9a-f-]{36}_[0-9a-f]{64}"
_CACHE_FILE = re.compile(rf"(?:{_KEY}|\.tmp-{_KEY}-[0-9a-f]{{32}})\.pdf")
_MARKER = b"bid-precheck-pdfcache-v1\n"


def _private_dir(path: Path, *, new: bool = False) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=not new)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise PermissionError("PDF 缓存目录必须由当前用户独占，权限为 0700")


def _remove_owned_files(directory: Path) -> bool:
    """目录已移除或已不存在才可删锁文件，否则保留标记供下次启动重试。"""
    try:
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            logger.warning("PDF 缓存目录类型、所有者或权限异常，已跳过清理")
            return False
        for entry in directory.iterdir():
            if not _CACHE_FILE.fullmatch(entry.name):
                continue
            try:
                if stat.S_ISREG(entry.lstat().st_mode):
                    entry.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning("PDF 缓存文件清理失败，保留标记待重试（%s）", type(exc).__name__)
        if any(directory.iterdir()):  # 可能包含陌生文件，不递归删除
            return False
        directory.rmdir()
    except FileNotFoundError:
        return True
    except OSError as exc:
        logger.warning("PDF 缓存目录清理失败，保留标记待重试（%s）", type(exc).__name__)
        return False
    return True


@dataclass
class _CacheEntry:
    path: Path
    size: int
    last_used: float
    refcount: int = 0
    project_id: UUID | None = None
    delete_on_release: bool = False


@dataclass
class _InflightState:
    event: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None
    project_id: UUID | None = None
    delete_on_release: bool = False


class PdfDiskCache:
    """按 (tenant_id, document_id, sha256) 缓存原 PDF 的单飞磁盘缓存。"""

    def __init__(
        self,
        storage: ObjectStorage,
        *,
        cache_dir: Path | None = None,
        root_dir: Path | None = None,
        max_bytes: int = 2 * 1024 * 1024 * 1024,
        ttl_seconds: int = 1200,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_bytes < 1024:
            raise ValueError("max_bytes 不能小于 1024 字节")
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds 至少为 1 秒")

        self.storage = storage
        self.max_bytes = max_bytes
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock_fd: int | None = None
        self._lock_path: Path | None = None
        self._owns_dir = cache_dir is None
        if cache_dir is not None:
            # 测试注入的私有目录由调用方管理，绝不扫描或清理其原有内容。
            self.cache_dir = Path(cache_dir)
            _private_dir(self.cache_dir)
        else:
            parent = Path(root_dir) if root_dir is not None else Path(tempfile.gettempdir())
            if root_dir is not None:
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            root = parent / "bid-precheck-pdfcache"
            _private_dir(root)
            self._sweep_orphans(root)
            subdir = root / f"worker-{os.getpid()}-{uuid4().hex}"
            lock_path = root / f".{subdir.name}.lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                # 先持锁，再创建可见目录。清理器只认已加标识的锁，不凭目录名猜归属。
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.fchmod(fd, 0o600)
                if os.write(fd, _MARKER) != len(_MARKER):
                    raise OSError("无法标记缓存目录")
                _private_dir(subdir, new=True)
            except BaseException:
                os.close(fd)
                lock_path.unlink(missing_ok=True)
                raise
            self.cache_dir = subdir
            self._lock_fd = fd
            self._lock_path = lock_path
            atexit.register(self.close)

        self._mu = threading.Lock()
        self._entries: dict[str, _CacheEntry] = {}
        self._inflight: dict[str, _InflightState] = {}
        self._closed = False

    @staticmethod
    def _sweep_orphans(root: Path) -> None:
        """不创建缺失的锁，不跟随链接，不动无标识的旧文件。"""
        for lock in root.iterdir():
            match = _WORKER_LOCK.fullmatch(lock.name)
            if not match:
                continue
            try:
                fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or os.read(fd, len(_MARKER) + 1) != _MARKER):
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if not os.path.samestat(info, lock.lstat()):
                    continue
                if _remove_owned_files(root / match[1]):
                    lock.unlink(missing_ok=True)
            except FileNotFoundError:
                continue  # 另一进程已完成清理
            except OSError as exc:
                logger.warning("PDF 缓存锁清理失败，稍后重试（%s）", type(exc).__name__)
            finally:
                os.close(fd)

    def _cache_key(self, tenant_id: UUID, document_id: UUID, sha256: str) -> str:
        digest = sha256.lower()
        if not _SHA256_RE.fullmatch(digest):
            raise ValueError(f"非法的 sha256 指纹：{sha256}")
        return f"{tenant_id}_{document_id}_{digest}"

    @contextmanager
    def acquire(
        self,
        tenant_id: UUID,
        document_id: UUID,
        sha256: str,
        storage_path: str,
        project_id: UUID | None = None,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> Iterator[Path]:
        """获取本地 PDF 路径；并发缺页时仅下载一次，使用期间受引用计数保护不被淘汰。"""
        key = self._cache_key(tenant_id, document_id, sha256)
        final_path = self.cache_dir / f"{key}.pdf"
        acquired_entry: _CacheEntry | None = None

        while acquired_entry is None:
            wait_state: _InflightState | None = None
            my_state: _InflightState | None = None

            with self._mu:
                if self._closed:
                    raise RuntimeError("PDF 缓存已关闭")
                now = self._clock()
                self._evict_locked(now)

                entry = self._entries.get(key)
                if entry is not None:
                    if entry.path.exists():
                        entry.project_id = entry.project_id or project_id
                        entry.refcount += 1
                        entry.last_used = now
                        acquired_entry = entry
                    else:
                        self._entries.pop(key, None)

                if acquired_entry is None:
                    existing = self._inflight.get(key)
                    if existing is not None:
                        existing.project_id = existing.project_id or project_id
                        wait_state = existing
                    else:
                        my_state = _InflightState(project_id=project_id)
                        self._inflight[key] = my_state

            if acquired_entry is not None:
                break

            if wait_state is not None:
                if should_stop is None:
                    wait_state.event.wait()
                else:
                    # 等待者取消时不能中断其他任务共用的下载。
                    while not wait_state.event.wait(0.25):
                        if should_stop():
                            raise CancelledError()
                    if should_stop():
                        raise CancelledError()
                if wait_state.error is not None:
                    raise wait_state.error
                continue

            assert my_state is not None
            tmp_path = self.cache_dir / f".tmp-{key}-{uuid4().hex}.pdf"
            try:
                self.storage.download_file(storage_path, tmp_path)
                tmp_path.chmod(0o600)
                size = tmp_path.stat().st_size
                os.replace(tmp_path, final_path)
            except BaseException as exc:
                try:
                    tmp_path.unlink(missing_ok=True)
                finally:
                    with self._mu:
                        my_state.error = exc
                        self._inflight.pop(key, None)
                        my_state.event.set()
                        self._release_if_idle_locked()
                raise

            with self._mu:
                now = self._clock()
                entry = _CacheEntry(path=final_path, size=size, last_used=now, refcount=1,
                                    project_id=my_state.project_id, delete_on_release=my_state.delete_on_release)
                self._entries[key] = entry
                try:
                    self._evict_locked(now)
                except BaseException as exc:
                    # 尚未交给调用方，不能依赖 yield 后的 finally 归还引用。
                    entry.refcount = 0
                    my_state.error = exc
                    raise
                finally:
                    self._inflight.pop(key, None)
                    my_state.event.set()
                acquired_entry = entry

        try:
            yield acquired_entry.path
        finally:
            with self._mu:
                acquired_entry.refcount = max(0, acquired_entry.refcount - 1)
                acquired_entry.last_used = self._clock()
                if (self._closed or acquired_entry.delete_on_release) and acquired_entry.refcount == 0:
                    acquired_entry.path.unlink(missing_ok=True)
                    self._entries.pop(key, None)
                    self._release_if_idle_locked()
                else:
                    self._evict_locked(acquired_entry.last_used)

    def evict_project(self, tenant_id: UUID, project_id: UUID) -> dict:
        removed = pending = 0
        with self._mu:
            for entries in (self._inflight, self._entries):
                for key, entry in list(entries.items()):
                    if entry.project_id != project_id or not key.startswith(f"{tenant_id}_"):
                        continue
                    entry.delete_on_release = True
                    if isinstance(entry, _CacheEntry) and not entry.refcount:
                        entry.path.unlink(missing_ok=True)
                        del entries[key]
                        removed += 1
                    else:
                        pending += 1
        return dict(deleted=removed, remaining=pending, ttl_seconds=self.ttl_seconds,
                    status="pending_release" if pending else "cleared")

    def sweep_expired(self) -> int:
        with self._mu:
            before = len(self._entries)
            self._evict_locked(self._clock())
            return before - len(self._entries)

    def _evict_locked(self, now: float) -> None:
        expired = [
            k for k, e in self._entries.items()
            if e.refcount == 0 and (e.delete_on_release or now - e.last_used >= self.ttl_seconds)
        ]
        for k in expired:
            self._entries[k].path.unlink(missing_ok=True)
            del self._entries[k]

        total = sum(e.size for e in self._entries.values())
        if total <= self.max_bytes:
            return

        candidates = sorted(
            ((e.last_used, k) for k, e in self._entries.items() if e.refcount == 0),
        )
        for _, k in candidates:
            if total <= self.max_bytes:
                break
            self._entries[k].path.unlink(missing_ok=True)
            total -= self._entries.pop(k).size

    def close(self) -> None:
        with self._mu:
            # 清理失败时保留待删条目，后续 close 仍可重试。
            self._closed = True
            idle = [k for k, e in self._entries.items() if e.refcount == 0]
            for k in idle:
                self._entries[k].path.unlink(missing_ok=True)
                del self._entries[k]
            self._release_if_idle_locked()

    def _release_if_idle_locked(self) -> None:
        # close 与下载或读取重叠时，最后一个使用者退出后才释放文件锁。
        if not self._closed or self._entries or self._inflight or not self._owns_dir:
            return
        if self._lock_fd is None or self._lock_path is None:
            return
        try:
            if _remove_owned_files(self.cache_dir):
                self._lock_path.unlink(missing_ok=True)
        finally:
            os.close(self._lock_fd)
            self._lock_fd = None
            atexit.unregister(self.close)
