"""
音频提供者工厂 - 管理和创建音频提供者实例

提供统一的接口来获取合适的音频提供者，支持多种音频源的自动检测和处理。

所有入口（点歌、抽卡、队列恢复、播放时下载）都经过 resolve_input：
先从任意文本中提取链接，再交给第一个能识别它的提供者并规范化，
因此历史数据库里保存的整段分享文案也能被正确处理。
"""

import dataclasses
import logging
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from similubot.core.interfaces import AudioInfo, IAudioProvider
from similubot.utils.config_manager import ConfigManager
from similubot.utils.url_input import extract_urls
from .bilibili_provider import BilibiliProvider
from .catbox_provider import CatboxProvider
from .netease_provider import NetEaseProvider
from .soundcloud_provider import SoundCloudProvider
from .youtube_provider import YouTubeProvider


class AudioProviderFactory:
    """
    音频提供者工厂

    负责管理所有音频提供者，提供统一的接口来处理不同类型的音频源。
    支持自动检测URL类型并选择合适的提供者。
    """

    # 元数据缓存：避免“入队提取一次、回复消息再提取一次”的重复网络请求
    METADATA_CACHE_TTL = 600  # 秒
    METADATA_CACHE_SIZE = 256

    def __init__(self, temp_dir: str = "./temp", config: Optional[ConfigManager] = None):
        """
        初始化音频提供者工厂

        Args:
            temp_dir: 临时文件目录
            config: 配置管理器
        """
        self.temp_dir = temp_dir
        self.config = config

        # 初始化所有提供者（顺序即匹配优先级）
        self._providers: List[IAudioProvider] = [
            YouTubeProvider(temp_dir, config),
            CatboxProvider(temp_dir),
            NetEaseProvider(temp_dir, config),
            BilibiliProvider(temp_dir, config),
            SoundCloudProvider(temp_dir),
        ]

        # 创建提供者映射
        self._provider_map: Dict[str, IAudioProvider] = {
            'youtube': self._providers[0],
            'catbox': self._providers[1],
            'netease': self._providers[2],
            'bilibili': self._providers[3],
            'soundcloud': self._providers[4],
        }

        self._metadata_cache: "OrderedDict[str, Tuple[float, AudioInfo]]" = OrderedDict()

        # 本地文件使用观察者：任何返回本地文件的提取/下载成功后调用（缓存管理器据此记账与更新 LRU）
        self._file_observer: Optional[Callable[[str], None]] = None
        self.logger = logging.getLogger("similubot.provider.factory")

    # ------------------------------------------------------------------
    # 运维挂载点
    # ------------------------------------------------------------------

    def set_operation_listener(self, listener: Optional[Callable[..., None]]) -> None:
        """为所有提供者挂载操作结果监听器（见 BaseAudioProvider.operation_listener）"""
        for provider in self._providers:
            if hasattr(provider, "operation_listener"):
                provider.operation_listener = listener

    def set_file_observer(self, observer: Optional[Callable[[str], None]]) -> None:
        """设置本地文件使用观察者"""
        self._file_observer = observer

    def _observe(self, info: Optional[AudioInfo]) -> None:
        path = getattr(info, "file_path", None) if info else None
        if not path or not self._file_observer or not isinstance(path, str):
            return
        try:
            self._file_observer(path)
        except Exception as e:  # pragma: no cover - 防御
            self.logger.debug(f"文件观察者出错: {e}")

    def cache_file_prefixes(self, url: str) -> List[str]:
        """链接对应的缓存文件名前缀（纯计算，无 IO）；无法确定时返回空列表"""
        try:
            normalized, provider = self.resolve_input(url)
            if not provider or not normalized:
                return []
            getter = getattr(provider, "cache_file_prefixes", None)
            prefixes = getter(normalized) if callable(getter) else []
            return [p for p in prefixes if isinstance(p, str) and p]
        except Exception:
            return []

    # ------------------------------------------------------------------
    # 提供者查询
    # ------------------------------------------------------------------

    def get_supported_providers(self) -> List[str]:
        """获取支持的提供者名称列表"""
        return list(self._provider_map.keys())

    def get_provider_by_name(self, name: str) -> Optional[IAudioProvider]:
        """根据名称获取提供者"""
        return self._provider_map.get(name.lower())

    def _match_provider(self, url: str) -> Optional[IAudioProvider]:
        for provider in self._providers:
            try:
                if provider.is_supported_url(url):
                    return provider
            except Exception:
                continue
        return None

    def resolve_input(self, text: str) -> Tuple[Optional[str], Optional[IAudioProvider]]:
        """
        从用户输入（可能是分享文案、嵌入代码等）中解析出规范化链接及其提供者

        Args:
            text: 用户输入或历史记录中的 URL 字段

        Returns:
            (规范化URL, 提供者)；没有可处理的链接时均为 None
        """
        if not text:
            return None, None

        for candidate in extract_urls(text):
            provider = self._match_provider(candidate)
            if provider:
                normalize = getattr(provider, "normalize_url", None)
                normalized = normalize(candidate) if callable(normalize) else candidate
                return normalized or candidate, provider
        return None, None

    def normalize_input(self, text: str) -> Optional[str]:
        """返回输入中第一个受支持链接的规范化形式"""
        url, _ = self.resolve_input(text)
        return url

    def detect_provider_for_url(self, url: str) -> Optional[IAudioProvider]:
        """自动检测URL（或包含URL的文本）对应的提供者"""
        _, provider = self.resolve_input(url)
        return provider

    def is_supported_url(self, url: str) -> bool:
        """检查输入中是否包含被任何提供者支持的链接"""
        return self.detect_provider_for_url(url) is not None

    def get_supported_url_patterns(self) -> Dict[str, List[str]]:
        """获取所有提供者支持的URL形式（用于帮助说明）"""
        return {
            'youtube': [
                'https://www.youtube.com/watch?v=*',
                'https://youtu.be/*',
                'https://www.youtube.com/shorts/*',
                'https://music.youtube.com/watch?v=*',
            ],
            'bilibili': [
                'https://www.bilibili.com/video/BV*',
                'https://b23.tv/*',
                'https://m.bilibili.com/video/BV*',
            ],
            'netease': [
                'https://music.163.com/song?id=*',
                'https://y.music.163.com/m/song?id=*',
                'https://163cn.tv/*',
            ],
            'catbox': [
                'https://files.catbox.moe/*.mp3',
                'https://litter.catbox.moe/*.mp3',
            ],
            'soundcloud': [
                'https://soundcloud.com/*/*',
                'https://on.soundcloud.com/*',
            ],
        }

    # ------------------------------------------------------------------
    # 元数据缓存
    # ------------------------------------------------------------------

    def _cache_get(self, key: str) -> Optional[AudioInfo]:
        entry = self._metadata_cache.get(key)
        if not entry:
            return None
        stored_at, info = entry
        if time.monotonic() - stored_at > self.METADATA_CACHE_TTL:
            self._metadata_cache.pop(key, None)
            return None
        self._metadata_cache.move_to_end(key)
        return dataclasses.replace(info)

    def _cache_put(self, keys: List[str], info: AudioInfo) -> None:
        snapshot = dataclasses.replace(info)
        now = time.monotonic()
        for key in keys:
            if not key:
                continue
            self._metadata_cache[key] = (now, snapshot)
            self._metadata_cache.move_to_end(key)
        while len(self._metadata_cache) > self.METADATA_CACHE_SIZE:
            self._metadata_cache.popitem(last=False)

    def clear_metadata_cache(self) -> None:
        self._metadata_cache.clear()

    # ------------------------------------------------------------------
    # 提取与下载
    # ------------------------------------------------------------------

    async def extract_audio_info_detailed(self, url: str) -> Tuple[Optional[AudioInfo], Optional[str]]:
        """
        从URL（或包含URL的文本）提取音频信息，失败时给出原因

        Returns:
            (音频信息, 错误原因)
        """
        normalized, provider = self.resolve_input(url)
        if not provider or not normalized:
            return None, "不支持的链接"

        cached = self._cache_get(normalized)
        if cached:
            self._observe(cached)
            return cached, None

        detailed = getattr(provider, "extract_audio_info_detailed", None)
        if callable(detailed):
            info, error = await detailed(normalized)
        else:  # 兼容未继承 BaseAudioProvider 的提供者
            info = await provider.extract_audio_info(normalized)
            error = None if info else "无法获取音频信息"

        if info:
            self._cache_put([normalized, info.url], info)
            self._observe(info)
            return dataclasses.replace(info), None
        return None, error or "无法获取音频信息"

    async def extract_audio_info(self, url: str) -> Optional[AudioInfo]:
        """从URL提取音频信息，失败时返回None"""
        info, _ = await self.extract_audio_info_detailed(url)
        return info

    async def download_audio(self, url: str, progress_callback=None):
        """
        下载音频文件

        Returns:
            (成功标志, 音频信息, 错误消息)
        """
        normalized, provider = self.resolve_input(url)
        if not provider or not normalized:
            return False, None, "不支持的URL格式"

        result = await provider.download_audio(normalized, progress_callback)
        try:
            success, info = result[0], result[1]
        except (TypeError, IndexError):
            return result
        if success and info:
            self._observe(info)
        return result

    # ------------------------------------------------------------------
    # 统计与清理
    # ------------------------------------------------------------------

    def get_provider_stats(self) -> Dict[str, Any]:
        """获取提供者统计信息"""
        return {
            'total_providers': len(self._providers),
            'supported_providers': self.get_supported_providers(),
            'url_patterns': self.get_supported_url_patterns(),
        }

    def cleanup_temp_files(self, max_age_hours: int = 24) -> Dict[str, Any]:
        """清理所有提供者的临时文件"""
        cleanup_results: Dict[str, Any] = {}
        for provider in self._providers:
            if hasattr(provider, 'cleanup_temp_files'):
                try:
                    cleanup_results[provider.name] = provider.cleanup_temp_files(max_age_hours)
                except Exception as e:
                    cleanup_results[provider.name] = f"清理失败: {e}"
        return cleanup_results
