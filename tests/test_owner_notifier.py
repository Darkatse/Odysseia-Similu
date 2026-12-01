"""
OwnerNotifier 测试

覆盖所有者 ID 规范化、私信嵌入消息内容、按键冷却、并发同键去重、
临时性失败释放冷却槽位、Forbidden/NotFound 暂停全部私信、未配置所有者时仅写日志。
"""

import asyncio
import logging
from unittest.mock import MagicMock

import discord
import pytest

from similubot.core.owner_notifier import OwnerNotifier, normalize_owner_id


OWNER_ID = 123456789012345678
COOLDOWN = 6 * 3600


class FakeClock:
    """可手动推进的单调时钟"""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeUser:
    """记录私信的伪用户；errors 中的异常按顺序在 send 时抛出（None 表示成功）"""

    def __init__(self, errors=None, gate: asyncio.Event = None):
        self.sent = []
        self.attempts = 0
        self.errors = list(errors or [])
        self.gate = gate

    async def send(self, *, embed):
        self.attempts += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        self.sent.append(embed)


class FakeBot:
    """伪机器人：cached=False 时 get_user 返回 None，需要 fetch_user"""

    def __init__(self, user: FakeUser, cached: bool = True, fetch_error: BaseException = None):
        self.user = user
        self.cached = cached
        self.fetch_error = fetch_error
        self.ready_calls = 0
        self.get_calls = []
        self.fetch_calls = []

    async def wait_until_ready(self):
        self.ready_calls += 1

    def get_user(self, user_id):
        self.get_calls.append(user_id)
        return self.user if self.cached else None

    async def fetch_user(self, user_id):
        self.fetch_calls.append(user_id)
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.user


def make_notifier(user=None, **bot_kwargs):
    user = user or FakeUser()
    bot = FakeBot(user, **bot_kwargs)
    clock = FakeClock()
    notifier = OwnerNotifier(bot, OWNER_ID, cooldown_seconds=COOLDOWN, clock=clock)
    return notifier, bot, user, clock


def http_error(status: int = 500) -> discord.HTTPException:
    return discord.HTTPException(MagicMock(status=status, reason="x"), "server error")


# ----------------------------------------------------------------------
# 所有者 ID 规范化
# ----------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, expected",
    [
        (OWNER_ID, OWNER_ID),
        (str(OWNER_ID), OWNER_ID),
        (f"  {OWNER_ID} ", OWNER_ID),
        (None, None),
        (0, None),
        ("0", None),
        (-5, None),
        (True, None),
        ("", None),
        ("abc", None),
        ("12a", None),
        (1.5, None),
        (MagicMock(), None),
    ],
)
def test_normalize_owner_id(raw, expected):
    assert normalize_owner_id(raw) == expected
    notifier = OwnerNotifier(MagicMock(), raw)
    assert notifier.owner_id == expected
    assert notifier.enabled is (expected is not None)


# ----------------------------------------------------------------------
# 发送内容
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_notify_sends_embed_to_owner():
    notifier, bot, user, _ = make_notifier()

    long_value = "x" * 2000
    sent = await notifier.notify(
        "netease.cookie_invalid",
        "网易云会员 Cookie 已失效",
        "请更新 MUSIC_U",
        level="error",
        fields=[("检查结果", "code 301"), ("长字段", long_value)],
    )

    assert sent is True
    assert bot.ready_calls == 1
    assert bot.get_calls == [OWNER_ID]
    assert len(user.sent) == 1
    embed = user.sent[0]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "网易云会员 Cookie 已失效"
    assert embed.description == "请更新 MUSIC_U"
    assert embed.colour == discord.Colour.red()
    assert embed.footer.text == "Odysseia-Similu 运维提醒"
    assert embed.timestamp is not None
    assert [f.name for f in embed.fields] == ["检查结果", "长字段"]
    assert all(f.inline is False for f in embed.fields)
    assert embed.fields[0].value == "code 301"
    assert len(embed.fields[1].value) == 1024


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "level, colour",
    [
        ("info", discord.Colour.green()),
        ("warning", discord.Colour.orange()),
        ("error", discord.Colour.red()),
        ("bogus", discord.Colour.orange()),
    ],
)
async def test_notify_colour_by_level(level, colour):
    notifier, _, user, _ = make_notifier()
    assert await notifier.notify("k", "t", "d", level=level) is True
    assert user.sent[0].colour == colour


@pytest.mark.asyncio
async def test_notify_fetches_user_when_not_cached():
    notifier, bot, user, _ = make_notifier(cached=False)
    assert await notifier.notify("k", "t", "d") is True
    assert bot.fetch_calls == [OWNER_ID]
    assert len(user.sent) == 1


