"""
临时下载目录 LRU 缓存测试

时间全部通过注入的 clock 和 os.utime 设置的 mtime 控制，保证结果确定。
record_use 会把 mtime 设为真实的当前时间，所以基准时间取真实的 time.time()。
"""

import asyncio
import logging
import os
import time
from unittest.mock import MagicMock

import pytest

from similubot.utils.temp_cache import CacheReport, TempCacheManager

HOUR = 3600


class FakeClock:
    """可手动推进的时钟"""

    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeConfig:
    """模拟 ConfigManager.get 的点号键读取"""

    def __init__(self, data):
        self.data = data

    def get(self, key, default=None):
        return self.data.get(key, default)


def make_file(directory, name, size=100, mtime=None):
    path = os.path.join(str(directory), name)
    with open(path, "wb") as f:
        f.write(b"x" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def mtime_of(path):
    return os.stat(path).st_mtime


@pytest.fixture
def base_now():
    return time.time()


@pytest.fixture
def clock(base_now):
    return FakeClock(base_now)


@pytest.fixture
def temp_dir(tmp_path):
    d = tmp_path / "temp"
    d.mkdir()
    return d


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def clear(self):
        self.records.clear()


@pytest.fixture
def cache_log():
    """直接在 similubot.cache 上挂一个收集器（项目日志配置会关闭 similubot 的 propagate）"""
    lg = logging.getLogger("similubot.cache")
    handler = _ListHandler()
    lg.addHandler(handler)
    old_level = lg.level
    lg.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        lg.removeHandler(handler)
        lg.setLevel(old_level)


def manager(temp_dir, clock, max_bytes=1000, **kwargs):
    kwargs.setdefault("protect_recent_seconds", 1800)
    kwargs.setdefault("partial_max_age_seconds", 3600)
    return TempCacheManager(str(temp_dir), max_bytes=max_bytes, clock=clock, **kwargs)


def forbid_io(monkeypatch):
    """任何文件系统调用都直接失败"""

    def boom(*args, **kwargs):
        raise AssertionError(f"不应发生文件系统调用：{args!r}")

    for name in ("stat", "lstat", "remove", "unlink", "scandir", "listdir", "utime"):
        monkeypatch.setattr(os, name, boom)


# ---------------------------------------------------------------- 文件名分类


@pytest.mark.parametrize(
    "name",
    [
        "youtube_abc.m4a.part",
        "youtube_abc.m4a.part-Frag3",
        "youtube_abc.m4a.part-Frag3.part",
        "youtube_abc.m4a.ytdl",
        "youtube_abc.m4a.tmp",
        "youtube_abc.temp.m4a",
        "netease_1_song.mp3.1a2b3c4d.part",
    ],
)
def test_is_partial_name_true(name):
    assert TempCacheManager.is_partial_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "youtube_abc.m4a",
        "bilibili_BV1xx411c7mD.m4a",
        "bilibili_BV1xx411c7mD_p2.m4a",
        "netease_123_晴天.mp3",
        "netease_direct_0123456789abcdef.mp3",
        "catbox_files_abc.mp3",
        "catbox_litter_abc.mp3",
        "netease_1_party.mp3",
        "netease_1_a.temp.b.mp3",  # 标题里的 ".temp." 不在最终扩展名之前，不是中间文件
    ],
)
def test_is_partial_name_false(name):
    assert not TempCacheManager.is_partial_name(name)


# ---------------------------------------------------------------- scan


