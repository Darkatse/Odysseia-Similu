"""
播放引擎 M2 测试：预取下一首、网络重试与熔断、播放线程安全、缓存挂接

覆盖：
- after 回调在播放线程中触发时能及时唤醒事件循环（过去直接 Event.set() 会拖到下一次 IO）
- 预取：复用结果、同 URL 幂等、点歌人缺席不预取、失败回退、内容错误不重下、队列变化、全局并发 1
- 网络错误重试；连续网络失败熔断暂停且不清空队列；成功/非网络错误清零
- 跳过/停止不再删除文件；工厂文件观察者驱动 LRU 记账与超限淘汰；队列文件前缀收集
"""

import asyncio
import os
import tempfile
import threading
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from similubot.core.interfaces import AudioInfo, SongInfo
from similubot.playback.playback_engine import PlaybackEngine
from similubot.provider.errors import ErrorKind, ProviderMessage

GUILD_ID = 1134557553011998840
OTHER_GUILD_ID = 1490980963679735812
TEXT_CHANNEL_ID = 42


def _make_song(title="晴天", url="https://www.youtube.com/watch?v=D_IsZ3-BUNY", in_voice=True):
    requester = MagicMock()
    requester.name = "listener"
    requester.display_name = "listener"
    requester.guild.id = GUILD_ID
    requester.voice = MagicMock() if in_voice else None
    if in_voice:
        requester.voice.channel = MagicMock()
    return SongInfo(
        audio_info=AudioInfo(title=title, duration=200, url=url, uploader="u"),
        requester=requester,
        added_at=datetime.now(),
    )


# 一个真实存在的文件：播放引擎会确认下载结果的本地文件仍然存在
_EXISTING_FILE = tempfile.NamedTemporaryFile(prefix="youtube_test_", suffix=".m4a", delete=False).name


def _ok(path=_EXISTING_FILE, title="t"):
    return True, AudioInfo(title=title, duration=1, url="u", uploader="u", file_path=path), None


def _fail(kind, message="失败"):
    return False, None, ProviderMessage(message, kind)


@pytest.fixture
def engine(tmp_path):
    with patch("similubot.playback.playback_engine.AudioProviderFactory") as factory_cls, \
         patch("similubot.playback.playback_engine.VoiceManager"):
        factory_cls.return_value = MagicMock()
        instance = PlaybackEngine(MagicMock(), str(tmp_path), None)
        instance.NETWORK_RETRY_DELAYS = (0, 0)
        yield instance


def _queue_with_next(engine, next_song, guild_id=GUILD_ID):
    queue_manager = MagicMock()
    queue_manager.peek_next_song.side_effect = lambda index=0: next_song if index == 0 else None
    engine._queue_managers[guild_id] = queue_manager
    return queue_manager


# ----------------------------------------------------------------------
# 播放线程安全
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_after_callback_from_voice_thread_wakes_loop_promptly(engine):
    song = _make_song()
    queue_manager = MagicMock()
    engine._queue_managers[GUILD_ID] = queue_manager
    finished = asyncio.Event()
    after = engine._make_after_callback(GUILD_ID, song, finished, cache_key=(GUILD_ID, "/x"))

    # 模拟 discord 播放线程在稍后调用 after；事件循环此时没有任何其他 IO
    threading.Timer(0.05, after, args=(None,)).start()
    started = time.monotonic()
    await asyncio.wait_for(finished.wait(), timeout=2.0)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, f"事件循环被唤醒过慢: {elapsed:.2f}s"
    queue_manager.notify_song_finished.assert_called_once_with(song)


# ----------------------------------------------------------------------
# 预取
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_prefetch_result_is_reused(engine):
    song = _make_song()
    _queue_with_next(engine, song)
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=_ok())

    engine._schedule_prefetch(GUILD_ID)
    engine._schedule_prefetch(GUILD_ID)  # 同 URL 幂等
    await engine._prefetches[GUILD_ID].task

    success, info, error = await engine._obtain_audio(GUILD_ID, song)
    assert success and info.file_path == _EXISTING_FILE
    engine.audio_provider_factory.download_audio.assert_awaited_once_with(song.url)
    assert GUILD_ID not in engine._prefetches