@pytest.mark.asyncio
async def test_notify_always_logs(caplog):
    notifier, _, _, _ = make_notifier()
    caplog.set_level(logging.DEBUG, logger="similubot.alerts")

    await notifier.notify("disk.low", "磁盘空间不足", "剩余 1 GB", fields=[("剩余空间", "1.0 GB")])
    await notifier.notify("disk.low", "磁盘空间不足", "剩余 1 GB")  # 冷却期内也写日志
    await notifier.notify("netease.recovered", "已恢复", "ok", level="info")

    alerts = [r for r in caplog.records if r.name == "similubot.alerts"]
    assert [r.levelno for r in alerts] == [logging.WARNING, logging.WARNING, logging.INFO]
    assert "disk.low" in alerts[0].getMessage()
    assert "剩余空间: 1.0 GB" in alerts[0].getMessage()


# ----------------------------------------------------------------------
# 冷却与去重
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cooldown_per_key():
    notifier, _, user, clock = make_notifier()

    assert await notifier.notify("a", "t", "d") is True
    clock.advance(COOLDOWN - 1)
    assert await notifier.notify("a", "t", "d") is False
    assert await notifier.notify("b", "t", "d") is True  # 不同键互不影响
    assert len(user.sent) == 2

    clock.advance(1)
    assert await notifier.notify("a", "t", "d") is True
    assert len(user.sent) == 3


@pytest.mark.asyncio
async def test_concurrent_same_key_sends_once():
    gate = asyncio.Event()
    notifier, _, user, _ = make_notifier(FakeUser(gate=gate))

    first = asyncio.create_task(notifier.notify("a", "t", "d"))
    second = asyncio.create_task(notifier.notify("a", "t", "d"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    gate.set()
    results = await asyncio.gather(first, second)

    assert sorted(results) == [False, True]
    assert user.attempts == 1
    assert len(user.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [http_error(500), asyncio.TimeoutError(), OSError("connection reset")],
    ids=["http", "timeout", "oserror"],
)
async def test_transient_failure_releases_reservation(error):
    notifier, _, user, _ = make_notifier(FakeUser(errors=[error]))

    assert await notifier.notify("a", "t", "d") is False
    assert user.sent == []
    # 没有推进时钟，下一次调用仍可立即重试
    assert await notifier.notify("a", "t", "d") is True
    assert len(user.sent) == 1


@pytest.mark.asyncio
async def test_forbidden_suppresses_all_dms_for_cooldown_period(caplog):
    forbidden = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Cannot send messages to this user")
    notifier, _, user, clock = make_notifier(FakeUser(errors=[forbidden]))
    caplog.set_level(logging.WARNING)

    assert await notifier.notify("a", "t", "d") is False
    assert any("无法私信机器人所有者" in r.getMessage() for r in caplog.records)

    clock.advance(60)
    assert await notifier.notify("b", "t", "d") is False  # 其他键同样暂停
    assert await notifier.notify("a", "t", "d") is False  # 原键槽位保留
    assert user.attempts == 1

    clock.advance(COOLDOWN)
    assert await notifier.notify("b", "t", "d") is True
    assert await notifier.notify("a", "t", "d") is True
    assert len(user.sent) == 2


@pytest.mark.asyncio
async def test_not_found_suppresses_all_dms():
    not_found = discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown User")
    notifier, bot, user, clock = make_notifier(cached=False, fetch_error=not_found)

    assert await notifier.notify("a", "t", "d") is False
    assert await notifier.notify("b", "t", "d") is False
    assert bot.fetch_calls == [OWNER_ID]
    assert user.attempts == 0


@pytest.mark.asyncio
async def test_unexpected_error_never_raises():
    notifier, _, user, _ = make_notifier(FakeUser(errors=[ValueError("bug")]))
    assert await notifier.notify("a", "t", "d") is False
    assert user.sent == []


@pytest.mark.asyncio
async def test_no_owner_logs_only(caplog):
    bot = FakeBot(FakeUser())
    notifier = OwnerNotifier(bot, None, clock=FakeClock())
    caplog.set_level(logging.INFO, logger="similubot.alerts")

    assert notifier.enabled is False
    assert await notifier.notify("a", "标题", "正文") is False
    assert await notifier.notify("a", "标题", "正文") is False

    assert bot.ready_calls == 0
    assert bot.user.attempts == 0
    alerts = [r for r in caplog.records if r.name == "similubot.alerts"]
    assert len(alerts) == 2
    assert "标题" in alerts[0].getMessage()