def test_scan_counts_only_final_files(tmp_path, temp_dir, clock):
    make_file(temp_dir, "youtube_a.m4a", 100)
    make_file(temp_dir, "bilibili_BV1.m4a", 200)
    make_file(temp_dir, "netease_1_x.mp3", 300)
    # 中间文件、点文件
    make_file(temp_dir, "youtube_b.m4a.part", 1000)
    make_file(temp_dir, "youtube_c.temp.m4a", 1000)
    make_file(temp_dir, "netease_2_y.mp3.deadbeef.part", 1000)
    make_file(temp_dir, ".DS_Store", 1000)
    make_file(temp_dir, ".gitkeep", 0)
    # 子目录（及其中的文件）
    sub = temp_dir / "sub"
    sub.mkdir()
    make_file(sub, "inner.mp3", 1000)
    # 符号链接（指向外部文件和内部文件）
    outside = make_file(tmp_path, "outside.mp3", 1000)
    os.symlink(outside, temp_dir / "link_out.mp3")
    os.symlink(temp_dir / "youtube_a.m4a", temp_dir / "link_in.m4a")

    m = manager(temp_dir, clock, max_bytes=10_000)
    report = m.scan()

    assert isinstance(report, CacheReport)
    assert report.file_count == 3
    assert report.total_bytes == 600
    assert report.max_bytes == 10_000
    assert report.deleted_files == 0
    assert report.over_limit is False
    assert m.total_bytes == 600
    assert m.file_count == 3
    # scan 不删除任何东西
    assert len(os.listdir(temp_dir)) == 11


def test_scan_creates_missing_dir(tmp_path, clock):
    missing = tmp_path / "nested" / "temp"
    m = TempCacheManager(str(missing), max_bytes=1000, clock=clock)
    report = m.scan()
    assert missing.is_dir()
    assert report.file_count == 0
    assert report.total_bytes == 0


def test_scan_reports_over_limit_without_deleting(temp_dir, clock, base_now):
    for i in range(5):
        make_file(temp_dir, f"youtube_{i}.m4a", 300, base_now - 10 * HOUR)
    m = manager(temp_dir, clock, max_bytes=1000)
    report = m.scan()
    assert report.over_limit is True
    assert m.over_limit is True
    assert report.file_count == 5


# ---------------------------------------------------------------- record_use


def test_record_use_updates_lru_order(temp_dir, clock, base_now):
    a = make_file(temp_dir, "youtube_a.m4a", 100, base_now - 10 * HOUR)  # 最旧
    b = make_file(temp_dir, "youtube_b.m4a", 100, base_now - 9 * HOUR)
    m = manager(temp_dir, clock, max_bytes=150, low_watermark_ratio=0.7, protect_recent_seconds=0)
    m.scan()

    m.record_use(a)
    assert mtime_of(a) > base_now - 60  # 被 utime 为当前时间

    report = m.enforce()
    assert report.deleted_files == 1
    assert os.path.exists(a)
    assert not os.path.exists(b)
    assert m.total_bytes == 100


def test_record_use_adds_new_file_to_index(temp_dir, clock):
    m = manager(temp_dir, clock, max_bytes=10_000)
    m.scan()
    assert m.file_count == 0

    path = make_file(temp_dir, "catbox_files_new.mp3", 250)
    m.record_use(path)
    assert m.file_count == 1
    assert m.total_bytes == 250

    # 同一文件再次使用不会重复计数；大小变化会被更新
    with open(path, "ab") as f:
        f.write(b"y" * 50)
    m.record_use(path)
    assert m.file_count == 1
    assert m.total_bytes == 300


def test_record_use_does_exactly_one_utime_and_one_stat(temp_dir, clock, monkeypatch):
    path = make_file(temp_dir, "youtube_a.m4a", 100)
    m = manager(temp_dir, clock)
    m.scan()

    calls = {"utime": 0, "stat": 0, "lstat": 0, "scandir": 0}
    real = {name: getattr(os, name) for name in calls}

    def counting(name):
        def wrapper(*args, **kwargs):
            calls[name] += 1
            return real[name](*args, **kwargs)

        return wrapper

    for name in calls:
        monkeypatch.setattr(os, name, counting(name))

    m.record_use(path)
    assert calls == {"utime": 1, "stat": 1, "lstat": 0, "scandir": 0}


