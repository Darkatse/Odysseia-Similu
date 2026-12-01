"""
播放引擎 - 音乐播放的核心控制器

协调音频提供者、队列管理器和语音管理器，提供统一的播放控制接口。
负责播放流程的编排和状态管理。
"""

import logging
import asyncio
import os
import time
from dataclasses import dataclass
from typing import Optional, Dict, Any, List, Tuple
import discord
from discord.ext import commands

from similubot.core.interfaces import IPlaybackEngine, IQueueManager, IVoiceManager, IAudioProvider, SongInfo
from similubot.progress.base import ProgressCallback
from similubot.provider import AudioProviderFactory
from similubot.provider.errors import ErrorKind, ProviderMessage, error_kind_of
from similubot.utils.temp_cache import CacheReport, TempCacheManager
from similubot.queue import QueueManager, PersistenceManager
from .voice_manager import VoiceManager
from .seek_manager import SeekManager


@dataclass
class _PrefetchEntry:
    """一次“预取下一首”的后台下载"""
    url: str
    task: Optional[asyncio.Task] = None
    started: bool = False  # 已拿到预取信号量、真正开始下载


class PlaybackEngine(IPlaybackEngine):
    """
    播放引擎实现
    
    协调各个模块，提供完整的音乐播放功能。
    管理播放状态、队列操作和用户交互。
    """
    
    def __init__(
        self, 
        bot: commands.Bot, 
        temp_dir: str = "./temp", 
        config=None
    ):
        """
        初始化播放引擎
        
        Args:
            bot: Discord机器人实例
            temp_dir: 临时文件目录
            config: 配置管理器
        """
        self.bot = bot
        self.temp_dir = temp_dir
        self.config = config
        self.logger = logging.getLogger("similubot.playback.engine")
        
        # 初始化组件
        self.audio_provider_factory = AudioProviderFactory(temp_dir, config)
        self.voice_manager = VoiceManager(bot)
        self.seek_manager = SeekManager()
        
        # 初始化持久化管理器
        self.persistence_manager = PersistenceManager() if config else None
        
        # 服务器特定的队列管理器
        self._queue_managers: Dict[int, IQueueManager] = {}
        
        # 播放状态跟踪
        self._playback_tasks: Dict[int, asyncio.Task] = {}
        self._current_audio_files: Dict[int, str] = {}

        # 临时目录缓存（容量上限 + LRU）；首次完整扫描由运维维护循环在就绪后执行
        self.cache_manager = TempCacheManager.from_config(temp_dir, config)
        self.audio_provider_factory.set_file_observer(self._on_cache_file_used)
        self._cache_enforce_task: Optional[asyncio.Task] = None

        # 预取下一首：每个服务器至多一个，全局同时只下载一个，避免占满 yt-dlp 并发槽
        self._prefetches: Dict[int, _PrefetchEntry] = {}
        self._prefetch_semaphore = asyncio.Semaphore(1)

        # 连续网络失败计数（熔断用）
        self._network_failure_streak: Dict[int, int] = {}
        
        # 播放时间跟踪
        self._playback_start_times: Dict[int, float] = {}
        self._playback_paused_times: Dict[int, float] = {}
        self._total_paused_duration: Dict[int, float] = {}

        # 文本频道跟踪（用于发送通知消息）
        self._text_channels: Dict[int, int] = {}  # guild_id -> text_channel_id

        self.logger.info("🎵 播放引擎初始化完成")
    
    def get_queue_manager(self, guild_id: int) -> IQueueManager:
        """
        获取或创建服务器的队列管理器
        
        Args:
            guild_id: Discord服务器ID
            
        Returns:
            队列管理器实例
        """
        if guild_id not in self._queue_managers:
            queue_manager = QueueManager(guild_id, self.persistence_manager, self.config)
            self._queue_managers[guild_id] = queue_manager
            self.logger.debug(f"为服务器 {guild_id} 创建队列管理器")
        
        return self._queue_managers[guild_id]

    def set_text_channel(self, guild_id: int, channel_id: int) -> None:
        """
        设置服务器的文本频道ID（用于发送通知消息）

        Args:
            guild_id: Discord服务器ID
            channel_id: 文本频道ID
        """
        self._text_channels[guild_id] = channel_id
        self.logger.debug(f"设置服务器 {guild_id} 的文本频道: {channel_id}")

    def get_text_channel_id(self, guild_id: int) -> Optional[int]:
        """
        获取服务器的文本频道ID

        Args:
            guild_id: Discord服务器ID

        Returns:
            文本频道ID，如果未设置则返回None
        """
        return self._text_channels.get(guild_id)

    # 事件处理器 (Dict [str, List[callable]])

    _event_handlers = {
        "song_requester_absent_skip": [], # 跳过点歌人不在语音频道的歌曲
        "show_song_info": [], # 歌曲信息
        "your_song_notification": [], # 要轮到你的歌了！
        "song_added_notification": [], # 歌曲添加到队列的公共通知
        "song_playback_failed": [], # 歌曲下载/播放失败并被跳过
        "playback_paused_network": [], # 连续网络失败，暂停后继续
    }

    # 网络失败重试与熔断参数
    NETWORK_RETRY_DELAYS = (3, 10)        # 同一首歌遇到网络错误时的重试间隔（秒）
    NETWORK_BREAKER_THRESHOLD = 3         # 连续多少首因网络失败后暂停
    NETWORK_BREAKER_BASE_PAUSE = 60       # 首次暂停秒数，之后每次翻倍
    NETWORK_BREAKER_MAX_PAUSE = 300       # 暂停上限（秒）
    
    def add_event_handler(self, event_type: str, handler: callable) -> None:
        """
        添加播放事件处理器
        
        Args:
            event_type: 事件类型
            handler: 事件处理函数
        """

        if event_type in self._event_handlers:
            self._event_handlers[event_type].append(handler)
            self.logger.debug(f"添加事件处理器: {event_type}")
        else:
            self.logger.warning(f"未知事件类型: {event_type}")

    async def _trigger_event(self, event_type: str, **kwargs) -> None:
        """
        触发播放事件
        
        Args:
            event_type: 事件类型
            *args: 事件参数
            **kwargs: 事件关键字参数
        """
        if event_type in self._event_handlers:
            for handler in self._event_handlers[event_type]:
                try:
                    kwargs['bot'] = self.bot  # 确保bot实例传递给处理器
                    await handler(**kwargs)
                except Exception as e:
                    self.logger.error(f"事件处理器 {handler.__name__} 处理 {event_type} 时出错: {e}")
        else:
            self.logger.warning(f"未知事件类型: {event_type}")

    async def _trigger_song_added_notification(self, guild_id: int, audio_info, position: int, source_type: str = "点歌", requester=None) -> None:
        """
        触发歌曲添加通知事件

        Args:
            guild_id: 服务器ID
            audio_info: 音频信息
            position: 队列位置
            source_type: 添加来源类型 ("点歌" 或 "抽卡")
            requester: 请求用户 (discord.Member)
        """
        try:
            channel_id = self.get_text_channel_id(guild_id)
            if not channel_id:
                self.logger.debug(f"服务器 {guild_id} 未设置文本频道，跳过歌曲添加通知")
                return

            # 触发歌曲添加通知事件
            await self._trigger_event(
                "song_added_notification",
                guild_id=guild_id,
                channel_id=channel_id,
                song=audio_info,
                position=position,
                source_type=source_type,
                requester=requester
            )

        except Exception as e:
            self.logger.error(f"触发歌曲添加通知事件失败: {e}", exc_info=True)

    async def add_song_to_queue(
        self, 
        url: str, 
        requester: discord.Member, 
        progress_callback: Optional[ProgressCallback] = None
    ) -> Tuple[bool, Optional[int], Optional[str]]:
        """
        添加歌曲到队列
        
        Args:
            url: 音频URL
            requester: 请求用户
            progress_callback: 进度回调
            
        Returns:
            (成功标志, 队列位置, 错误消息)
        """
        try:
            guild_id = requester.guild.id
            
            # 检查URL是否支持
            if not self.audio_provider_factory.is_supported_url(url):
                return False, None, "不支持的URL格式"

            # 提取音频信息（失败时带回面向用户的原因）
            audio_info, extract_error = await self.audio_provider_factory.extract_audio_info_detailed(url)
            if not audio_info:
                reason = extract_error or "未知原因"
                return False, None, f"无法获取音频信息：{reason}"
            
            # 添加到队列
            queue_manager = self.get_queue_manager(guild_id)
            try:
                position = await queue_manager.add_song(audio_info, requester)
            except Exception as e:
                # 检查是否是队列相关错误（重复歌曲、队列公平性或歌曲过长）
                error_msg = str(e)
                if ("已经请求了这首歌曲" in error_msg or
                    "已经有" in error_msg and "首歌曲在队列中" in error_msg or
                    "正在播放中" in error_msg or
                    "歌曲时长" in error_msg and "超过了最大限制" in error_msg):
                    return False, None, error_msg
                else:
                    raise  # 重新抛出其他异常

            self.logger.info(f"歌曲添加到队列 - 服务器 {guild_id}: {audio_info.title} (位置 {position})")

            # 触发歌曲添加通知事件
            await self._trigger_song_added_notification(guild_id, audio_info, position, "点歌", requester)

            # 如果没有正在播放，开始播放；否则这首可能成为下一首，尝试预取
            if not self.is_playing(guild_id):
                await self._start_playback_if_needed(guild_id)
            else:
                self._schedule_prefetch(guild_id)

            return True, position, None
            
        except Exception as e:
            error_msg = f"添加歌曲到队列失败: {e}"
            self.logger.error(error_msg)
            return False, None, error_msg
    
    async def skip_song(self, guild_id: int) -> Tuple[bool, Optional[SongInfo], Optional[str]]:
        """
        跳过当前歌曲

        Args:
            guild_id: 服务器ID

        Returns:
            (成功标志, 当前歌曲信息, 错误消息)
        """
        try:
            queue_manager = self.get_queue_manager(guild_id)

            # 获取当前歌曲信息用于返回
            current_song = queue_manager.get_current_song()

            if not current_song:
                return False, None, "当前没有歌曲在播放"

            # 停止当前播放 - 这会触发 after_playing 回调，playback loop 会自然地继续到下一首歌
            self.logger.debug(f"停止当前播放 - 服务器 {guild_id}")
            self.voice_manager.stop_audio(guild_id)

            # 清理当前音频文件
            self.logger.debug(f"清理当前音频文件 - 服务器 {guild_id}")
            await self._cleanup_current_audio(guild_id)

            self.logger.info(f"跳过歌曲 - 服务器 {guild_id}: {current_song.title}")

            return True, current_song, None

        except Exception as e:
            error_msg = f"跳过歌曲失败: {e}"
            self.logger.error(error_msg)
            return False, None, error_msg

    async def jump_to_position(self, guild_id: int, position: int) -> Tuple[bool, Optional[SongInfo], Optional[str]]:
        """
        跳转到队列中的指定位置

        Args:
            guild_id: 服务器ID
            position: 队列位置（从1开始）

        Returns:
            (成功标志, 目标歌曲信息, 错误消息)
        """
        try:
            queue_manager = self.get_queue_manager(guild_id)

            # 停止当前播放 - 这会触发 after_playing 回调
            self.logger.debug(f"停止当前播放以跳转 - 服务器 {guild_id}")
            self.voice_manager.stop_audio(guild_id)

            # 清理当前音频文件
            self.logger.debug(f"清理当前音频文件以跳转 - 服务器 {guild_id}")
            await self._cleanup_current_audio(guild_id)

            # 跳转到指定位置
            self.logger.debug(f"跳转到队列位置 {position} - 服务器 {guild_id}")
            target_song = await queue_manager.jump_to_position(position)

            if not target_song:
                return False, None, f"无效的队列位置: {position}"

            self.logger.info(f"跳转到位置 {position} - 服务器 {guild_id}: {target_song.title}")

            return True, target_song, None

        except Exception as e:
            error_msg = f"跳转到位置失败: {e}"
            self.logger.error(error_msg)
            return False, None, error_msg

    async def stop_playback(self, guild_id: int) -> Tuple[bool, Optional[str]]:
        """
        停止播放并清空队列

        Args:
            guild_id: 服务器ID

        Returns:
            (成功标志, 错误消息)
        """
        try:
            # 停止播放
            self.voice_manager.stop_audio(guild_id)

            # 清理播放时间跟踪
            self._cleanup_playback_tracking(guild_id)

            # 清空队列
            queue_manager = self.get_queue_manager(guild_id)
            cleared_count = await queue_manager.clear_queue()

            # 清理播放任务
            if guild_id in self._playback_tasks:
                self._playback_tasks[guild_id].cancel()
                del self._playback_tasks[guild_id]

            # 释放当前文件保护、丢弃预取与熔断状态（文件留在缓存中）
            await self._cleanup_current_audio(guild_id)
            self._discard_prefetch(guild_id)
            self._network_failure_streak.pop(guild_id, None)

            self.logger.info(f"停止播放 - 服务器 {guild_id}: 清空了 {cleared_count} 首歌曲")
            return True, None

        except Exception as e:
            error_msg = f"停止播放失败: {e}"
            self.logger.error(error_msg)
            return False, error_msg
    
    async def connect_to_user_channel(self, user: discord.Member) -> Tuple[bool, Optional[str]]:
        """
        连接到用户语音频道
        
        Args:
            user: Discord用户
            
        Returns:
            (成功标志, 错误消息)
        """
        return await self.voice_manager.connect_to_user_channel(user)
    
    def get_queue_info(self, guild_id: int) -> Dict[str, Any]:
        """
        获取队列信息
        
        Args:
            guild_id: 服务器ID
            
        Returns:
            队列信息字典
        """
        try:
            queue_manager = self.get_queue_manager(guild_id)
            # 由于接口限制，这里使用同步方法
            # 在实际使用中可能需要异步版本
            return asyncio.create_task(queue_manager.get_queue_info()).result()
        except:
            return {
                'guild_id': guild_id,
                'current_song': None,
                'queue_length': 0,
                'queue_songs': [],
                'total_duration': 0
            }
    
    def is_playing(self, guild_id: int) -> bool:
        """
        检查是否正在播放
        
        Args:
            guild_id: 服务器ID
            
        Returns:
            如果正在播放则返回True
        """
        return self.voice_manager.is_playing(guild_id)
    
    def is_paused(self, guild_id: int) -> bool:
        """
        检查是否暂停

        Args:
            guild_id: 服务器ID

        Returns:
            如果暂停则返回True
        """
        return self.voice_manager.is_paused(guild_id)

    def get_current_playback_position(self, guild_id: int) -> Optional[float]:
        """
        获取当前播放位置

        Args:
            guild_id: 服务器ID

        Returns:
            当前播放位置（秒），如果没有播放则返回None
        """
        if guild_id not in self._playback_start_times:
            return None

        start_time = self._playback_start_times[guild_id]
        current_time = time.time()

        # 计算已播放时间
        elapsed = current_time - start_time

        # 减去暂停时间
        total_paused = self._total_paused_duration.get(guild_id, 0.0)

        # 如果当前暂停，添加当前暂停时长
        if guild_id in self._playback_paused_times:
            current_pause_duration = current_time - self._playback_paused_times[guild_id]
            total_paused += current_pause_duration

        return max(0.0, elapsed - total_paused)

    def pause_playback(self, guild_id: int) -> bool:
        """
        暂停播放并记录暂停时间

        Args:
            guild_id: 服务器ID

        Returns:
            暂停是否成功
        """
        success = self.voice_manager.pause_audio(guild_id)
        if success and guild_id in self._playback_start_times:
            # 记录暂停开始时间
            self._playback_paused_times[guild_id] = time.time()
            self.logger.debug(f"记录暂停时间 - 服务器 {guild_id}")
        return success

    def resume_playback(self, guild_id: int) -> bool:
        """
        恢复播放并更新暂停时长

        Args:
            guild_id: 服务器ID

        Returns:
            恢复是否成功
        """
        success = self.voice_manager.resume_audio(guild_id)
        if success and guild_id in self._playback_paused_times:
            # 计算暂停时长并累加
            pause_start = self._playback_paused_times[guild_id]
            pause_duration = time.time() - pause_start

            if guild_id not in self._total_paused_duration:
                self._total_paused_duration[guild_id] = 0.0
            self._total_paused_duration[guild_id] += pause_duration

            # 清除暂停开始时间
            del self._playback_paused_times[guild_id]

            self.logger.debug(f"恢复播放，累计暂停时长: {self._total_paused_duration[guild_id]:.1f}秒 - 服务器 {guild_id}")
        return success
    
    async def _start_playback_if_needed(self, guild_id: int) -> None:
        """如果需要，开始播放下一首歌曲"""
        if guild_id in self._playback_tasks:
            return  # 已经有播放任务在运行
        
        # 创建播放任务
        task = asyncio.create_task(self._playback_loop(guild_id))
        self._playback_tasks[guild_id] = task
    
    async def _playback_loop(self, guild_id: int) -> None:
        """播放循环"""
        try:
            queue_manager = self.get_queue_manager(guild_id)
            
            while True:
                # 获取下一首歌曲 - 这里正确使用 get_next_song 来实际推进队列
                # 注意：只有在这里才应该调用 get_next_song，其他地方应该使用 peek_next_song
                song = await queue_manager.get_next_song()
                if not song:
                    break  # 队列为空
                
                # 检查添加歌曲至队列的用户是否仍在语音频道，不在则跳过
                # 处理 MockMember（已离开服务器的用户）和真实用户
                requester_name = getattr(song.requester, 'name', song.requester.display_name)
                is_mock_member = not hasattr(song.requester, 'guild') or song.requester.__class__.__name__ == 'MockMember'

                if is_mock_member or not song.requester.voice or not song.requester.voice.channel:
                    if is_mock_member:
                        self.logger.info(f"点歌人 {requester_name} 已离开服务器，跳过歌曲: {song.title}")
                    else:
                        self.logger.info(f"点歌人 {requester_name} 不在语音频道，跳过歌曲: {song.title}")

                    # 获取文本频道ID用于发送通知
                    text_channel_id = self.get_text_channel_id(guild_id)
                    if text_channel_id:
                        asyncio.create_task(
                            self._trigger_event("song_requester_absent_skip", guild_id=guild_id, channel_id=text_channel_id, song=song)
                        )
                    else:
                        self.logger.warning(f"⚠️ 服务器 {guild_id} 没有设置文本频道，无法发送跳过通知")
                    continue

                # 获取音频文件（优先复用预取结果；网络错误自动重试）
                success, audio_info, error = await self._obtain_audio(guild_id, song)
                if not success or not audio_info:
                    self.logger.error(f"下载音频失败 - {song.title}: {error}")
                    self._notify_playback_failed(guild_id, song, error)
                    queue_manager.notify_song_finished(song)
                    await self._handle_download_failure(guild_id, queue_manager, error)
                    continue

                self._network_failure_streak.pop(guild_id, None)

                # 播放音频
                if audio_info.file_path and os.path.exists(audio_info.file_path):
                    await self._play_audio_file(guild_id, audio_info.file_path, song)
                else:
                    # 直接播放URL，需要处理网易云的规范化URL
                    await self._play_audio_url(guild_id, song.url, song)

        except Exception as e:
            self.logger.error(f"播放循环出错 - 服务器 {guild_id}: {e}")
        finally:
            # 清理播放任务；队列播完后熔断计数清零，避免下次点歌一失败就长时间暂停
            self._network_failure_streak.pop(guild_id, None)
            if guild_id in self._playback_tasks:
                del self._playback_tasks[guild_id]
    
    # ------------------------------------------------------------------
    # 下载：预取复用、网络重试、熔断
    # ------------------------------------------------------------------

    @staticmethod
    def _is_requester_absent(song: SongInfo) -> bool:
        """点歌人已离开服务器（MockMember）或不在语音频道"""
        requester = getattr(song, "requester", None)
        if requester is None:
            return True
        is_mock_member = not hasattr(requester, 'guild') or requester.__class__.__name__ == 'MockMember'
        voice = getattr(requester, "voice", None)
        return is_mock_member or not voice or not getattr(voice, "channel", None)

    def _prefetch_enabled(self) -> bool:
        if not self.config:
            return True
        try:
            value = self.config.get('playback.prefetch_next', True)
        except Exception:
            return True
        return value if isinstance(value, bool) else True

    def _schedule_prefetch(self, guild_id: int) -> None:
        """
        在后台下载队首的下一首歌曲（当前歌开始播放后、或播放中有新歌入队时调用）

        幂等：同一 URL 已在预取则不重复。下载结果写入缓存，播放循环轮到它时直接复用。
        """
        if not self._prefetch_enabled():
            return
        try:
            next_song = self.get_queue_manager(guild_id).peek_next_song(0)
        except Exception as e:
            self.logger.debug(f"预取：读取下一首失败 - 服务器 {guild_id}: {e}")
            return
        url = getattr(next_song, "url", None) if next_song else None
        if not url or not isinstance(url, str):
            return
        # 点歌人不在语音频道的歌轮到时会被跳过，不必预取
        if self._is_requester_absent(next_song):
            return

        current = self._prefetches.get(guild_id)
        if current and current.url == url:
            return
        if current:
            self._discard_prefetch(guild_id)

        try:
            entry = _PrefetchEntry(url=url)
            entry.task = asyncio.create_task(self._run_prefetch(entry, getattr(next_song, "title", url)))
        except RuntimeError:
            return  # 没有运行中的事件循环
        self._prefetches[guild_id] = entry

    async def _run_prefetch(self, entry: _PrefetchEntry, title: str):
        async with self._prefetch_semaphore:
            entry.started = True
            self.logger.debug(f"预取下一首: {title}")
            try:
                result = await self.audio_provider_factory.download_audio(entry.url)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.warning(f"预取出错 - {title}: {e}")
                return False, None, ProviderMessage("预取失败", ErrorKind.UNKNOWN)
            if result and result[0]:
                self.logger.info(f"预取完成: {title}")
            else:
                self.logger.info(f"预取失败 - {title}: {result[2] if result else None}")
            return result

    def _discard_prefetch(self, guild_id: int) -> None:
        """丢弃预取引用；尚在排队的直接取消，已开始的让它下完（执行器线程无法中断，文件进入缓存）"""
        entry = self._prefetches.pop(guild_id, None)
        if entry and entry.task and not entry.started and not entry.task.done():
            entry.task.cancel()

    async def _obtain_audio(self, guild_id: int, song: SongInfo):
        """
        获取要播放的音频：复用同一首的预取结果，否则（或预取失败时）正常下载

        Returns:
            (成功标志, 音频信息, 错误消息)
        """
        entry = self._prefetches.get(guild_id)
        if entry and entry.url == song.url and entry.task is not None and (entry.started or entry.task.done()):
            self._prefetches.pop(guild_id, None)
            try:
                # shield：播放循环被取消时不连带取消下载
                result = await asyncio.shield(entry.task)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if not entry.task.cancelled() or (current is not None and current.cancelling()):
                    raise  # 播放循环本身被取消（停止/退出），不要吞掉
                result = None
            except Exception as e:
                self.logger.debug(f"预取任务异常: {e}")
                result = None
            if self._is_usable_download(result):
                return result
            if result and not result[0] and error_kind_of(result[2]) in (ErrorKind.CONTENT, ErrorKind.ENVIRONMENT):
                # 内容问题（已删除/地区限制）或运行环境问题（风控/CDN 拒绝）：立即重试没有意义，
                # 还会加重限流并让运维告警的连续失败计数翻倍
                return result
            self.logger.info(f"预取结果不可用，重新下载: {song.title}")
        elif entry and (entry.url != song.url or not entry.started):
            # 队列变化或预取还没开始：放弃预取，直接下载
            self._discard_prefetch(guild_id)

        result = await self._download_with_retry(song.url)
        if result and result[0] and result[1] and not self._is_usable_download(result):
            # 极小概率：缓存命中后文件刚好被淘汰，重新下载一次
            self.logger.warning(f"下载结果的本地文件已不存在，重新下载: {song.title}")
            result = await self._download_with_retry(song.url)
        return result

    @staticmethod
    def _is_usable_download(result) -> bool:
        """下载成功，且（若有本地文件）文件仍然存在"""
        if not result or not result[0] or not result[1]:
            return False
        file_path = getattr(result[1], "file_path", None)
        return not file_path or os.path.exists(file_path)

    async def _download_with_retry(self, url: str):
        """下载；遇到网络类错误按 NETWORK_RETRY_DELAYS 重试"""
        result = await self.audio_provider_factory.download_audio(url)
        for delay in self.NETWORK_RETRY_DELAYS:
            success, audio_info, error = result
            if (success and audio_info) or error_kind_of(error) != ErrorKind.NETWORK:
                return result
            self.logger.info(f"网络错误，{delay} 秒后重试下载: {url}")
            await asyncio.sleep(delay)
            result = await self.audio_provider_factory.download_audio(url)
        return result

    async def _handle_download_failure(self, guild_id: int, queue_manager: IQueueManager, error: Optional[str]) -> None:
        """
        熔断：连续多首因网络失败时暂停一段时间再继续，避免网络中断期间整队被快速清空

        非网络类失败（内容问题、风控等）会清零计数。
        """
        if error_kind_of(error) != ErrorKind.NETWORK:
            self._network_failure_streak.pop(guild_id, None)
            return

        streak = self._network_failure_streak.get(guild_id, 0) + 1
        self._network_failure_streak[guild_id] = streak
        if streak < self.NETWORK_BREAKER_THRESHOLD:
            return
        try:
            if queue_manager.get_queue_length() <= 0:
                self._network_failure_streak.pop(guild_id, None)
                return
        except Exception:
            pass

        pause = min(
            self.NETWORK_BREAKER_BASE_PAUSE * (2 ** (streak - self.NETWORK_BREAKER_THRESHOLD)),
            self.NETWORK_BREAKER_MAX_PAUSE,
        )
        self.logger.warning(f"连续 {streak} 首因网络问题下载失败，暂停 {pause} 秒 - 服务器 {guild_id}")
        text_channel_id = self.get_text_channel_id(guild_id)
        if text_channel_id:
            asyncio.create_task(
                self._trigger_event(
                    "playback_paused_network",
                    guild_id=guild_id,
                    channel_id=text_channel_id,
                    failures=streak,
                    pause_seconds=pause,
                )
            )
        await asyncio.sleep(pause)

    # ------------------------------------------------------------------
    # 缓存
    # ------------------------------------------------------------------

    def _on_cache_file_used(self, path: str) -> None:
        """工厂在返回本地文件时调用：更新 LRU，必要时在后台淘汰"""
        self.cache_manager.record_use(path)
        if self.cache_manager.over_limit:
            self._schedule_cache_enforce()

    def _schedule_cache_enforce(self) -> None:
        if self._cache_enforce_task and not self._cache_enforce_task.done():
            return
        try:
            self._cache_enforce_task = asyncio.create_task(self._enforce_cache())
        except RuntimeError:
            pass  # 没有运行中的事件循环

    async def _enforce_cache(self) -> None:
        try:
            report = await self.cache_manager.enforce_async(self.collect_protected_cache_prefixes())
            if report.over_limit:
                self.logger.warning(
                    f"缓存清理后仍超过上限（{report.total_bytes / 1024 / 1024:.1f} MB），剩余文件均受保护"
                )
        except Exception as e:
            self.logger.error(f"缓存清理出错: {e}", exc_info=True)

    def collect_protected_cache_prefixes(self) -> List[str]:
        """所有服务器当前歌曲、队列中歌曲和预取中歌曲对应的缓存文件名前缀"""
        urls: List[str] = []
        for queue_manager in list(self._queue_managers.values()):
            try:
                current = queue_manager.get_current_song()
                if current is not None:
                    urls.append(current.url)
                length = queue_manager.get_queue_length()
                urls.extend(song.url for song in queue_manager.get_queue_songs(0, max(length, 0)))
            except Exception as e:
                self.logger.debug(f"收集队列缓存前缀失败: {e}")
        urls.extend(entry.url for entry in self._prefetches.values())

        prefixes: List[str] = []
        seen = set()
        for url in urls:
            if not isinstance(url, str) or url in seen:
                continue
            seen.add(url)
            prefixes.extend(self.audio_provider_factory.cache_file_prefixes(url))
        return prefixes

    async def run_cache_maintenance(self) -> CacheReport:
        """每小时（及就绪时）的缓存维护：一次目录扫描重建索引、清理残留分片、超上限时淘汰"""
        report = await self.cache_manager.maintain_async(self.collect_protected_cache_prefixes())
        self.logger.info(
            f"缓存维护完成: {report.file_count} 个文件，{report.total_bytes / 1024 / 1024:.1f} MB"
            f" / 上限 {report.max_bytes / 1024 / 1024:.0f} MB；删除 {report.deleted_files} 个，"
            f"清理残留分片 {report.partials_removed} 个"
        )
        return report

    def _make_after_callback(self, guild_id: int, song: SongInfo, finished: asyncio.Event,
                             cache_key: Optional[Tuple[int, str]] = None):
        """
        生成 voice_client.play 的 after 回调

        discord.py 在播放线程中调用 after；这里通过 call_soon_threadsafe 回到事件循环，
        否则 asyncio.Event.set() 不会唤醒事件循环，切歌会随机等待到下一次网络事件。
        """
        loop = asyncio.get_running_loop()

        def on_finished(error) -> None:
            try:
                if error:
                    self.logger.error(f"播放出错: {error}")
                try:
                    # 通知队列管理器歌曲播放完成（用于重复检测）
                    self.get_queue_manager(guild_id).notify_song_finished(song)
                except Exception as e:
                    self.logger.warning(f"通知歌曲播放完成失败: {e}")
                # 清理播放时间跟踪
                self._cleanup_playback_tracking(guild_id)
                if cache_key is not None:
                    self.cache_manager.release(cache_key)
            finally:
                # 无论如何都要唤醒播放循环，否则该服务器的播放会永久卡住
                finished.set()

        def after_playing(error) -> None:
            try:
                loop.call_soon_threadsafe(on_finished, error)
            except RuntimeError:
                pass  # 事件循环已关闭（机器人正在退出）

        return after_playing

    def _notify_playback_failed(self, guild_id: int, song: SongInfo, reason: Optional[str]) -> None:
        """在文本频道通知某首歌因下载/播放失败被跳过"""
        text_channel_id = self.get_text_channel_id(guild_id)
        if not text_channel_id:
            self.logger.warning(f"⚠️ 服务器 {guild_id} 没有设置文本频道，无法发送播放失败通知")
            return
        asyncio.create_task(
            self._trigger_event(
                "song_playback_failed",
                guild_id=guild_id,
                channel_id=text_channel_id,
                song=song,
                reason=reason or "未知原因",
            )
        )

    def _get_ffmpeg_stream_options(self) -> Dict[str, str]:
        """获取流式播放 URL 时使用的 FFmpeg 参数（来自配置）"""
        before = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        options = "-vn"
        if self.config:
            try:
                before = self.config.get('music.ffmpeg_options.before', before) or before
                options = self.config.get('music.ffmpeg_options.options', options) or options
            except Exception:
                pass
        return {"before_options": before, "options": options}

    async def _play_audio_file(self, guild_id: int, file_path: str, song: SongInfo) -> None:
        """播放音频文件"""
        try:
            # 创建音频源
            audio_source = discord.FFmpegPCMAudio(file_path)

            # 播放完成事件
            playback_finished = asyncio.Event()
            # 播放期间保护该文件不被缓存淘汰（键含路径：上一首的结束回调不会误释放这一首）
            cache_key = (guild_id, file_path)
            after_playing = self._make_after_callback(guild_id, song, playback_finished, cache_key=cache_key)
            # 预取的文件可能在一整首歌之前写入：开始播放时刷新 LRU 时间，并在播放期间保护
            self.cache_manager.record_use(file_path)
            self.cache_manager.protect(cache_key, file_path)
            self._current_audio_files[guild_id] = file_path

            # 开始播放
            success = await self.voice_manager.play_audio(guild_id, audio_source, after_playing)
            if not success:
                self.cache_manager.release(cache_key)
                return

            # 记录播放开始时间
            self._playback_start_times[guild_id] = time.time()
            self._total_paused_duration[guild_id] = 0.0
            if guild_id in self._playback_paused_times:
                del self._playback_paused_times[guild_id]

            self.logger.info(f"正在播放: {song.title}")

            # 触发歌曲信息显示事件（修复缺失的事件触发）
            self.logger.debug(f"🎵 触发歌曲信息显示事件 - 服务器 {guild_id}, 歌曲: {song.title}")
            text_channel_id = self.get_text_channel_id(guild_id)
            if text_channel_id:
                asyncio.create_task(
                    self._trigger_event("show_song_info", guild_id=guild_id, channel_id=text_channel_id, song=song)
                )
            else:
                self.logger.warning(f"⚠️ 服务器 {guild_id} 没有设置文本频道，无法显示歌曲信息")

            # 后台预取下一首，并检查下一首歌曲的点歌人状态（如果配置启用）
            self._schedule_prefetch(guild_id)
            await self._check_and_notify_next_song(guild_id)

            # 等待播放完成
            await playback_finished.wait()

        except Exception as e:
            self.logger.error(f"播放音频文件失败: {e}")
            self._cleanup_playback_tracking(guild_id)
            self.cache_manager.release((guild_id, file_path))

    async def _resolve_playable_url(self, url: str) -> Optional[str]:
        """
        解析URL为可播放的直链

        对于网易云音乐的规范化URL，需要调用 resolve_playable_url 方法
        对于其他URL，直接返回原始URL

        Args:
            url: 原始URL（可能是规范化URL）

        Returns:
            可播放的直链URL，解析失败时返回None
        """
        try:
            # 检测URL对应的提供者
            provider = self.audio_provider_factory.detect_provider_for_url(url)

            if provider and provider.name.lower() == 'netease':
                # 对于网易云音乐，需要解析规范化URL为可播放直链
                self.logger.debug(f"解析网易云规范化URL: {url}")

                # 检查是否有 resolve_playable_url 方法（新版本的 NetEaseProvider）
                if hasattr(provider, 'resolve_playable_url'):
                    playable_url = await provider.resolve_playable_url(url)
                    if playable_url:
                        self.logger.debug(f"成功解析网易云播放链接: {url} -> {playable_url[:100]}...")
                        return playable_url
                    else:
                        self.logger.error(f"网易云播放链接解析失败: {url}")
                        return None
                else:
                    # 兼容旧版本的 NetEaseProvider，直接使用原始URL
                    self.logger.debug(f"使用兼容模式，直接返回原始URL: {url}")
                    return url
            else:
                # 对于其他提供者（YouTube、Catbox等），直接使用原始URL
                self.logger.debug(f"非网易云URL，直接使用原始URL: {url}")
                return url

        except Exception as e:
            self.logger.error(f"解析播放URL时出错: {e}", exc_info=True)
            return None

    async def _play_audio_url(self, guild_id: int, url: str, song: SongInfo) -> None:
        """播放音频URL"""
        try:
            # 处理网易云的规范化URL，需要解析为可播放直链
            playable_url = await self._resolve_playable_url(url)
            if not playable_url:
                self.logger.error(f"无法解析播放链接: {url}")
                # 跳过这首歌，直接返回让播放循环继续到下一首
                return

            self.logger.debug(f"使用播放链接: {playable_url}")

            # 创建音频源（流式播放需要断线重连参数）
            audio_source = discord.FFmpegPCMAudio(playable_url, **self._get_ffmpeg_stream_options())

            # 播放完成事件
            playback_finished = asyncio.Event()
            after_playing = self._make_after_callback(guild_id, song, playback_finished)

            # 开始播放
            success = await self.voice_manager.play_audio(guild_id, audio_source, after_playing)
            if not success:
                return

            # 记录播放开始时间
            self._playback_start_times[guild_id] = time.time()
            self._total_paused_duration[guild_id] = 0.0
            if guild_id in self._playback_paused_times:
                del self._playback_paused_times[guild_id]

            # 触发歌曲信息显示事件
            self.logger.debug(f"🎵 触发歌曲信息显示事件 - 服务器 {guild_id}, 歌曲: {song.title}")
            text_channel_id = self.get_text_channel_id(guild_id)
            if text_channel_id:
                asyncio.create_task(
                    self._trigger_event("show_song_info", guild_id=guild_id, channel_id=text_channel_id, song=song)
                )
            else:
                self.logger.warning(f"⚠️ 服务器 {guild_id} 没有设置文本频道，无法显示歌曲信息")

            # 后台预取下一首，并检查下一首歌曲的点歌人状态（如果配置启用）
            self._schedule_prefetch(guild_id)
            await self._check_and_notify_next_song(guild_id)

            self.logger.info(f"正在播放: {song.title}")

            # 等待播放完成
            await playback_finished.wait()

        except Exception as e:
            self.logger.error(f"播放音频URL失败: {e}")
            self._cleanup_playback_tracking(guild_id)
    
    def _cleanup_playback_tracking(self, guild_id: int) -> None:
        """清理播放时间跟踪"""
        if guild_id in self._playback_start_times:
            del self._playback_start_times[guild_id]
        if guild_id in self._playback_paused_times:
            del self._playback_paused_times[guild_id]
        if guild_id in self._total_paused_duration:
            del self._total_paused_duration[guild_id]

    async def _cleanup_current_audio(self, guild_id: int) -> None:
        """
        释放当前歌曲文件的缓存保护

        文件不再在跳过/跳转/停止时删除：重复点播可直接命中缓存，
        容量由 TempCacheManager 统一按 LRU 控制。
        """
        file_path = self._current_audio_files.pop(guild_id, None)
        if file_path:
            self.cache_manager.release((guild_id, file_path))

    async def _check_and_notify_next_song(self, guild_id: int) -> None:
        """
        检查下首和下下首歌曲的点歌人状态并发送通知（如果配置启用）

        这是一个可配置的功能，允许服务器管理员控制是否向缺席用户发送
        "轮到你的歌了"的提醒通知。

        Args:
            guild_id: 服务器ID
        """
        try:
            # 检查配置是否启用缺席用户通知
            notify_absent_users = True  # 默认启用
            if self.config:
                notify_absent_users = self.config.is_notify_absent_users_enabled()

            if not notify_absent_users:
                self.logger.debug(f"🔕 缺席用户通知已禁用 - 服务器 {guild_id}")
                return

            # 查看下下首歌曲（不从队列中移除）- 修复队列同步问题
            # 如果是原来的下首歌曲会导致没有通知的连锁反应
            queue_manager = self.get_queue_manager(guild_id)
            next_song = queue_manager.peek_next_song() # 获取下首
            next_2_song = queue_manager.peek_next_song(1)  # 获取下下首歌曲（索引从 0 开始，0 为下一首）

            if not next_song:
                self.logger.debug(f"📭 没有下一首歌曲 - 服务器 {guild_id}")
                return

            # 处理 MockMember（已离开服务器的用户）和真实用户
            requester_name = getattr(next_song.requester, 'name', next_song.requester.display_name)
            is_mock_member = not hasattr(next_song.requester, 'guild') or next_song.requester.__class__.__name__ == 'MockMember'

            self.logger.debug(f"🔍 检查下一首歌曲的点歌人状态: {next_song.title} - {requester_name}")

            # 检查下一首歌曲的点歌人是否在语音频道
            if is_mock_member or not next_song.requester.voice or not next_song.requester.voice.channel:
                if is_mock_member:
                    self.logger.debug(f"📢 下一首歌曲的点歌人 {requester_name} 已离开服务器，发送提醒通知")
                else:
                    self.logger.debug(f"📢 下一首歌曲的点歌人 {requester_name} 不在语音频道，发送提醒通知")

                # 获取文本频道ID用于发送通知
                text_channel_id = self.get_text_channel_id(guild_id)
                if text_channel_id:
                    asyncio.create_task(
                        self._trigger_event(
                            "your_song_notification",
                            guild_id=guild_id,
                            channel_id=text_channel_id,
                            song=next_song,
                            interval=1
                        )
                    )
                else:
                    self.logger.warning(f"⚠️ 服务器 {guild_id} 没有设置文本频道，无法发送提醒通知")
            else:
                self.logger.debug(f"✅ 下一首歌曲的点歌人 {next_song.requester.name} 在语音频道中")

            # 只有一首待播歌曲时没有“下下首”
            if not next_2_song:
                return

            requester2_name = getattr(next_2_song.requester, 'name', next_2_song.requester.display_name)
            is_mock_member2 = not hasattr(next_2_song.requester, 'guild') or next_2_song.requester.__class__.__name__ == 'MockMember'
            self.logger.debug(f"🔍 检查下下首歌曲的点歌人状态: {next_2_song.title} - {requester2_name}")

            if is_mock_member2 or not next_2_song.requester.voice or not next_2_song.requester.voice.channel:
                if is_mock_member2:
                    self.logger.debug(f"📢 下下首歌曲的点歌人 {requester2_name} 已离开服务器，发送提醒通知")
                else:
                    self.logger.debug(f"📢 下下首歌曲的点歌人 {requester2_name} 不在语音频道，发送提醒通知")
                
                text_channel_id = self.get_text_channel_id(guild_id)
                if text_channel_id:
                    asyncio.create_task(
                        self._trigger_event(
                            "your_song_notification",
                            guild_id=guild_id,
                            channel_id=text_channel_id,
                            song=next_2_song,
                            interval=2
                        )
                    )
            
        except Exception as e:
            self.logger.error(f"❌ 检查下一首歌曲通知时出错 - 服务器 {guild_id}: {e}", exc_info=True)

    async def initialize_persistence(self) -> None:
        """初始化持久化系统并恢复所有队列状态"""
        if not self.persistence_manager:
            self.logger.info("队列持久化未启用")
            return

        try:
            self.logger.info("🔄 开始恢复队列状态...")
            
            # 获取所有有保存状态的服务器
            guild_ids = await self.persistence_manager.get_all_guild_ids()
            if not guild_ids:
                self.logger.info("没有找到需要恢复的队列状态")
                return

            restored_count = 0
            for guild_id in guild_ids:
                try:
                    guild = self.bot.get_guild(guild_id)
                    if not guild:
                        self.logger.warning(f"无法找到服务器 {guild_id}，跳过恢复")
                        continue

                    # 获取队列管理器并恢复状态
                    queue_manager = self.get_queue_manager(guild_id)
                    success = await queue_manager.restore_from_persistence(guild)
                    
                    if success:
                        restored_count += 1
                        self.logger.info(f"✅ 服务器 {guild_id} 队列状态恢复成功")

                except Exception as e:
                    self.logger.error(f"恢复服务器 {guild_id} 队列状态时出错: {e}")

            self.logger.info(f"队列恢复完成: {restored_count}/{len(guild_ids)} 个服务器成功恢复")

        except Exception as e:
            self.logger.error(f"初始化持久化系统时出错: {e}")

    async def manual_save(self, guild_id: int) -> None:
        """
        手动保存当前服务器的队列状态到持久化存储

        Args:
            guild_id: 服务器ID
        """
        if not self.persistence_manager:
            self.logger.info("队列持久化未启用，无法手动保存")
            return

        try:
            queue_manager = self.get_queue_manager(guild_id)
            await queue_manager._save_state()
            self.logger.info(f"手动保存服务器 {guild_id} 的队列状态成功")
        except Exception as e:
            self.logger.error(f"手动保存服务器 {guild_id} 队列状态失败: {e}")