"""
HealthMonitor 测试

覆盖 yt-dlp 平台连续运行环境类失败的统计与提醒、恢复消息、网易云运行环境类失败触发的
防抖会员复查、会员状态机转换表、缓存/磁盘维护检查，以及后台任务的启动与停止。
"""

import asyncio
import shutil
import sys
from collections import namedtuple
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import similubot.core.health_monitor as health_monitor
from similubot.core.health_monitor import ENVIRONMENT_KIND, HealthMonitor
from similubot.core.owner_notifier import OwnerNotifier
from similubot.provider.errors import ErrorKind
from similubot.utils.netease_member import MemberInfo, MemberProbe


GIB = 1024 ** 3
DiskUsage = namedtuple("DiskUsage", "total used free")
YT_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeNotifier:
    """记录 notify 调用；result 可为布尔值或按调用顺序消费的列表"""

    def __init__(self, enabled: bool = True, result=True, gate: asyncio.Event = None):
        self.enabled = enabled
        self.result = result
        self.gate = gate
        self.calls = []

    async def notify(self, key, title, description, *, level="warning", fields=None):
        self.calls.append(
            {"key": key, "title": title, "description": description, "level": level, "fields": list(fields or [])}
        )
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(self.result, list):
            return self.result.pop(0)
        return self.result

    def keys(self):
        return [c["key"] for c in self.calls]


class FakeConfig:
    def __init__(self, values=None, member_interval=3600):
        self.values = dict(values or {})
        self.member_interval = member_interval

    def get(self, key, default=None):
        return self.values.get(key, default)

    def get_netease_member_validity_check_interval(self):
        return self.member_interval


class FakeMemberAuth:
    """按顺序返回预设的探测结果（最后一个结果会一直重复）"""

    def __init__(self, statuses=("valid",), enabled=True):
        self.statuses = list(statuses)
        self.enabled = enabled
        self.probe_calls = 0

    def is_enabled(self):
        return self.enabled

    async def probe_status(self):
        self.probe_calls += 1
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        info = None
        if status in ("valid", "no_vip"):
            info = MemberInfo(user_id=1, nickname="测试账号", vip_type=11 if status == "valid" else 0,
                              is_valid=True, last_check=0.0)
        return MemberProbe(status, info, f"detail-{status}")


async def drain(monitor: HealthMonitor) -> None:
    """等待监控器安排的一次性任务全部完成"""
    for _ in range(10):
        await asyncio.sleep(0)
        pending = list(monitor._pending_tasks)
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


def make_monitor(notifier=None, config=None, **kwargs):
    notifier = notifier or FakeNotifier()
    clock = kwargs.pop("clock", FakeClock())
    monitor = HealthMonitor(notifier, config if config is not None else FakeConfig(), clock=clock, **kwargs)
    return monitor, notifier, clock


def env_fail(monitor, provider="YouTube", detail="ERROR: unable to extract player response", times=1):
    for _ in range(times):
        monitor.on_provider_result(provider, "extract", YT_URL, False, ENVIRONMENT_KIND, detail)


def test_environment_kind_matches_error_kind():
    assert ENVIRONMENT_KIND == ErrorKind.ENVIRONMENT


# ----------------------------------------------------------------------
# yt-dlp 平台连续失败
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fifth_environment_failure_alerts():
    monitor, notifier, _ = make_monitor()

    env_fail(monitor, times=4)
    await drain(monitor)
    assert notifier.calls == []

    env_fail(monitor)
    await drain(monitor)
    assert notifier.keys() == ["ytdlp.youtube.failing"]
    call = notifier.calls[0]
    assert "YouTube" in call["title"] and "5" in call["title"]
    fields = dict(call["fields"])
    from yt_dlp.version import __version__ as installed
    assert fields["yt-dlp 版本"] == installed
    assert "unable to extract player response" in fields["最近一次错误"]