def test_record_use_ignores_outside_missing_partial_and_symlink(tmp_path, temp_dir, clock, base_now):
    old = base_now - 10 * HOUR
    outside = make_file(tmp_path, "youtube_out.m4a", 100, old)
    partial = make_file(temp_dir, "youtube_p.m4a.part", 100, old)
    dotfile = make_file(temp_dir, ".DS_Store", 100, old)
    sub = temp_dir / "sub"
    sub.mkdir()
    nested = make_file(sub, "youtube_n.m4a", 100, old)
    target = make_file(tmp_path, "target.m4a", 100, old)
    link = temp_dir / "youtube_link.m4a"
    os.symlink(target, link)

    m = manager(temp_dir, clock)
    m.scan()
    assert m.file_count == 0

    for p in (outside, partial, dotfile, nested, str(link), str(temp_dir / "youtube_missing.m4a")):
        m.record_use(p)  # 不抛异常

    # 非法参数也不抛异常
    m.record_use(None)  # type: ignore[arg-type]
    m.record_use(12345)  # type: ignore[arg-type]
    m.record_use("")

    assert m.file_count == 0
    assert m.total_bytes == 0
    for p in (outside, partial, dotfile, nested, target):
        assert mtime_of(p) == pytest.approx(old, abs=0.01)


def test_record_use_missing_file_dropped_from_index(temp_dir, clock):
    path = make_file(temp_dir, "youtube_a.m4a", 100)
    m = manager(temp_dir, clock)
    m.scan()
    assert m.file_count == 1

    os.remove(path)
    m.record_use(path)
    assert m.file_count == 0
    assert m.total_bytes == 0


def test_record_use_accepts_relative_and_alias_paths(tmp_path, temp_dir, clock, monkeypatch):
    monkeypatch.chdir(tmp_path)
    make_file(temp_dir, "youtube_a.m4a", 100)
    make_file(temp_dir, "youtube_b.m4a", 200)
    make_file(temp_dir, "youtube_c.m4a", 300)
    alias = tmp_path / "alias"
    os.symlink(temp_dir, alias)

    m = TempCacheManager("temp", max_bytes=10_000, clock=clock)
    m.scan()
    assert m.file_count == 3

    m.record_use("./temp/youtube_a.m4a")
    m.record_use(os.path.join("temp", "youtube_b.m4a"))
    m.record_use(str(alias / "youtube_c.m4a"))  # 通过符号链接目录访问的同一目录
    assert m.file_count == 3
    assert m.total_bytes == 600


# ---------------------------------------------------------------- enforce


def test_enforce_under_cap_does_no_io(temp_dir, clock, monkeypatch):
    make_file(temp_dir, "youtube_a.m4a", 100)
    make_file(temp_dir, "youtube_b.m4a", 100)
    m = manager(temp_dir, clock, max_bytes=1000)
    m.scan()

    forbid_io(monkeypatch)
    report = m.enforce(["youtube_a"])
    assert report.deleted_files == 0
    assert report.total_bytes == 200
    assert report.over_limit is False
    assert m.over_limit is False


def test_enforce_deletes_oldest_first_to_low_watermark(temp_dir, clock, base_now, monkeypatch):
    paths = [make_file(temp_dir, f"youtube_{i}.m4a", 100, base_now - (20 - i) * HOUR) for i in range(10)]
    m = manager(temp_dir, clock, max_bytes=800, low_watermark_ratio=0.8)
    m.scan()
    assert m.total_bytes == 1000

    report = m.enforce()
    # 1000 -> 低水位 640 以下：删掉最旧的 4 个，剩 600
    assert report.deleted_files == 4
    assert report.freed_bytes == 400
    assert report.total_bytes == 600
    assert report.file_count == 6
    assert report.over_limit is False
    assert [os.path.exists(p) for p in paths] == [False] * 4 + [True] * 6

    # 迟滞：再加一个小文件（700 <= 800）不会触发任何删除，也不做 IO
    new = make_file(temp_dir, "youtube_new.m4a", 100)
    m.record_use(new)
    assert m.total_bytes == 700
    forbid_io(monkeypatch)
    report = m.enforce()
    assert report.deleted_files == 0
    assert report.total_bytes == 700