@pytest.mark.asyncio
async def test_no_prefetch_when_requester_absent_or_disabled(engine):
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=_ok())
    _queue_with_next(engine, _make_song(in_voice=False))
    engine._schedule_prefetch(GUILD_ID)
    assert GUILD_ID not in engine._prefetches

    _queue_with_next(engine, _make_song())
    engine.config = MagicMock()
    engine.config.get.side_effect = lambda key, default=None: False if key == "playback.prefetch_next" else default
    engine._schedule_prefetch(GUILD_ID)
    assert GUILD_ID not in engine._prefetches


@pytest.mark.asyncio
async def test_prefetch_network_failure_falls_back_to_download(engine):
    song = _make_song()
    _queue_with_next(engine, song)
    engine.audio_provider_factory.download_audio = AsyncMock(side_effect=[_fail(ErrorKind.NETWORK), _ok()])

    engine._schedule_prefetch(GUILD_ID)
    await engine._prefetches[GUILD_ID].task
    success, _, _ = await engine._obtain_audio(GUILD_ID, song)

    assert success
    assert engine.audio_provider_factory.download_audio.await_count == 2


@pytest.mark.asyncio
async def test_prefetch_content_failure_is_final(engine):
    song = _make_song()
    _queue_with_next(engine, song)
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=_fail(ErrorKind.CONTENT, "视频已删除"))

    engine._schedule_prefetch(GUILD_ID)
    await engine._prefetches[GUILD_ID].task
    success, _, error = await engine._obtain_audio(GUILD_ID, song)

    assert not success and error == "视频已删除"
    engine.audio_provider_factory.download_audio.assert_awaited_once()


@pytest.mark.asyncio
async def test_prefetch_for_other_song_is_ignored(engine):
    prefetched = _make_song(url="https://www.youtube.com/watch?v=aaaaaaaaaaa")
    actual = _make_song(url="https://www.youtube.com/watch?v=bbbbbbbbbbb")
    _queue_with_next(engine, prefetched)
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=_ok())

    engine._schedule_prefetch(GUILD_ID)
    await engine._prefetches[GUILD_ID].task
    await engine._obtain_audio(GUILD_ID, actual)

    urls = [call.args[0] for call in engine.audio_provider_factory.download_audio.await_args_list]
    assert urls == [prefetched.url, actual.url]


@pytest.mark.asyncio
async def test_prefetch_is_globally_serialized_and_unstarted_one_is_bypassed(engine):
    first = _make_song(url="https://www.youtube.com/watch?v=aaaaaaaaaaa")
    second = _make_song(url="https://www.youtube.com/watch?v=bbbbbbbbbbb")
    _queue_with_next(engine, first, GUILD_ID)
    _queue_with_next(engine, second, OTHER_GUILD_ID)

    release = asyncio.Event()
    calls = []

    async def download(url, progress_callback=None):
        calls.append(url)
        if url == first.url:
            await release.wait()
        return _ok(title=url)

    engine.audio_provider_factory.download_audio = download
    engine._schedule_prefetch(GUILD_ID)
    engine._schedule_prefetch(OTHER_GUILD_ID)
    await asyncio.sleep(0.01)

    assert calls == [first.url]  # 第二个预取在排队，没有并发下载
    second_entry = engine._prefetches[OTHER_GUILD_ID]
    assert not second_entry.started

    # 轮到第二个服务器播放时，不等待排队中的预取，直接下载
    success, info, _ = await engine._obtain_audio(OTHER_GUILD_ID, second)
    assert success and info.title == second.url
    await asyncio.sleep(0)
    assert second_entry.task.cancelled()

    release.set()
    await engine._prefetches[GUILD_ID].task