@pytest.mark.asyncio
async def test_content_network_unknown_failures_neither_count_nor_reset():
    monitor, notifier, _ = make_monitor()

    env_fail(monitor, times=3)
    for kind in (ErrorKind.CONTENT, ErrorKind.NETWORK, ErrorKind.UNKNOWN, None):
        monitor.on_provider_result("YouTube", "extract", YT_URL, False, kind, "Video unavailable")
    await drain(monitor)
    assert notifier.calls == []

    env_fail(monitor, times=2)
    await drain(monitor)
    assert notifier.keys() == ["ytdlp.youtube.failing"]


@pytest.mark.asyncio
async def test_success_resets_streak_without_recovery_when_not_alerted():
    monitor, notifier, _ = make_monitor()

    env_fail(monitor, times=4)
    monitor.on_provider_result("YouTube", "download", YT_URL, True)
    env_fail(monitor, times=4)
    await drain(monitor)
    assert notifier.calls == []


@pytest.mark.asyncio
async def test_recovery_sent_once_after_alert():
    monitor, notifier, _ = make_monitor()

    env_fail(monitor, times=5)
    await drain(monitor)
    monitor.on_provider_result("YouTube", "extract", YT_URL, True)
    await drain(monitor)
    monitor.on_provider_result("YouTube", "extract", YT_URL, True)
    await drain(monitor)

    assert notifier.keys() == ["ytdlp.youtube.failing", "ytdlp.youtube.recovered"]
    assert notifier.calls[1]["level"] == "info"
    assert "已恢复" in notifier.calls[1]["title"]


@pytest.mark.asyncio
async def test_no_recovery_when_alert_was_not_delivered():
    monitor, notifier, _ = make_monitor(FakeNotifier(result=False))

    env_fail(monitor, times=5)
    await drain(monitor)
    monitor.on_provider_result("YouTube", "extract", YT_URL, True)
    await drain(monitor)

    assert notifier.keys() == ["ytdlp.youtube.failing"]


@pytest.mark.asyncio
async def test_recovery_logged_in_log_only_mode():
    monitor, notifier, _ = make_monitor(FakeNotifier(enabled=False, result=False))

    env_fail(monitor, times=5)
    await drain(monitor)
    monitor.on_provider_result("YouTube", "extract", YT_URL, True)
    await drain(monitor)

    assert notifier.keys() == ["ytdlp.youtube.failing", "ytdlp.youtube.recovered"]


@pytest.mark.asyncio
async def test_recovery_follows_when_success_arrives_during_alert_send():
    gate = asyncio.Event()
    monitor, notifier, _ = make_monitor(FakeNotifier(gate=gate))

    env_fail(monitor, times=5)
    await asyncio.sleep(0)
    monitor.on_provider_result("YouTube", "extract", YT_URL, True)
    gate.set()
    await drain(monitor)

    assert notifier.keys() == ["ytdlp.youtube.failing", "ytdlp.youtube.recovered"]


@pytest.mark.asyncio
async def test_not_a_bot_suggests_cookies_or_proxy():
    monitor, notifier, _ = make_monitor()

    env_fail(monitor, detail="ERROR: [youtube] x: Sign in to confirm you're NOT A BOT. Use --cookies", times=5)
    await drain(monitor)

    suggestion = dict(notifier.calls[0]["fields"])["建议操作"]
    assert "ytdlp.cookies_file" in suggestion
    assert "ytdlp.proxies.youtube" in suggestion
    assert "pip install" not in suggestion


@pytest.mark.asyncio
async def test_other_errors_suggest_upgrade():
    monitor, notifier, _ = make_monitor()

    env_fail(monitor, provider="Bilibili", detail="ERROR: [BiliBili] 412 Precondition Failed", times=5)
    await drain(monitor)

    assert notifier.keys() == ["ytdlp.bilibili.failing"]
    suggestion = dict(notifier.calls[0]["fields"])["建议操作"]
    assert 'pip install -U "yt-dlp[default]"' in suggestion
    assert "cookies_file" not in suggestion