def test_enforce_logs_one_info_summary(temp_dir, clock, base_now, cache_log):
    for i in range(3):
        make_file(temp_dir, f"youtube_{i}.m4a", 1024 * 1024, base_now - (10 - i) * HOUR)
    m = manager(temp_dir, clock, max_bytes=2 * 1024 * 1024, low_watermark_ratio=0.5)
    m.scan()
    cache_log.clear()
    m.enforce()
    infos = [r for r in cache_log.records if r.levelno == logging.INFO]
    assert len(infos) == 1
    msg = infos[0].getMessage()
    assert "2 个文件" in msg
    assert "2.0 MB" in msg and "1.0 MB" in msg


def test_enforce_respects_protect_and_release(temp_dir, clock, base_now):
    a = make_file(temp_dir, "youtube_a.m4a", 100, base_now - 10 * HOUR)
    b = make_file(temp_dir, "youtube_b.m4a", 100, base_now - 9 * HOUR)
    m = manager(temp_dir, clock, max_bytes=150, low_watermark_ratio=0.7)
    m.scan()

    m.protect(1234, a)
    report = m.enforce()
    assert os.path.exists(a)
    assert not os.path.exists(b)
    assert report.deleted_files == 1

    # 释放后可以被淘汰
    c = make_file(temp_dir, "youtube_c.m4a", 100, base_now - 8 * HOUR)
    m.scan()
    m.release(1234)
    m.release("unknown-key")  # 未知 key 无副作用
    report = m.enforce()
    assert not os.path.exists(a)
    assert os.path.exists(c)
    assert report.deleted_files == 1


def test_protect_accepts_relative_path(tmp_path, temp_dir, clock, base_now, monkeypatch):
    monkeypatch.chdir(tmp_path)
    make_file(temp_dir, "youtube_a.m4a", 100, base_now - 10 * HOUR)
    m = TempCacheManager("temp", max_bytes=50, clock=clock)
    m.scan()
    m.protect("guild", "./temp/youtube_a.m4a")
    report = m.enforce()
    assert report.deleted_files == 0
    assert report.over_limit is True


def test_enforce_respects_recent_window(temp_dir, clock, base_now):
    old = make_file(temp_dir, "youtube_old.m4a", 100, base_now - 2 * HOUR)
    recent = make_file(temp_dir, "youtube_recent.m4a", 100, base_now - 10 * 60)  # 10 分钟前
    m = manager(temp_dir, clock, max_bytes=50, protect_recent_seconds=1800)
    m.scan()

    report = m.enforce()
    assert not os.path.exists(old)
    assert os.path.exists(recent)
    assert report.over_limit is True

    # 时间推进到窗口之外后可以淘汰
    clock.now = base_now + 1800
    report = m.enforce()
    assert not os.path.exists(recent)
    assert report.total_bytes == 0
    assert report.over_limit is False


def test_enforce_respects_prefixes(temp_dir, clock, base_now):
    q1 = make_file(temp_dir, "bilibili_BV1abc.m4a", 100, base_now - 10 * HOUR)
    q2 = make_file(temp_dir, "bilibili_BV1abc_p2.m4a", 100, base_now - 9 * HOUR)
    other = make_file(temp_dir, "youtube_x.m4a", 100, base_now - 8 * HOUR)
    m = manager(temp_dir, clock, max_bytes=250, low_watermark_ratio=0.5)
    m.scan()

    # 空前缀和非字符串前缀会被忽略，不会意外保护所有文件
    report = m.enforce(["bilibili_BV1abc", "", None])  # type: ignore[list-item]
    assert os.path.exists(q1)
    assert os.path.exists(q2)
    assert not os.path.exists(other)
    assert report.deleted_files == 1
    assert report.over_limit is False  # 200 <= 250