@pytest.mark.asyncio
async def test_add_song_while_playing_triggers_prefetch(engine):
    engine.audio_provider_factory.is_supported_url.return_value = True
    engine.audio_provider_factory.extract_audio_info_detailed = AsyncMock(
        return_value=(AudioInfo(title="t", duration=1, url="u", uploader="u"), None)
    )
    queue_manager = MagicMock()
    queue_manager.add_song = AsyncMock(return_value=1)
    engine._queue_managers[GUILD_ID] = queue_manager
    engine.is_playing = MagicMock(return_value=True)
    engine._trigger_song_added_notification = AsyncMock()
    engine._schedule_prefetch = MagicMock()

    requester = MagicMock()
    requester.guild.id = GUILD_ID
    assert (await engine.add_song_to_queue("https://youtu.be/D_IsZ3-BUNY", requester))[0]
    engine._schedule_prefetch.assert_called_once_with(GUILD_ID)


# ----------------------------------------------------------------------
# 网络重试与熔断
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_network_errors_are_retried(engine):
    engine.audio_provider_factory.download_audio = AsyncMock(
        side_effect=[_fail(ErrorKind.NETWORK), _fail(ErrorKind.NETWORK), _ok()]
    )
    success, _, _ = await engine._download_with_retry("u")
    assert success and engine.audio_provider_factory.download_audio.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ProviderMessage("已删除", ErrorKind.CONTENT), ProviderMessage("风控", ErrorKind.ENVIRONMENT), "普通字符串"])
async def test_non_network_errors_are_not_retried(engine, error):
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=(False, None, error))
    await engine._download_with_retry("u")
    engine.audio_provider_factory.download_audio.assert_awaited_once()


@pytest.mark.asyncio
async def test_consecutive_network_failures_pause_instead_of_draining_queue(engine, monkeypatch):
    engine.NETWORK_RETRY_DELAYS = ()
    songs = [_make_song(title=f"s{i}", url=f"https://www.youtube.com/watch?v={i:011d}") for i in range(5)]
    queue_manager = MagicMock()
    queue_manager.get_next_song = AsyncMock(side_effect=songs + [None])
    remaining = iter([2, 1, 0])  # 第 3、4、5 首失败时队列剩余数量
    queue_manager.get_queue_length.side_effect = lambda: next(remaining)
    queue_manager.peek_next_song.return_value = None
    engine._queue_managers[GUILD_ID] = queue_manager
    engine.set_text_channel(GUILD_ID, TEXT_CHANNEL_ID)
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=_fail(ErrorKind.NETWORK, "网络连接失败"))

    events = []

    async def fake_trigger(event_type, **kwargs):
        events.append((event_type, kwargs))

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    engine._trigger_event = fake_trigger
    monkeypatch.setattr("similubot.playback.playback_engine.asyncio.sleep", fake_sleep)

    await engine._playback_loop(GUILD_ID)
    for _ in range(3):
        await asyncio.get_running_loop().run_in_executor(None, lambda: None)

    # 第 3、4 首失败后暂停 60s、120s；第 5 首失败时队列已空，不再暂停
    assert sleeps == [60, 120]
    paused = [kw for name, kw in events if name == "playback_paused_network"]
    assert [(p["failures"], p["pause_seconds"]) for p in paused] == [(3, 60), (4, 120)]
    assert len([1 for name, _ in events if name == "song_playback_failed"]) == 5


@pytest.mark.asyncio
async def test_non_network_failure_resets_streak(engine):
    queue_manager = MagicMock()
    queue_manager.get_queue_length.return_value = 5
    engine._network_failure_streak[GUILD_ID] = 2
    await engine._handle_download_failure(GUILD_ID, queue_manager, ProviderMessage("已删除", ErrorKind.CONTENT))
    assert GUILD_ID not in engine._network_failure_streak