@pytest.mark.asyncio
async def test_version_unknown_when_yt_dlp_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "yt_dlp.version", None)  # 导入时抛出 ImportError
    monitor, notifier, _ = make_monitor()

    env_fail(monitor, times=5)
    await drain(monitor)

    assert dict(notifier.calls[0]["fields"])["yt-dlp 版本"].startswith("未知")


@pytest.mark.asyncio
async def test_platforms_counted_separately_and_others_ignored():
    monitor, notifier, _ = make_monitor()

    env_fail(monitor, provider="YouTube", times=4)
    env_fail(monitor, provider="Bilibili", times=4)
    env_fail(monitor, provider="Catbox", times=10)
    env_fail(monitor, provider="SoundCloud", times=10)
    await drain(monitor)
    assert notifier.calls == []


@pytest.mark.asyncio
async def test_on_provider_result_never_raises():
    class BrokenNotifier(FakeNotifier):
        async def notify(self, *args, **kwargs):
            raise RuntimeError("boom")

    monitor, _, _ = make_monitor(BrokenNotifier())
    monitor.on_provider_result(None, None, None, False, object(), None)
    monitor.on_provider_result(MagicMock(), "extract", YT_URL, False, ENVIRONMENT_KIND, MagicMock())
    env_fail(monitor, times=5)
    await drain(monitor)


@pytest.mark.asyncio
async def test_results_reported_from_worker_thread_are_handled_on_loop(disk):
    monitor, notifier, _ = make_monitor()
    monitor.start()
    try:
        await asyncio.to_thread(env_fail, monitor, "YouTube", "ERROR: x", 5)
        for _ in range(5):
            await asyncio.sleep(0)
        await drain(monitor)
    finally:
        await monitor.stop()
    assert "ytdlp.youtube.failing" in notifier.keys()


@pytest.mark.asyncio
async def test_end_to_end_with_real_notifier_cooldown():
    """真实 OwnerNotifier：持续失败只发送一次私信，恢复后发送一次恢复消息"""
    user = SimpleNamespace(sent=[])

    async def send(*, embed):
        user.sent.append(embed)

    user.send = send
    bot = SimpleNamespace(wait_until_ready=MagicMock(side_effect=lambda: asyncio.sleep(0)),
                          get_user=lambda _id: user, fetch_user=None)
    clock = FakeClock()
    notifier = OwnerNotifier(bot, "42", clock=clock)
    monitor = HealthMonitor(notifier, None, clock=clock)

    env_fail(monitor, times=12)
    await drain(monitor)
    assert [e.title for e in user.sent] == ["YouTube 连续 5 次运行环境类失败"]

    monitor.on_provider_result("YouTube", "extract", YT_URL, True)
    await drain(monitor)
    assert [e.title for e in user.sent][-1] == "YouTube 已恢复"
    assert len(user.sent) == 2


# ----------------------------------------------------------------------
# 网易云运行环境类失败触发会员复查
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_netease_environment_failure_triggers_debounced_recheck():
    auth = FakeMemberAuth(["valid"])
    monitor, _, clock = make_monitor(member_auth=auth)

    monitor.on_provider_result("NetEase", "download", "https://music.163.com/song?id=1", False, ENVIRONMENT_KIND, "x")
    await drain(monitor)
    assert auth.probe_calls == 1

    clock.advance(599)
    monitor.on_provider_result("NetEase", "download", "u", False, ENVIRONMENT_KIND, "x")
    await drain(monitor)
    assert auth.probe_calls == 1

    clock.advance(1)
    monitor.on_provider_result("NetEase", "download", "u", False, ENVIRONMENT_KIND, "x")
    await drain(monitor)
    assert auth.probe_calls == 2