def test_enforce_over_limit_when_everything_protected(temp_dir, clock, base_now, monkeypatch):
    a = make_file(temp_dir, "youtube_a.m4a", 100, base_now - 10 * HOUR)
    b = make_file(temp_dir, "youtube_b.m4a", 100, base_now - 60)  # 最近使用
    c = make_file(temp_dir, "netease_1_c.mp3", 100, base_now - 10 * HOUR)
    m = manager(temp_dir, clock, max_bytes=100)
    m.scan()
    m.protect("guild", a)

    # 所有文件都受保护：不应 stat 或删除任何文件
    def boom(*args, **kwargs):
        raise AssertionError("受保护文件不应被检查或删除")

    monkeypatch.setattr(os, "remove", boom)
    monkeypatch.setattr(os, "stat", boom)
    report = m.enforce(["netease_1_"])
    monkeypatch.undo()

    assert report.deleted_files == 0
    assert report.total_bytes == 300
    assert report.over_limit is True
    assert all(os.path.exists(p) for p in (a, b, c))


def test_enforce_restat_skips_file_touched_after_scan(temp_dir, clock, base_now):
    a = make_file(temp_dir, "youtube_a.m4a", 100, base_now - 10 * HOUR)
    b = make_file(temp_dir, "youtube_b.m4a", 100, base_now - 9 * HOUR)
    m = manager(temp_dir, clock, max_bytes=150, low_watermark_ratio=0.5)
    m.scan()

    # 扫描之后 a 被直接使用（未经 record_use），索引里仍是旧 mtime
    os.utime(a, (base_now, base_now))

    report = m.enforce()
    assert os.path.exists(a)
    assert not os.path.exists(b)
    assert report.deleted_files == 1
    assert report.total_bytes == 100


def test_enforce_drops_missing_file_from_index(temp_dir, clock, base_now):
    a = make_file(temp_dir, "youtube_a.m4a", 100, base_now - 10 * HOUR)
    b = make_file(temp_dir, "youtube_b.m4a", 100, base_now - 9 * HOUR)
    c = make_file(temp_dir, "youtube_c.m4a", 100, base_now - 8 * HOUR)
    m = manager(temp_dir, clock, max_bytes=250, low_watermark_ratio=0.5)
    m.scan()

    os.remove(a)  # 外部删除
    report = m.enforce()
    assert report.deleted_files == 1  # a 不计入删除
    assert report.freed_bytes == 100
    assert not os.path.exists(b)
    assert os.path.exists(c)
    assert report.file_count == 1
    assert report.total_bytes == 100


def test_enforce_skips_files_that_fail_to_delete(temp_dir, clock, base_now, monkeypatch, cache_log):
    a = make_file(temp_dir, "youtube_a.m4a", 100, base_now - 10 * HOUR)
    b = make_file(temp_dir, "youtube_b.m4a", 100, base_now - 9 * HOUR)
    m = manager(temp_dir, clock, max_bytes=150, low_watermark_ratio=0.5)
    m.scan()

    real_remove = os.remove
    attempts = []

    def flaky_remove(path, *args, **kwargs):
        attempts.append(path)
        if os.path.basename(path) == "youtube_a.m4a":
            raise PermissionError("denied")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "remove", flaky_remove)
    report = m.enforce()
    assert os.path.exists(a)
    assert not os.path.exists(b)
    assert report.deleted_files == 1
    assert any("删除文件失败" in r.getMessage() for r in cache_log.records if r.levelno == logging.WARNING)

    # 之后的 enforce 不再反复尝试删除失败的文件（直到下一次全量扫描）
    c = make_file(temp_dir, "youtube_c.m4a", 100)
    m.record_use(c)
    clock.now = base_now + 2 * HOUR  # c 已不在最近使用窗口内
    attempts.clear()
    report = m.enforce()
    assert [os.path.basename(p) for p in attempts] == ["youtube_c.m4a"]
    assert report.deleted_files == 1
    assert os.path.exists(a)

    # 全量扫描后重新允许尝试
    m.scan()
    assert m._undeletable == set()


