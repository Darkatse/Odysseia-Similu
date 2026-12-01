"""
音频提供者基类 - 定义音频提供者的通用功能

提供音频提供者的基础实现，包含通用的错误处理和日志记录。
"""

import logging
from abc import ABC
from typing import Callable, List, Optional, Tuple
from similubot.core.interfaces import IAudioProvider, AudioInfo
from similubot.progress.base import ProgressCallback
from .errors import ProviderError, ProviderMessage, ErrorKind


class BaseAudioProvider(IAudioProvider, ABC):
    """
    音频提供者基类
    
    提供音频提供者的通用功能，包括日志记录和错误处理。
    子类需要实现具体的音频源处理逻辑。
    """
    
    def __init__(self, name: str, temp_dir: str = "./temp"):
        """
        初始化音频提供者
        
        Args:
            name: 提供者名称
            temp_dir: 临时文件目录
        """
        self.name = name
        self.temp_dir = temp_dir
        self.logger = logging.getLogger(f"similubot.provider.{name.lower()}")
        
        self.logger.debug(f"{name} 音频提供者初始化完成")
    
    def _log_extraction_start(self, url: str) -> None:
        """记录开始提取音频信息"""
        self.logger.debug(f"开始提取 {self.name} 音频信息: {url}")
    
    def _log_extraction_success(self, audio_info: AudioInfo) -> None:
        """记录提取成功"""
        self.logger.info(f"{self.name} 音频信息提取成功: {audio_info.title} ({audio_info.duration}s)")
    
    def _log_extraction_error(self, url: str, error: Exception) -> None:
        """记录提取错误"""
        self.logger.error(f"{self.name} 音频信息提取失败 - {url}: {error}")
    
    def _log_download_start(self, url: str) -> None:
        """记录开始下载"""
        self.logger.debug(f"开始下载 {self.name} 音频: {url}")
    
    def _log_download_success(self, audio_info: AudioInfo) -> None:
        """记录下载成功"""
        self.logger.info(f"{self.name} 音频下载成功: {audio_info.title}")
    
    def _log_download_error(self, url: str, error: Exception) -> None:
        """记录下载错误"""
        self.logger.error(f"{self.name} 音频下载失败 - {url}: {error}")
    
    def normalize_url(self, url: str) -> str:
        """
        将已被本提供者识别的 URL 规范化（同步、无网络IO）

        子类可覆盖，例如去掉跟踪参数、把嵌入播放器链接转换为标准链接。
        默认原样返回。
        """
        return url

    def cache_file_prefixes(self, url: str) -> List[str]:
        """
        该（规范化）链接在临时目录中对应缓存文件的文件名前缀

        供缓存管理器保护队列中歌曲的文件；无法确定时返回空列表。纯计算，不做 IO。
        """
        return []

    # 操作结果监听器：(提供者名称, 操作, url, 是否成功, 错误类别, 技术细节) -> None
    # 由工厂统一挂载（运维告警统计），默认不挂
    operation_listener: Optional[Callable[..., None]] = None

    def _on_operation_result(self, operation: str, url: str, success: bool,
                             kind: Optional[str] = None, detail: Optional[str] = None) -> None:
        """
        操作结果钩子（提取/下载）

        在事件循环线程中调用，转发给 operation_listener；监听器异常不影响主流程。
        """
        listener = self.operation_listener
        if listener is None:
            return None
        try:
            listener(self.name, operation, url, success, kind, detail)
        except Exception as e:  # pragma: no cover - 防御
            self.logger.debug(f"操作结果监听器出错: {e}")
        return None

    async def extract_audio_info_detailed(self, url: str) -> Tuple[Optional[AudioInfo], Optional[str]]:
        """
        提取音频信息，并在失败时返回面向用户的原因

        Args:
            url: 音频URL

        Returns:
            (音频信息, 错误原因)，二者恰有一个为 None
        """
        try:
            self._log_extraction_start(url)
            audio_info = await self._extract_audio_info_impl(url)

            if audio_info:
                self._log_extraction_success(audio_info)
                self._on_operation_result("extract", url, True)
                return audio_info, None

            self.logger.warning(f"{self.name} 音频信息提取返回空结果: {url}")
            self._on_operation_result("extract", url, False, ErrorKind.UNKNOWN, "提取返回空结果")
            return None, ProviderMessage(f"无法获取 {self.name} 音频信息", ErrorKind.UNKNOWN)

        except ProviderError as e:
            self.logger.warning(f"{self.name} 音频信息提取失败 [{e.kind}] - {url}: {e.detail or e.user_message}")
            self._on_operation_result("extract", url, False, e.kind, e.detail or e.user_message)
            return None, ProviderMessage(e.user_message, e.kind)
        except Exception as e:
            self._log_extraction_error(url, e)
            self._on_operation_result("extract", url, False, ErrorKind.UNKNOWN, f"{type(e).__name__}: {e}")
            return None, ProviderMessage(f"无法获取 {self.name} 音频信息", ErrorKind.UNKNOWN)

    async def extract_audio_info(self, url: str) -> Optional[AudioInfo]:
        """
        提取音频信息（带错误处理的包装方法）

        Args:
            url: 音频URL

        Returns:
            音频信息，失败时返回None
        """
        audio_info, _ = await self.extract_audio_info_detailed(url)
        return audio_info

    async def download_audio(self, url: str, progress_callback: Optional[ProgressCallback] = None) -> Tuple[bool, Optional[AudioInfo], Optional[str]]:
        """
        下载音频文件（带错误处理的包装方法）

        Args:
            url: 音频URL
            progress_callback: 进度回调

        Returns:
            (成功标志, 音频信息, 错误消息)
        """
        try:
            self._log_download_start(url)
            success, audio_info, error = await self._download_audio_impl(url, progress_callback)

            if success and audio_info:
                self._log_download_success(audio_info)
                self._on_operation_result("download", url, True)
                return True, audio_info, None

            error_msg = error or f"{self.name} 音频下载失败"
            self.logger.warning(error_msg)
            kind = getattr(error_msg, "kind", None) or ErrorKind.UNKNOWN
            self._on_operation_result("download", url, False, kind, str(error_msg))
            return False, None, ProviderMessage(error_msg, kind)

        except ProviderError as e:
            self.logger.warning(f"{self.name} 音频下载失败 [{e.kind}] - {url}: {e.detail or e.user_message}")
            self._on_operation_result("download", url, False, e.kind, e.detail or e.user_message)
            return False, None, ProviderMessage(e.user_message, e.kind)
        except Exception as e:
            # 原始异常可能包含本地路径等内部信息，只记录日志，不展示给用户
            self._log_download_error(url, e)
            self._on_operation_result("download", url, False, ErrorKind.UNKNOWN, f"{type(e).__name__}: {e}")
            return False, None, ProviderMessage(f"{self.name} 音频下载失败", ErrorKind.UNKNOWN)
    
    # 抽象方法，由子类实现
    async def _extract_audio_info_impl(self, url: str) -> Optional[AudioInfo]:
        """子类实现的音频信息提取逻辑"""
        raise NotImplementedError
    
    async def _download_audio_impl(self, url: str, progress_callback: Optional[ProgressCallback] = None) -> Tuple[bool, Optional[AudioInfo], Optional[str]]:
        """子类实现的音频下载逻辑"""
        raise NotImplementedError
