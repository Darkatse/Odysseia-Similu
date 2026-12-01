"""
播放引擎失败处理测试

覆盖：
- 入队失败时把提供者给出的原因带回给用户
- 播放时下载失败：通知频道并释放点歌人的队列占用，而不是静默跳过
- 只有一首待播歌曲时“下下首”检查不再崩溃
- 流式播放使用配置中的 FFmpeg 断线重连参数
"""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from similubot.core.interfaces import AudioInfo, SongInfo
from similubot.playback.playback_engine import PlaybackEngine

GUILD_ID = 1134557553011998840
TEXT_CHANNEL_ID = 42


def _make_song(title="背对背", url="https://music.163.com/song?id=3339257959", in_voice=True):
    requester = MagicMock()
    requester.name = "shiekl"
    requester.display_name = "shiekl"
    requester.guild.id = GUILD_ID
    requester.voice = MagicMock() if in_voice else None
    if in_voice:
        requester.voice.channel = MagicMock()
    return SongInfo(
        audio_info=AudioInfo(title=title, duration=132, url=url, uploader="User116"),
        requester=requester,
        added_at=datetime.now(),
    )


@pytest.fixture
def engine():
    with patch("similubot.playback.playback_engine.AudioProviderFactory") as factory_cls, \
         patch("similubot.playback.playback_engine.VoiceManager"):
        factory_cls.return_value = MagicMock()
        instance = PlaybackEngine(MagicMock(), "./temp", None)
        yield instance


@pytest.mark.asyncio
async def test_add_song_returns_provider_reason(engine):
    factory = engine.audio_provider_factory
    factory.is_supported_url.return_value = True
    factory.extract_audio_info_detailed = AsyncMock(return_value=(None, "该歌曲需要网易云会员或暂无版权"))

    requester = MagicMock()
    requester.guild.id = GUILD_ID
    success, position, error = await engine.add_song_to_queue("https://music.163.com/song?id=1", requester)

    assert success is False and position is None
    assert error == "无法获取音频信息：该歌曲需要网易云会员或暂无版权"


@pytest.mark.asyncio
async def test_add_song_unsupported_url(engine):
    engine.audio_provider_factory.is_supported_url.return_value = False
    requester = MagicMock()
    requester.guild.id = GUILD_ID
    assert await engine.add_song_to_queue("https://t1.kugou.com/x", requester) == (False, None, "不支持的URL格式")


@pytest.mark.asyncio
async def test_download_failure_notifies_channel_and_releases_slot(engine):
    song = _make_song()
    queue_manager = MagicMock()
    queue_manager.get_next_song = AsyncMock(side_effect=[song, None])
    engine._queue_managers[GUILD_ID] = queue_manager
    engine.set_text_channel(GUILD_ID, TEXT_CHANNEL_ID)
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=(False, None, "平台拒绝了下载请求，请稍后再试"))

    triggered = []

    async def fake_trigger(event_type, **kwargs):
        triggered.append((event_type, kwargs))

    engine._trigger_event = fake_trigger

    await engine._playback_loop(GUILD_ID)
    await asyncio.sleep(0)  # 让通知任务执行

    assert ("song_playback_failed", {
        "guild_id": GUILD_ID,
        "channel_id": TEXT_CHANNEL_ID,
        "song": song,
        "reason": "平台拒绝了下载请求，请稍后再试",
    }) in triggered
    queue_manager.notify_song_finished.assert_called_once_with(song)


@pytest.mark.asyncio
async def test_download_failure_without_text_channel_does_not_crash(engine):
    song = _make_song()
    queue_manager = MagicMock()
    queue_manager.get_next_song = AsyncMock(side_effect=[song, None])
    engine._queue_managers[GUILD_ID] = queue_manager
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=(False, None, None))

    await engine._playback_loop(GUILD_ID)
    queue_manager.notify_song_finished.assert_called_once_with(song)


@pytest.mark.asyncio
async def test_next_song_check_handles_single_pending_song(engine):
    queue_manager = MagicMock()
    absent_song = _make_song(in_voice=False)
    queue_manager.peek_next_song.side_effect = lambda index=0: absent_song if index == 0 else None
    engine._queue_managers[GUILD_ID] = queue_manager
    engine.set_text_channel(GUILD_ID, TEXT_CHANNEL_ID)

    triggered = []

    async def fake_trigger(event_type, **kwargs):
        triggered.append(event_type)

    engine._trigger_event = fake_trigger
    engine.logger = MagicMock()

    await engine._check_and_notify_next_song(GUILD_ID)
    await asyncio.sleep(0)

    engine.logger.error.assert_not_called()
    assert triggered == ["your_song_notification"]


def test_ffmpeg_stream_options_from_config():
    config = MagicMock()
    values = {
        "music.ffmpeg_options.before": "-reconnect 1 -reconnect_streamed 1",
        "music.ffmpeg_options.options": "-vn -af loudnorm",
    }
    config.get.side_effect = lambda key, default=None: values.get(key, default)
    with patch("similubot.playback.playback_engine.AudioProviderFactory"), \
         patch("similubot.playback.playback_engine.VoiceManager"), \
         patch("similubot.playback.playback_engine.PersistenceManager"):
        engine = PlaybackEngine(MagicMock(), "./temp", config)

    assert engine._get_ffmpeg_stream_options() == {
        "before_options": "-reconnect 1 -reconnect_streamed 1",
        "options": "-vn -af loudnorm",
    }


def test_ffmpeg_stream_options_defaults(engine):
    options = engine._get_ffmpeg_stream_options()
    assert "-reconnect 1" in options["before_options"]
    assert options["options"] == "-vn"