def test_enforce_rechecks_protection_added_during_pass(temp_dir, clock, base_now, monkeypatch):
    a = make_file(temp_dir, "youtube_a.m4a", 100, base_now - 10 * HOUR)
    b = make_file(temp_dir, "youtube_b.m4a", 100, base_now - 9 * HOUR)
    c = make_file(temp_dir, "youtube_c.m4a", 100, base_now - 8 * HOUR)
    m = manager(temp_dir, clock, max_bytes=250, low_watermark_ratio=0.1)
    m.scan()

    real_remove = os.remove

    def remove_then_protect(path, *args, **kwargs):
        real_remove(path, *args, **kwargs)
        # 模拟删除过程中事件循环开始播放 b
        m.protect("guild", b)

    monkeypatch.setattr(os, "remove", remove_then_protect)
    report = m.enforce()
    assert not os.path.exists(a)
    assert os.path.exists(b)
    assert not os.path.exists(c)
    assert report.deleted_files == 2


def test_unbounded_when_max_bytes_not_positive(temp_dir, clock, base_now):
    for i in range(3):
        make_file(temp_dir, f"youtube_{i}.m4a", 100, base_now - 10 * HOUR)
    for max_bytes in (0, -1):
        m = manager(temp_dir, clock, max_bytes=max_bytes)
        report = m.maintain()
        assert report.deleted_files == 0
        assert report.over_limit is False
        assert m.over_limit is False
        assert report.file_count == 3


def test_enforce_before_scan_is_noop(temp_dir, clock, base_now, monkeypatch):
    make_file(temp_dir, "youtube_a.m4a", 5000, base_now - 10 * HOUR)
    m = manager(temp_dir, clock, max_bytes=100)
    forbid_io(monkeypatch)
    report = m.enforce()
    assert report.deleted_files == 0
    assert report.file_count == 0


# ---------------------------------------------------------------- clean_partials / maintain


PARTIAL_NAMES = [
    "youtube_a.m4a.part",
    "youtube_a.m4a.part-Frag3",
    "youtube_a.m4a.ytdl",
    "youtube_b.temp.m4a",
    "netease_1_song.mp3.1a2b3c4d.part",
    "something.tmp",
]


def test_clean_partials_removes_only_stale_partials(temp_dir, clock, base_now):
    stale = base_now - 2 * HOUR
    fresh = base_now - 10 * 60
    stale_paths = [make_file(temp_dir, "old_" + n, 10, stale) for n in PARTIAL_NAMES]
    fresh_paths = [make_file(temp_dir, "new_" + n, 10, fresh) for n in PARTIAL_NAMES]
    final_old = make_file(temp_dir, "youtube_final.m4a", 10, base_now - 100 * HOUR)
    dot_old = make_file(temp_dir, ".hidden.part", 10, stale)
    sub = temp_dir / "dir.part"
    sub.mkdir()
    os.utime(sub, (stale, stale))

    m = manager(temp_dir, clock, partial_max_age_seconds=3600)
    removed = m.clean_partials()

    assert removed == len(PARTIAL_NAMES)
    assert not any(os.path.exists(p) for p in stale_paths)
    assert all(os.path.exists(p) for p in fresh_paths)
    assert os.path.exists(final_old)
    assert os.path.exists(dot_old)
    assert sub.is_dir()


def test_clean_partials_does_not_follow_symlinks(tmp_path, temp_dir, clock, base_now):
    stale = base_now - 2 * HOUR
    target = make_file(tmp_path, "target.part", 10, stale)
    link = temp_dir / "link.part"
    os.symlink(target, link)
    os.utime(link, (stale, stale), follow_symlinks=False)

    m = manager(temp_dir, clock)
    assert m.clean_partials() == 0
    assert os.path.exists(target)
    assert os.path.islink(link)