@pytest.mark.asyncio
async def test_netease_other_results_do_not_trigger_recheck():
    auth = FakeMemberAuth(["valid"])
    monitor, _, _ = make_monitor(member_auth=auth)

    monitor.on_provider_result("NetEase", "extract", "u", False, ErrorKind.CONTENT, "VIP only")
    monitor.on_provider_result("NetEase", "extract", "u", False, ErrorKind.NETWORK, "timeout")
    monitor.on_provider_result("NetEase", "extract", "u", True)
    await drain(monitor)
    assert auth.probe_calls == 0


@pytest.mark.asyncio
async def test_netease_recheck_skipped_without_enabled_member_auth():
    disabled = FakeMemberAuth(["valid"], enabled=False)
    monitor, _, _ = make_monitor(member_auth=disabled)
    monitor.on_provider_result("NetEase", "download", "u", False, ENVIRONMENT_KIND, "x")
    await drain(monitor)
    assert disabled.probe_calls == 0

    monitor, _, _ = make_monitor()  # 未提供 member_auth
    monitor.on_provider_result("NetEase", "download", "u", False, ENVIRONMENT_KIND, "x")
    await drain(monitor)
    assert await monitor.check_member_once() is None


# ----------------------------------------------------------------------
# 会员状态机
# ----------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history, new_status, expected_key, title_part, level",
    [
        ([], "invalid", "netease.cookie_invalid", "启动检查", "error"),
        (["valid"], "invalid", "netease.cookie_invalid", "已失效", "error"),
        (["no_vip"], "invalid", "netease.cookie_invalid", "已失效", "error"),
        (["invalid"], "valid", "netease.recovered", "已恢复", "info"),
        (["no_vip"], "valid", "netease.recovered", "已恢复", "info"),
        ([], "no_vip", "netease.no_vip", "VIP", "warning"),
        (["valid"], "no_vip", "netease.no_vip", "VIP", "warning"),
        (["invalid"], "no_vip", "netease.no_vip", "VIP", "warning"),
        ([], "valid", None, None, None),
        (["valid"], "valid", None, None, None),
        (["invalid"], "invalid", None, None, None),
        (["no_vip"], "no_vip", None, None, None),
    ],
)
async def test_member_transitions(history, new_status, expected_key, title_part, level):
    auth = FakeMemberAuth(history + [new_status])
    monitor, notifier, _ = make_monitor(member_auth=auth)

    for _ in history:
        await monitor.check_member_once()
    notifier.calls.clear()

    assert await monitor.check_member_once() == new_status
    if expected_key is None:
        assert notifier.calls == []
    else:
        assert notifier.keys() == [expected_key]
        call = notifier.calls[0]
        assert title_part in call["title"]
        assert call["level"] == level
        assert ("检查结果", f"detail-{new_status}") in call["fields"]


@pytest.mark.asyncio
async def test_invalid_alert_explains_impact_and_fix():
    monitor, notifier, _ = make_monitor(member_auth=FakeMemberAuth(["invalid"]))
    await monitor.check_member_once()
    description = notifier.calls[0]["description"]
    assert "netease_member.cookies.MUSIC_U" in description
    assert "重启" in description
    assert "免费外链" in description


@pytest.mark.asyncio
@pytest.mark.parametrize("unclear", ["error", "disabled"])
async def test_error_keeps_state(unclear):
    auth = FakeMemberAuth(["valid", unclear, unclear, "invalid"])
    monitor, notifier, _ = make_monitor(member_auth=auth)

    assert await monitor.check_member_once() == "valid"
    assert await monitor.check_member_once() == unclear
    assert await monitor.check_member_once() == unclear
    assert notifier.calls == []
    assert monitor._member_state == "valid"

    await monitor.check_member_once()
    assert notifier.keys() == ["netease.cookie_invalid"]
    assert "已失效" in notifier.calls[0]["title"]  # 不是启动检查


@pytest.mark.asyncio
async def test_error_before_first_result_keeps_unknown_state():
    auth = FakeMemberAuth(["error", "invalid"])
    monitor, notifier, _ = make_monitor(member_auth=auth)

    await monitor.check_member_once()
    await monitor.check_member_once()
    assert "启动检查" in notifier.calls[0]["title"]


