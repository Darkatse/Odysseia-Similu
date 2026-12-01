"""
机器人生命周期中运维监控的接线测试

- on_ready 可能因断线重连多次触发：监控只启动一次
- 监听器挂到工厂、缓存维护回调指向播放引擎
- 关闭时停止监控
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from similubot.bot import SimiluBot


def _fake_bot_self():
    engine = MagicMock()
    engine.temp_dir = "./temp"
    config = MagicMock()
    config.get.side_effect = lambda key, default=None: 123456789012345678 if key == "bot.owner_id" else default
    return SimpleNamespace(
        config=config,
        bot=MagicMock(),
        playback_engine=engine,
        logger=logging.getLogger("test.bot"),
        _health_monitor=None,
    )


def test_health_monitor_starts_once_and_is_wired():
    fake = _fake_bot_self()
    with patch("similubot.core.health_monitor.HealthMonitor") as monitor_cls, \
         patch("similubot.core.owner_notifier.OwnerNotifier") as notifier_cls, \
         patch("similubot.utils.netease_member.get_member_auth") as get_member_auth:
        SimiluBot._start_health_monitor(fake)
        SimiluBot._start_health_monitor(fake)  # 重连后再次 on_ready

    notifier_cls.assert_called_once_with(fake.bot, 123456789012345678)
    monitor_cls.assert_called_once()
    _, kwargs = monitor_cls.call_args
    assert kwargs["cache_maintenance"] is fake.playback_engine.run_cache_maintenance
    assert kwargs["disk_path"] == "./temp"
    assert kwargs["member_auth"] is get_member_auth.return_value
    monitor = monitor_cls.return_value
    monitor.start.assert_called_once()
    fake.playback_engine.audio_provider_factory.set_operation_listener.assert_called_once_with(
        monitor.on_provider_result
    )
    assert fake._health_monitor is monitor


@pytest.mark.asyncio
async def test_health_monitor_start_failure_falls_back_to_cache_maintenance():
    fake = _fake_bot_self()
    fake.playback_engine.run_cache_maintenance = AsyncMock()
    fake._run_cache_maintenance_fallback = lambda: SimiluBot._run_cache_maintenance_fallback(fake)
    with patch("similubot.core.health_monitor.HealthMonitor", side_effect=RuntimeError("boom")), \
         patch("similubot.core.owner_notifier.OwnerNotifier"), \
         patch("similubot.utils.netease_member.get_member_auth"):
        SimiluBot._start_health_monitor(fake)
    assert fake._health_monitor is None
    await fake._cache_fallback_task
    fake.playback_engine.run_cache_maintenance.assert_awaited_once()


def test_member_auth_failure_does_not_disable_monitor():
    fake = _fake_bot_self()
    with patch("similubot.core.health_monitor.HealthMonitor") as monitor_cls, \
         patch("similubot.core.owner_notifier.OwnerNotifier"), \
         patch("similubot.utils.netease_member.get_member_auth", side_effect=ImportError("x")):
        SimiluBot._start_health_monitor(fake)
    assert monitor_cls.call_args.kwargs["member_auth"] is None
    monitor_cls.return_value.start.assert_called_once()


@pytest.mark.asyncio
async def test_on_ready_starts_monitor_even_if_slash_sync_fails():
    fake = _fake_bot_self()
    fake._init_slash_commands = AsyncMock(side_effect=RuntimeError("429"))
    fake._start_health_monitor = MagicMock()
    await SimiluBot._on_ready(fake)
    fake._start_health_monitor.assert_called_once()


@pytest.mark.asyncio
async def test_close_stops_monitor():
    fake = _fake_bot_self()
    fake._health_monitor = MagicMock(stop=AsyncMock())
    fake.music_player = MagicMock(cleanup_all=AsyncMock())
    fake.bot.close = AsyncMock()
    await SimiluBot.close(fake)
    fake._health_monitor.stop.assert_awaited_once()
    fake.bot.close.assert_awaited_once()