def test_maintain_single_scandir_cleans_and_enforces(temp_dir, clock, base_now, monkeypatch):
    for i in range(10):
        make_file(temp_dir, f"youtube_{i}.m4a", 100, base_now - (20 - i) * HOUR)
    make_file(temp_dir, "youtube_x.m4a.part", 5000, base_now - 2 * HOUR)  # 过期
    fresh_part = make_file(temp_dir, "youtube_y.m4a.part", 5000, base_now - 60)  # 正在下载
    m = manager(temp_dir, clock, max_bytes=800, low_watermark_ratio=0.8)

    real_scandir = os.scandir
    count = {"n": 0}

    def counting_scandir(*args, **kwargs):
        count["n"] += 1
        return real_scandir(*args, **kwargs)

    monkeypatch.setattr(os, "scandir", counting_scandir)
    report = m.maintain(["youtube_0"])
    assert count["n"] == 1

    assert report.partials_removed == 1
    assert os.path.exists(fresh_part)
    assert report.deleted_files == 4
    # youtube_0 被前缀保护，所以删除的是 1..4
    assert os.path.exists(temp_dir / "youtube_0.m4a")
    assert not any(os.path.exists(temp_dir / f"youtube_{i}.m4a") for i in range(1, 5))
    assert report.total_bytes == 600
    assert report.over_limit is False