@pytest.mark.asyncio
async def test_undelivered_member_alert_is_retried_on_next_check():
    auth = FakeMemberAuth(["valid", "invalid", "invalid", "invalid", "invalid"])
    notifier = FakeNotifier(result=[False, True])
    monitor, _, _ = make_monitor(notifier, member_auth=auth)

    await monitor.check_member_once()   # valid，无提醒
    await monitor.check_member_once()   # invalid，提醒未送达（例如冷却中或临时错误）
    await monitor.check_member_once()   # 仍 invalid，重试并送达
    await monitor.check_member_once()   # 已送达，不再提醒

    assert notifier.keys() == ["netease.cookie_invalid", "netease.cookie_invalid"]


@pytest.mark.asyncio
async def test_probe_exception_is_error():
    class BrokenAuth(FakeMemberAuth):
        async def probe_status(self):
            raise RuntimeError("boom")

    monitor, notifier, _ = make_monitor(member_auth=BrokenAuth())
    assert await monitor.check_member_once() == "error"
    assert notifier.calls == []


@pytest.mark.parametrize(
    "configured, expected",
    [(7200, 7200), (30, 60), (60, 60), (0, 3600), (-5, 3600), (True, 3600), ("600", 3600), (None, 3600)],
)
def test_member_check_interval_validation(configured, expected):
    monitor, _, _ = make_monitor(config=FakeConfig(member_interval=configured))
    assert monitor._member_check_interval() == expected


def test_member_check_interval_with_mock_or_missing_config():
    assert make_monitor(config=MagicMock())[0]._member_check_interval() == 3600
    monitor = HealthMonitor(FakeNotifier(), None)
    assert monitor._member_check_interval() == 3600
    assert monitor._maintenance_interval_seconds() == 3600


# ----------------------------------------------------------------------
# 缓存与磁盘维护
# ----------------------------------------------------------------------

@pytest.fixture
def disk(monkeypatch):
    """伪造 shutil.disk_usage，默认磁盘空间充足"""
    state = SimpleNamespace(usage=DiskUsage(100 * GIB, 50 * GIB, 50 * GIB), paths=[])

    def fake_disk_usage(path):
        state.paths.append(path)
        return state.usage

    monkeypatch.setattr(shutil, "disk_usage", fake_disk_usage)
    return state


def report(over_limit, total=12 * GIB, limit=10 * GIB):
    return SimpleNamespace(over_limit=over_limit, total_bytes=total, max_bytes=limit)


@pytest.mark.asyncio
async def test_maintenance_alerts_when_cache_still_over_limit(disk):
    calls = []

    async def maintain():
        calls.append(1)
        return report(True)

    monitor, notifier, _ = make_monitor(cache_maintenance=maintain)
    await monitor.run_maintenance_once()

    assert calls == [1]
    assert notifier.keys() == ["cache.over_limit"]
    assert "12.00 GB" in notifier.calls[0]["description"]
    assert "10.00 GB" in notifier.calls[0]["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [report(False), None, MagicMock(), SimpleNamespace()],
    ids=["within_limit", "none", "magicmock", "missing_attrs"],
)
async def test_maintenance_no_alert_without_over_limit(disk, result):
    async def maintain():
        return result

    monitor, notifier, _ = make_monitor(cache_maintenance=maintain)
    await monitor.run_maintenance_once()
    assert notifier.calls == []