# ----------------------------------------------------------------------
# 缓存挂接
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_skip_no_longer_deletes_current_file(engine, tmp_path):
    path = tmp_path / "youtube_D_IsZ3-BUNY.m4a"
    path.write_bytes(b"x" * 10)
    engine._current_audio_files[GUILD_ID] = str(path)
    engine.cache_manager.protect((GUILD_ID, str(path)), str(path))

    await engine._cleanup_current_audio(GUILD_ID)

    assert path.exists()
    assert GUILD_ID not in engine._current_audio_files


@pytest.mark.asyncio
async def test_file_observer_records_use_and_enforces_when_over_limit(engine, tmp_path):
    engine.cache_manager = MagicMock()
    engine.cache_manager.over_limit = True
    engine.cache_manager.enforce_async = AsyncMock(return_value=MagicMock(over_limit=False))
    engine.audio_provider_factory.cache_file_prefixes.return_value = []

    engine._on_cache_file_used("/tmp/a.m4a")
    engine._on_cache_file_used("/tmp/b.m4a")  # 已有淘汰任务在跑，不重复调度
    await engine._cache_enforce_task

    assert engine.cache_manager.record_use.call_count == 2
    engine.cache_manager.enforce_async.assert_awaited_once()


def test_collect_protected_prefixes_covers_current_queue_and_prefetch(engine):
    current = _make_song(url="https://www.youtube.com/watch?v=ccccccccccc")
    queued = _make_song(url="https://files.catbox.moe/abc123.mp3")
    queue_manager = MagicMock()
    queue_manager.get_current_song.return_value = current
    queue_manager.get_queue_length.return_value = 1
    queue_manager.get_queue_songs.return_value = [queued]
    engine._queue_managers[GUILD_ID] = queue_manager
    from similubot.playback.playback_engine import _PrefetchEntry
    engine._prefetches[GUILD_ID] = _PrefetchEntry(url="https://music.163.com/song?id=86365")
    engine.audio_provider_factory.cache_file_prefixes.side_effect = lambda url: [f"p:{url}"]

    prefixes = engine.collect_protected_cache_prefixes()

    assert set(prefixes) == {
        "p:https://www.youtube.com/watch?v=ccccccccccc",
        "p:https://files.catbox.moe/abc123.mp3",
        "p:https://music.163.com/song?id=86365",
    }
    queue_manager.get_queue_songs.assert_called_once_with(0, 1)


@pytest.mark.asyncio
async def test_next_two_notification_uses_second_upcoming_song(engine):
    first = _make_song(title="下一首")
    second = _make_song(title="下下首", in_voice=False)
    queue_manager = MagicMock()
    queue_manager.peek_next_song.side_effect = lambda index=0: {0: first, 1: second}.get(index)
    engine._queue_managers[GUILD_ID] = queue_manager
    engine.set_text_channel(GUILD_ID, TEXT_CHANNEL_ID)
    events = []

    async def fake_trigger(event_type, **kwargs):
        events.append((event_type, kwargs))

    engine._trigger_event = fake_trigger
    await engine._check_and_notify_next_song(GUILD_ID)
    await asyncio.sleep(0)

    notified = [(kw["song"].title, kw["interval"]) for name, kw in events if name == "your_song_notification"]
    assert notified == [("下下首", 2)]


# ----------------------------------------------------------------------
# 审查后补充
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_prefetch_environment_failure_is_final(engine):
    song = _make_song()
    _queue_with_next(engine, song)
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=_fail(ErrorKind.ENVIRONMENT, "风控"))

    engine._schedule_prefetch(GUILD_ID)
    await engine._prefetches[GUILD_ID].task
    success, _, error = await engine._obtain_audio(GUILD_ID, song)

    assert not success and error == "风控"
    engine.audio_provider_factory.download_audio.assert_awaited_once()  # 不重复请求，不让告警计数翻倍