def test_maintain_keeps_concurrent_changes(temp_dir, clock, base_now, monkeypatch):
    """目录列出之后、新索引生效之前发生的 record_use / 删除不会被扫描结果覆盖"""
    a = make_file(temp_dir, "youtube_a.m4a", 100, base_now - 10 * HOUR)
    m = manager(temp_dir, clock, max_bytes=10_000)

    real_scandir = os.scandir

    class ScandirThenConcurrentChanges:
        def __init__(self, path):
            self.it = real_scandir(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.it.close()
            return False

        def __iter__(self):
            yield from self.it
            # 目录已经列完：此时新下载完成一首，另一首被外部删除
            new = make_file(temp_dir, "youtube_new.m4a", 300)
            m.record_use(new)
            os.remove(a)
            m.record_use(a)

    monkeypatch.setattr(os, "scandir", ScandirThenConcurrentChanges)
    m.maintain()
    monkeypatch.undo()
    assert m.file_count == 1
    assert m.total_bytes == 300


def test_maintain_async_and_enforce_async(temp_dir, clock, base_now):
    for i in range(10):
        make_file(temp_dir, f"youtube_{i}.m4a", 100, base_now - (20 - i) * HOUR)
    make_file(temp_dir, "youtube_x.m4a.ytdl", 10, base_now - 2 * HOUR)
    m = manager(temp_dir, clock, max_bytes=800)

    async def run():
        report = await m.maintain_async(iter(["youtube_9"]))
        again = await m.enforce_async(x for x in ["youtube_9"])
        return report, again

    report, again = asyncio.run(run())
    assert report.partials_removed == 1
    assert report.deleted_files == 4
    assert report.total_bytes == 600
    assert again.deleted_files == 0


# ---------------------------------------------------------------- from_config


def test_from_config_none_uses_defaults(temp_dir):
    m = TempCacheManager.from_config(str(temp_dir), None)
    assert m.max_bytes == 10 * 1024 ** 3
    assert m._low_watermark_ratio == 0.8
    assert m._protect_recent_seconds == 1800
    assert m._partial_max_age_seconds == 3600


def test_from_config_magicmock_uses_defaults(temp_dir):
    m = TempCacheManager.from_config(str(temp_dir), MagicMock())
    assert m.max_bytes == 10 * 1024 ** 3
    assert m._low_watermark_ratio == 0.8
    assert m._protect_recent_seconds == 1800
    assert m._partial_max_age_seconds == 3600


def test_from_config_reads_values_including_fractional_gb(temp_dir):
    config = FakeConfig(
        {
            "download.cache.max_size_gb": 0.5,
            "download.cache.low_watermark_ratio": 0.7,
            "download.cache.protect_recent_minutes": 0,
            "download.cache.partial_max_age_minutes": 15,
        }
    )
    m = TempCacheManager.from_config(str(temp_dir), config)
    assert m.max_bytes == 512 * 1024 * 1024
    assert m._low_watermark_ratio == 0.7
    assert m._protect_recent_seconds == 0
    assert m._partial_max_age_seconds == 900


def test_from_config_real_config_manager_shape(temp_dir):
    """与 ConfigManager.get 的点号查找行为一致：缺失键时返回默认值"""
    config = FakeConfig({"download.cache.max_size_gb": 2})
    m = TempCacheManager.from_config(str(temp_dir), config)
    assert m.max_bytes == 2 * 1024 ** 3
    assert m._low_watermark_ratio == 0.8


@pytest.mark.parametrize("bad", ["10", True, False, None, [1], {"a": 1}, MagicMock()])
def test_from_config_bad_types_use_defaults(temp_dir, bad):
    config = FakeConfig(
        {
            "download.cache.max_size_gb": bad,
            "download.cache.low_watermark_ratio": bad,
            "download.cache.protect_recent_minutes": bad,
            "download.cache.partial_max_age_minutes": bad,
        }
    )
    m = TempCacheManager.from_config(str(temp_dir), config)
    assert m.max_bytes == 10 * 1024 ** 3
    assert m._low_watermark_ratio == 0.8
    assert m._protect_recent_seconds == 1800
    assert m._partial_max_age_seconds == 3600


@pytest.mark.parametrize(
    "key, value",
    [
        ("download.cache.max_size_gb", 0),
        ("download.cache.max_size_gb", -1),
        ("download.cache.max_size_gb", float("nan")),
        ("download.cache.max_size_gb", float("inf")),
        ("download.cache.low_watermark_ratio", 1.0),
        ("download.cache.low_watermark_ratio", 0.05),
        ("download.cache.low_watermark_ratio", -0.5),
        ("download.cache.protect_recent_minutes", -5),
        ("download.cache.partial_max_age_minutes", -1),
        ("download.cache.partial_max_age_minutes", 0),  # 过小会误删进行中的下载
    ],
)
def test_from_config_out_of_range_uses_default_and_warns(temp_dir, cache_log, key, value):
    m = TempCacheManager.from_config(str(temp_dir), FakeConfig({key: value}))
    assert m.max_bytes == 10 * 1024 ** 3
    assert m._low_watermark_ratio == 0.8
    assert m._protect_recent_seconds == 1800
    assert m._partial_max_age_seconds == 3600
    warnings = [r for r in cache_log.records if r.levelno == logging.WARNING]
    assert any(key in r.getMessage() for r in warnings)


def test_from_config_get_raising_uses_defaults(temp_dir):
    config = MagicMock()
    config.get.side_effect = RuntimeError("boom")
    m = TempCacheManager.from_config(str(temp_dir), config)
    assert m.max_bytes == 10 * 1024 ** 3


def test_constructor_rejects_invalid_arguments(temp_dir):
    with pytest.raises(ValueError):
        TempCacheManager(str(temp_dir), low_watermark_ratio=0)
    with pytest.raises(ValueError):
        TempCacheManager(str(temp_dir), low_watermark_ratio=1.5)
    with pytest.raises(ValueError):
        TempCacheManager(str(temp_dir), protect_recent_seconds=-1)


def test_from_config_only_manages_provider_files(tmp_path):
    """误把 temp_dir 配成共享目录时，也不能删除非提供者写入的文件"""
    old = 1_000_000.0
    names = ["youtube_aaaaaaaaaaa.m4a", "notes.txt", "backup.tar.part", "netease_1_x.mp3.1a2b3c4d.part"]
    for name in names:
        path = tmp_path / name
        path.write_bytes(b"x" * 100)
        os.utime(path, (old, old))

    manager = TempCacheManager.from_config(str(tmp_path), None)
    manager._max_bytes = 50  # 强制超限
    manager._clock = lambda: old + 10 * 24 * 3600
    report = manager.maintain()

    assert report.deleted_files == 1 and report.partials_removed == 1
    assert sorted(os.listdir(tmp_path)) == ["backup.tar.part", "notes.txt"]
    manager.record_use(str(tmp_path / "notes.txt"))
    assert manager.file_count == 0