@pytest.mark.asyncio
async def test_maintenance_error_still_checks_disk(disk):
    async def maintain():
        raise RuntimeError("scan failed")

    disk.usage = DiskUsage(100 * GIB, 97 * GIB, 3 * GIB)
    monitor, notifier, _ = make_monitor(cache_maintenance=maintain)
    await monitor.run_maintenance_once()
    assert notifier.keys() == ["disk.low"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "total_gib, free_gib, alert",
    [
        (1000, 4, True),     # 少于 5 GB
        (40, 4.5, True),     # 百分比 11.25% 足够，但少于 5 GB
        (100, 8, True),      # 多于 5 GB，但少于 10%
        (100, 10, False),
        (100, 50, False),
    ],
)
async def test_disk_thresholds(disk, total_gib, free_gib, alert):
    disk.usage = DiskUsage(int(total_gib * GIB), int((total_gib - free_gib) * GIB), int(free_gib * GIB))
    monitor, notifier, _ = make_monitor()
    await monitor.run_maintenance_once()

    if alert:
        assert notifier.keys() == ["disk.low"]
        description = notifier.calls[0]["description"]
        assert f"{free_gib:.1f} GB" in description
        assert f"{total_gib:.1f} GB" in description
    else:
        assert notifier.calls == []


@pytest.mark.asyncio
async def test_disk_thresholds_from_config(disk):
    disk.usage = DiskUsage(100 * GIB, 96 * GIB, 4 * GIB)
    config = FakeConfig({"alerts.disk_min_free_gb": 1, "alerts.disk_min_free_percent": 2.5})
    monitor, notifier, _ = make_monitor(config=config)
    await monitor.run_maintenance_once()
    assert notifier.calls == []

    # 布尔值与非数值配置被忽略，回退默认阈值（5 GB / 10%）
    config = FakeConfig({"alerts.disk_min_free_gb": True, "alerts.disk_min_free_percent": "1"})
    monitor, notifier, _ = make_monitor(config=config)
    await monitor.run_maintenance_once()
    assert notifier.keys() == ["disk.low"]


@pytest.mark.asyncio
async def test_disk_check_uses_existing_parent_for_missing_dir(disk, tmp_path):
    missing = tmp_path / "not" / "created" / "yet"
    monitor, _, _ = make_monitor(disk_path=str(missing))
    await monitor.run_maintenance_once()
    assert disk.paths == [str(tmp_path)]


# ----------------------------------------------------------------------
# 后台任务
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_start_is_idempotent_and_stop_cancels(disk):
    maintained = asyncio.Event()
    calls = []

    async def maintain():
        calls.append(1)
        maintained.set()
        return report(False)

    auth = FakeMemberAuth(["valid"])
    monitor, _, _ = make_monitor(cache_maintenance=maintain, member_auth=auth)

    monitor.start()
    tasks = dict(monitor._loop_tasks)
    monitor.start()
    assert monitor._loop_tasks == tasks
    assert set(tasks) == {"maintenance", "member"}

    await asyncio.wait_for(maintained.wait(), timeout=1)
    await asyncio.sleep(0)
    assert calls == [1]
    assert auth.probe_calls == 1

    await monitor.stop()
    assert all(task.cancelled() for task in tasks.values())
    assert monitor._loop_tasks == {}

    # 停止后可以重新启动
    monitor.start()
    assert set(monitor._loop_tasks) == {"maintenance", "member"}
    await monitor.stop()


@pytest.mark.asyncio
async def test_member_loop_not_started_when_disabled(disk):
    monitor, _, _ = make_monitor(member_auth=FakeMemberAuth(enabled=False))
    monitor.start()
    assert set(monitor._loop_tasks) == {"maintenance"}
    await monitor.stop()


@pytest.mark.asyncio
async def test_maintenance_loop_continues_after_errors(disk):
    calls = []
    done = asyncio.Event()

    async def maintain():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("first run fails")
        if len(calls) >= 3:
            done.set()
        return report(False)

    # 0.0001 分钟 = 6 毫秒
    config = FakeConfig({"download.cache.maintenance_interval_minutes": 0.0001})
    monitor, _, _ = make_monitor(config=config, cache_maintenance=maintain)
    monitor.start()
    try:
        await asyncio.wait_for(done.wait(), timeout=2)
    finally:
        await monitor.stop()
    assert len(calls) >= 3


@pytest.mark.asyncio
async def test_stop_without_start_is_safe():
    monitor, _, _ = make_monitor()
    await monitor.stop()