@pytest.mark.asyncio
async def test_prefetched_file_evicted_before_playback_is_redownloaded(engine):
    song = _make_song()
    _queue_with_next(engine, song)
    engine.audio_provider_factory.download_audio = AsyncMock(side_effect=[_ok(path="/nonexistent/gone.m4a"), _ok()])

    engine._schedule_prefetch(GUILD_ID)
    await engine._prefetches[GUILD_ID].task
    success, info, _ = await engine._obtain_audio(GUILD_ID, song)

    assert success and info.file_path == _EXISTING_FILE
    assert engine.audio_provider_factory.download_audio.await_count == 2


@pytest.mark.asyncio
async def test_download_result_with_missing_file_is_retried_once(engine):
    engine.audio_provider_factory.download_audio = AsyncMock(side_effect=[_ok(path="/nonexistent/gone.m4a"), _ok()])
    success, info, _ = await engine._obtain_audio(GUILD_ID, _make_song())
    assert success and info.file_path == _EXISTING_FILE


@pytest.mark.asyncio
async def test_streak_resets_when_playback_loop_ends(engine):
    engine.NETWORK_RETRY_DELAYS = ()
    songs = [_make_song(title=f"s{i}", url=f"https://www.youtube.com/watch?v={i:011d}") for i in range(3)]
    queue_manager = MagicMock()
    queue_manager.get_next_song = AsyncMock(side_effect=songs + [None])
    queue_manager.get_queue_length.return_value = 0
    queue_manager.peek_next_song.return_value = None
    engine._queue_managers[GUILD_ID] = queue_manager
    engine.audio_provider_factory.download_audio = AsyncMock(return_value=_fail(ErrorKind.NETWORK))
    engine._trigger_event = AsyncMock()

    await engine._playback_loop(GUILD_ID)

    assert GUILD_ID not in engine._network_failure_streak  # 下次点歌不会因旧计数立即长时间暂停


@pytest.mark.asyncio
async def test_stop_while_waiting_for_prefetch_is_not_swallowed(engine):
    song = _make_song()
    _queue_with_next(engine, song)
    gate = asyncio.Event()

    async def slow_download(url, progress_callback=None):
        await gate.wait()
        return _ok()

    engine.audio_provider_factory.download_audio = slow_download
    engine._schedule_prefetch(GUILD_ID)
    prefetch_task = engine._prefetches[GUILD_ID].task
    await asyncio.sleep(0)

    waiter = asyncio.create_task(engine._obtain_audio(GUILD_ID, song))
    await asyncio.sleep(0)
    # 退出时 asyncio 会同时取消所有任务
    prefetch_task.cancel()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter


@pytest.mark.asyncio
async def test_cancelled_prefetch_alone_falls_back_to_download(engine):
    song = _make_song()
    _queue_with_next(engine, song)
    gate = asyncio.Event()
    calls = []

    async def download(url, progress_callback=None):
        calls.append(url)
        if len(calls) == 1:
            await gate.wait()
        return _ok()

    engine.audio_provider_factory.download_audio = download
    engine._schedule_prefetch(GUILD_ID)
    prefetch_task = engine._prefetches[GUILD_ID].task
    await asyncio.sleep(0)

    waiter = asyncio.create_task(engine._obtain_audio(GUILD_ID, song))
    await asyncio.sleep(0)
    prefetch_task.cancel()
    success, _, _ = await waiter
    assert success and len(calls) == 2


@pytest.mark.asyncio
async def test_play_start_refreshes_lru_and_protects_file(engine):
    engine.cache_manager = MagicMock()
    engine.voice_manager.play_audio = AsyncMock(return_value=False)
    with patch("similubot.playback.playback_engine.discord.FFmpegPCMAudio"):
        await engine._play_audio_file(GUILD_ID, _EXISTING_FILE, _make_song())

    engine.cache_manager.record_use.assert_called_once_with(_EXISTING_FILE)
    engine.cache_manager.protect.assert_called_once_with((GUILD_ID, _EXISTING_FILE), _EXISTING_FILE)
    engine.cache_manager.release.assert_called_once_with((GUILD_ID, _EXISTING_FILE))  # 播放未能开始时立即释放
