"""
临时下载目录的 LRU 缓存管理

设计目标是「不要疯狂刷 IO」：
- 稳态下每首播放的歌曲只产生 O(1) 次系统调用（record_use：一次 utime + 一次 stat）；
- 目录遍历只发生在启动和每小时一次的维护任务中（maintain：一次 os.scandir）；
- 只有总大小超过上限时才删除文件，并且一次性批量删到低水位线（迟滞），
  避免在上限附近反复删一个、下一个。

LRU 时间戳直接使用文件 mtime：生产环境挂载参数是 relatime，atime 不可靠，
所以每次使用文件时主动 utime 把 mtime 设为当前时间。

下载器写出的中间文件（.part / .part-FragN / .ytdl / .tmp / x.temp.m4a，
以及网易云的 <final>.<8hex>.part）既不计入大小也不参与 LRU 淘汰，
只有在过期（超过 partial_max_age_seconds 未修改）后才会被清理。
点文件（.DS_Store、.gitkeep）、子目录和符号链接一律忽略，既不跟随也不删除。
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Hashable, Iterable, List, Optional, Tuple

logger = logging.getLogger("similubot.cache")

_MB = 1024 * 1024
_GB = 1024 ** 3

# 索引条目：(大小字节数, mtime)
_Entry = Tuple[int, float]

# yt-dlp / ffmpeg 的中间文件形如 "x.temp.m4a"：只匹配紧挨在最终扩展名之前的 ".temp"，
# 避免误伤标题里恰好带有 ".temp." 的正式文件
_TEMP_INFIX_RE = re.compile(r"\.temp\.[^./]+$")
_PARTIAL_SUFFIXES = (".part", ".ytdl", ".tmp")
# 各音频提供者写入临时目录的文件名前缀；from_config 只管理这些文件，
# 即使 download.temp_dir 被误配成共享目录也不会删除无关文件
DEFAULT_MANAGED_PREFIXES = ("youtube_", "bilibili_", "netease_", "catbox_", "soundcloud_")
# 能否只修改符号链接本身的时间戳（macOS / Linux 均支持）
_UTIME_NOFOLLOW = os.utime in os.supports_follow_symlinks


def _fmt_mb(num_bytes: int) -> str:
    """把字节数格式化为保留一位小数的 MB 字符串"""
    return f"{num_bytes / _MB:.1f} MB"


@dataclass
class CacheReport:
    """一次缓存操作结束后的状态报告"""

    total_bytes: int          # 操作结束后受管正式文件的总大小
    max_bytes: int
    file_count: int
    deleted_files: int = 0
    freed_bytes: int = 0
    partials_removed: int = 0
    over_limit: bool = False  # 操作结束后仍然 total_bytes > max_bytes（剩余文件全部受保护）


class TempCacheManager:
    """
    临时下载目录的 LRU 缓存管理器

    线程模型：maintain / enforce 在工作线程中运行，record_use / protect / release
    在 asyncio 事件循环线程中调用。索引、保护表和删除循环共用一把 RLock。
    删除循环对每个文件单独持锁完成「重新 stat + 删除」，因此并发的 record_use
    要么发生在该文件被检查之前（文件变为最近使用 → 被跳过），要么发生在删除之后
    （文件已不存在），同时事件循环线程最多只会被阻塞一次 unlink 的时间。
    """

    def __init__(
        self,
        temp_dir: str,
        max_bytes: int = 10 * _GB,
        low_watermark_ratio: float = 0.8,
        protect_recent_seconds: float = 1800,
        partial_max_age_seconds: float = 3600,
        clock: Callable[[], float] = time.time,
        managed_prefixes: Optional[Iterable[str]] = None,
    ):
        """
        初始化缓存管理器（不做任何 IO）

        Args:
            temp_dir: 临时下载目录
            max_bytes: 缓存大小上限（字节），<= 0 表示不限制
            low_watermark_ratio: 超限清理时删到 max_bytes * 该比例为止
            protect_recent_seconds: 最近这么多秒内使用过的文件不会被淘汰
            partial_max_age_seconds: 中间文件超过这么多秒未修改才会被清理
            clock: 当前时间函数（测试注入用）
            managed_prefixes: 只管理文件名以这些前缀开头的文件（None 表示目录内全部文件）
        """
        if not (0 < low_watermark_ratio <= 1):
            raise ValueError(f"low_watermark_ratio 必须在 (0, 1] 范围内，当前为 {low_watermark_ratio!r}")
        if protect_recent_seconds < 0 or partial_max_age_seconds < 0:
            raise ValueError("protect_recent_seconds / partial_max_age_seconds 不能为负数")

        self._dir = os.path.abspath(temp_dir)
        self._max_bytes = int(max_bytes)
        self._low_watermark_ratio = float(low_watermark_ratio)
        self._protect_recent_seconds = float(protect_recent_seconds)
        self._partial_max_age_seconds = float(partial_max_age_seconds)
        self._clock = clock
        self._managed_prefixes: Optional[Tuple[str, ...]] = (
            None if managed_prefixes is None
            else tuple(p for p in managed_prefixes if isinstance(p, str) and p)
        )

        self._lock = threading.RLock()
        self._index: Dict[str, _Entry] = {}
        self._total = 0
        self._protected: Dict[Hashable, str] = {}
        # 删除失败的文件：在下一次全量扫描之前不再重试，避免每次 enforce 都重复 stat/unlink
        self._undeletable: set = set()
        # 扫描进行期间的索引变更记录，扫描结束后叠加到新索引上，避免丢失并发的 record_use / 删除
        self._overlays: List[Dict[str, Optional[_Entry]]] = []
        self._warned_over_limit = False

    # ------------------------------------------------------------------ 构造

    @classmethod
    def from_config(cls, temp_dir: str, config: Any) -> "TempCacheManager":
        """
        从配置创建缓存管理器

        读取 download.cache.max_size_gb / low_watermark_ratio / protect_recent_minutes /
        partial_max_age_minutes。config 可能为 None 或测试里的 MagicMock，
        只接受合法范围内的 int/float（排除 bool），否则使用默认值。
        """
        max_size_gb = _read_number(config, "download.cache.max_size_gb", 10, lambda v: v > 0, "> 0")
        ratio = _read_number(
            config, "download.cache.low_watermark_ratio", 0.8, lambda v: 0.1 <= v < 1, "[0.1, 1)"
        )
        protect_minutes = _read_number(
            config, "download.cache.protect_recent_minutes", 30, lambda v: v >= 0, ">= 0"
        )
        # 下限 5 分钟：过小会让每小时维护误删仍在进行中的下载
        partial_minutes = _read_number(
            config, "download.cache.partial_max_age_minutes", 60, lambda v: v >= 5, ">= 5"
        )
        return cls(
            temp_dir,
            max_bytes=int(max_size_gb * _GB),
            low_watermark_ratio=ratio,
            protect_recent_seconds=protect_minutes * 60,
            partial_max_age_seconds=partial_minutes * 60,
            managed_prefixes=DEFAULT_MANAGED_PREFIXES,
        )

    # ------------------------------------------------------------------ 只读属性（仅内存，无 IO）

    @staticmethod
    def is_partial_name(name: str) -> bool:
        """判断文件名是否为下载器写出的中间文件"""
        return (
            name.endswith(_PARTIAL_SUFFIXES)
            or ".part-Frag" in name
            or _TEMP_INFIX_RE.search(name) is not None
        )

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total

    @property
    def file_count(self) -> int:
        with self._lock:
            return len(self._index)

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def over_limit(self) -> bool:
        """仅根据内存索引判断是否超限（不做 IO）"""
        with self._lock:
            return self._is_over_limit_locked()

    # ------------------------------------------------------------------ 扫描

    def scan(self) -> CacheReport:
        """一次 os.scandir 重建索引，不删除任何文件；目录不存在时创建"""
        self._rescan(remove_stale_partials=False)
        report = self._report()
        logger.debug(
            f"临时缓存扫描完成：{report.file_count} 个文件，"
            f"{_fmt_mb(report.total_bytes)} / {_fmt_mb(report.max_bytes)}"
        )
        return report

    def clean_partials(self) -> int:
        """一次 os.scandir，删除过期的中间文件，返回删除数量（不更新索引）"""
        _, removed = self._scan_dir(build_index=False, remove_stale_partials=True)
        if removed:
            logger.info(f"已清理 {removed} 个过期的下载中间文件")
        return removed

    def maintain(self, protected_prefixes: Iterable[str] = ()) -> CacheReport:
        """
        启动 / 每小时维护：一次 os.scandir 同时重建索引并清理过期中间文件，然后执行 enforce
        """
        partials_removed = self._rescan(remove_stale_partials=True)
        report = self.enforce(protected_prefixes)
        report.partials_removed = partials_removed
        log = logger.info if (partials_removed or report.deleted_files) else logger.debug
        log(
            f"临时缓存维护完成：{report.file_count} 个文件，"
            f"{_fmt_mb(report.total_bytes)} / {_fmt_mb(report.max_bytes)}，"
            f"清理中间文件 {partials_removed} 个，淘汰缓存文件 {report.deleted_files} 个"
        )
        return report

    async def maintain_async(self, protected_prefixes: Iterable[str] = ()) -> CacheReport:
        return await asyncio.to_thread(self.maintain, list(protected_prefixes))

    async def enforce_async(self, protected_prefixes: Iterable[str] = ()) -> CacheReport:
        return await asyncio.to_thread(self.enforce, list(protected_prefixes))

    # ------------------------------------------------------------------ 使用记录与保护

    def record_use(self, path: str) -> None:
        """
        记录一次使用（下载完成或缓存命中后调用）

        对 temp_dir 下的正式文件执行一次 utime（mtime=现在，即 LRU 时间戳）和一次 stat，
        并更新索引。不在 temp_dir 中、不存在、中间文件/点文件/符号链接一律忽略。永不抛异常。
        """
        try:
            key = self._index_key(path)
            if key is None:
                logger.debug(f"忽略缓存使用记录（不在临时目录或非正式文件）：{path!r}")
                return
            with self._lock:
                try:
                    if _UTIME_NOFOLLOW:
                        os.utime(key, None, follow_symlinks=False)
                    else:
                        os.utime(key, None)
                    st = os.stat(key, follow_symlinks=False)
                except FileNotFoundError:
                    self._index_put(key, None)
                    logger.debug(f"缓存使用记录：文件不存在，已从索引移除：{key}")
                    return
                except OSError as e:
                    logger.debug(f"缓存使用记录失败：{key}：{e}")
                    return
                if not stat.S_ISREG(st.st_mode):
                    self._index_put(key, None)
                    logger.debug(f"缓存使用记录：不是普通文件，已忽略：{key}")
                    return
                self._index_put(key, (st.st_size, st.st_mtime))
                self._undeletable.discard(key)
        except Exception as e:  # 防御：record_use 绝不能影响播放流程
            logger.debug(f"缓存使用记录异常：{path!r}：{e}", exc_info=True)

    def protect(self, key: Hashable, path: str) -> None:
        """保护某个文件不被淘汰（例如 key=guild_id，path=正在播放的文件）"""
        try:
            normalized = self._index_key(path, allow_partial=True) or os.path.abspath(os.fspath(path))
        except Exception as e:
            logger.debug(f"缓存保护：无法解析路径 {path!r}：{e}")
            return
        with self._lock:
            self._protected[key] = normalized

    def release(self, key: Hashable) -> None:
        """解除 protect() 设置的保护"""
        with self._lock:
            self._protected.pop(key, None)

    # ------------------------------------------------------------------ 淘汰

    def enforce(self, protected_prefixes: Iterable[str] = ()) -> CacheReport:
        """
        超过上限时按 mtime 从旧到新批量删除，直到不高于低水位线

        未超限时只读内存索引，不做任何 IO。跳过：protect() 保护的文件、
        最近 protect_recent_seconds 内使用过的文件、文件名以 protected_prefixes
        任一前缀开头的文件（队列中的歌曲）。删除前会重新 stat 确认文件仍旧未被使用。
        """
        prefixes = tuple(p for p in protected_prefixes if isinstance(p, str) and p)

        with self._lock:
            if not self._is_over_limit_locked():
                self._warned_over_limit = False
                return self._report_locked()
            candidates = sorted(self._index.items(), key=lambda item: item[1][1])

        target = int(self._max_bytes * self._low_watermark_ratio)
        deleted = 0
        freed = 0

        for path, _ in candidates:
            with self._lock:
                if self._total <= target:
                    break
                entry = self._index.get(path)
                if entry is None or path in self._undeletable:
                    continue
                if path in self._protected.values():
                    continue
                if prefixes and os.path.basename(path).startswith(prefixes):
                    continue
                now = self._clock()
                if now - entry[1] < self._protect_recent_seconds:
                    continue

                # 删除前重新 stat：扫描之后可能有人刚刚使用过该文件
                try:
                    st = os.stat(path, follow_symlinks=False)
                except FileNotFoundError:
                    self._index_put(path, None)
                    continue
                except OSError as e:
                    logger.warning(f"缓存淘汰：无法读取文件状态，跳过：{path}：{e}")
                    self._undeletable.add(path)
                    continue
                if not stat.S_ISREG(st.st_mode):
                    self._index_put(path, None)
                    continue
                self._index_put(path, (st.st_size, st.st_mtime))
                if now - st.st_mtime < self._protect_recent_seconds:
                    continue

                try:
                    os.remove(path)
                except FileNotFoundError:
                    self._index_put(path, None)
                    continue
                except OSError as e:
                    logger.warning(f"缓存淘汰：删除文件失败，跳过：{path}：{e}")
                    self._undeletable.add(path)
                    continue
                self._index_put(path, None)
                deleted += 1
                freed += st.st_size

        with self._lock:
            report = self._report_locked()
            report.deleted_files = deleted
            report.freed_bytes = freed
            if report.over_limit:
                if not self._warned_over_limit:
                    logger.warning(
                        f"临时缓存仍超出上限（剩余文件均受保护）："
                        f"{_fmt_mb(report.total_bytes)} / {_fmt_mb(report.max_bytes)}"
                    )
                    self._warned_over_limit = True
            else:
                self._warned_over_limit = False

        if deleted:
            logger.info(
                f"临时缓存清理：删除 {deleted} 个文件，释放 {_fmt_mb(freed)}，"
                f"剩余 {_fmt_mb(report.total_bytes)} / 上限 {_fmt_mb(report.max_bytes)}"
            )
        return report

    # ------------------------------------------------------------------ 内部实现

    def _is_managed_name(self, name: str) -> bool:
        """文件名是否属于本缓存管理的范围（中间文件与正式文件同前缀）"""
        return self._managed_prefixes is None or name.startswith(self._managed_prefixes)

    def _is_over_limit_locked(self) -> bool:
        return self._max_bytes > 0 and self._total > self._max_bytes

    def _report_locked(self) -> CacheReport:
        return CacheReport(
            total_bytes=self._total,
            max_bytes=self._max_bytes,
            file_count=len(self._index),
            over_limit=self._is_over_limit_locked(),
        )

    def _report(self) -> CacheReport:
        with self._lock:
            return self._report_locked()

    def _index_put(self, path: str, entry: Optional[_Entry]) -> None:
        """更新索引条目（entry 为 None 表示移除）；调用方必须持有锁"""
        old = self._index.pop(path, None)
        if old is not None:
            self._total -= old[0]
        if entry is not None:
            self._index[path] = entry
            self._total += entry[0]
        for overlay in self._overlays:
            overlay[path] = entry

    def _index_key(self, path: Any, allow_partial: bool = False) -> Optional[str]:
        """
        把路径规范化为索引键（temp_dir 绝对路径 + 文件名）

        不是 temp_dir 直属文件、点文件或（除非 allow_partial）中间文件时返回 None。
        常见情况只做字符串运算；只有路径形式与 temp_dir 不一致时才回退到 realpath 比较。
        """
        if not isinstance(path, (str, os.PathLike)):
            return None
        path = os.fspath(path)
        if not isinstance(path, str):
            return None
        name = os.path.basename(path)
        if not name or name.startswith(".") or not self._is_managed_name(name):
            return None
        if not allow_partial and self.is_partial_name(name):
            return None
        parent = os.path.dirname(path) or os.curdir
        if os.path.abspath(parent) == self._dir and ".." not in parent.split(os.sep):
            return os.path.join(self._dir, name)
        if os.path.realpath(parent) == os.path.realpath(self._dir):
            return os.path.join(self._dir, name)
        return None

    def _rescan(self, remove_stale_partials: bool) -> int:
        """重建索引（扫描期间的并发变更会叠加到新索引上），返回清理的中间文件数"""
        overlay: Dict[str, Optional[_Entry]] = {}
        with self._lock:
            self._overlays.append(overlay)
        scanned: Optional[Dict[str, _Entry]] = None
        removed = 0
        try:
            scanned, removed = self._scan_dir(build_index=True, remove_stale_partials=remove_stale_partials)
        finally:
            with self._lock:
                self._overlays = [o for o in self._overlays if o is not overlay]
                if scanned is not None:
                    for path, entry in overlay.items():
                        if entry is None:
                            scanned.pop(path, None)
                        else:
                            scanned[path] = entry
                    self._index = scanned
                    self._total = sum(size for size, _ in scanned.values())
                    self._undeletable.clear()
        return removed

    def _scan_dir(
        self, build_index: bool, remove_stale_partials: bool
    ) -> Tuple[Optional[Dict[str, _Entry]], int]:
        """
        对 temp_dir 做一次 os.scandir

        Returns:
            (新索引或 None（目录无法读取 / 未要求构建索引）, 删除的中间文件数)
        """
        try:
            os.makedirs(self._dir, exist_ok=True)
        except OSError as e:
            logger.warning(f"无法创建临时目录 {self._dir}：{e}")
            return None, 0

        index: Dict[str, _Entry] = {}
        removed = 0
        now = self._clock()
        try:
            with os.scandir(self._dir) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(".") or not self._is_managed_name(name):
                        continue
                    try:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        partial = self.is_partial_name(name)
                        if partial and not remove_stale_partials:
                            continue
                        if not partial and not build_index:
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue  # 扫描期间被删除等竞态，忽略

                    path = os.path.join(self._dir, name)
                    if not partial:
                        index[path] = (st.st_size, st.st_mtime)
                    elif now - st.st_mtime > self._partial_max_age_seconds:
                        try:
                            os.remove(path)
                            removed += 1
                            logger.debug(f"已删除过期中间文件：{name}")
                        except FileNotFoundError:
                            pass
                        except OSError as e:
                            logger.warning(f"删除过期中间文件失败：{path}：{e}")
        except OSError as e:
            logger.warning(f"扫描临时目录失败 {self._dir}：{e}")
            return None, removed

        return (index if build_index else None), removed


def _read_number(config: Any, key: str, default: float, valid: Callable[[float], bool], expect: str) -> float:
    """从配置读取数值；类型不对或超出范围时返回默认值"""
    if config is None:
        return default
    try:
        value = config.get(key, default)
    except Exception as e:
        logger.debug(f"读取配置 {key} 失败，使用默认值 {default}：{e}")
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if isinstance(value, (str, bool)):
            logger.warning(f"配置 {key} 应为数字，实际为 {value!r}，使用默认值 {default}")
        return default
    if not math.isfinite(value) or not valid(value):
        logger.warning(f"配置 {key}={value!r} 超出合理范围（应 {expect}），使用默认值 {default}")
        return default
    return value
