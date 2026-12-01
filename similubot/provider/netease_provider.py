"""
网易云音乐提供者

核心设计：
1. AudioInfo.url 存储规范化URL（https://music.163.com/song?id=N），而不是临时播放链接
2. 入队时即检查可播放性（会员直链 / 经代理的外链），不可播放时给出明确原因
3. 播放前（下载时）先查本地缓存，未命中才实时解析播放链接并下载
4. 支持分享短链接（163cn.tv / 163cn.link）、官方嵌入播放器代码、路径形式链接
5. 无法提取ID的 music.126.net 直链走降级模式（信息不完整，过期后无法重播）
"""

import asyncio
import glob
import hashlib
import os
import re
import uuid
from typing import Optional, Tuple, Dict, Any, List
from urllib.parse import urlparse

import aiohttp

from similubot.core.interfaces import AudioInfo
from similubot.progress.base import ProgressCallback, ProgressInfo, ProgressStatus
from similubot.utils.netease_api_client import (
    NetEaseApiClient,
    BROWSER_USER_AGENT,
    NETEASE_REFERER,
    is_audio_content_type,
)
from similubot.utils.netease_search import canonical_song_url
from similubot.utils.config_manager import ConfigManager
from .base import BaseAudioProvider
from .errors import ProviderError, ErrorKind


# 面向用户的错误说明
MSG_UNRECOGNIZED_URL = "无法识别该网易云音乐链接"
MSG_METADATA_FAILED = "无法获取网易云歌曲信息（歌曲可能不存在，或信息服务暂时不可用）"
MSG_DIRECT_LINK_EXPIRED = "网易云直链已过期，请使用歌曲页面链接重新点歌"
MSG_DOWNLOAD_REJECTED = "网易云音频服务器拒绝了下载请求"
MSG_DOWNLOAD_SERVER_ERROR = "网易云音频服务器暂时不可用，请稍后再试"
MSG_DOWNLOAD_NOT_AUDIO = "网易云返回的不是音频文件"
MSG_DOWNLOAD_TIMEOUT = "下载网易云音频超时，请稍后再试"
MSG_DOWNLOAD_NETWORK = "下载网易云音频时网络出错，请稍后再试"
MSG_DOWNLOAD_INCOMPLETE = "网易云音频下载不完整，请稍后再试"
MSG_DOWNLOAD_EMPTY = "下载的网易云音频文件为空"
MSG_DOWNLOAD_SAVE_FAILED = "保存网易云音频文件失败"

# 网易云音频 CDN 直链：只允许 music.126.net 及其子域名（防止借“直链”让机器人请求任意地址）
_DIRECT_AUDIO_PATH_RE = re.compile(r"\.(?:mp3|flac|m4a|aac)$", re.IGNORECASE)


def is_netease_cdn_audio_url(url: str) -> bool:
    """判断是否为 music.126.net 域名下的音频直链（按真实主机名判断，而不是子串匹配）"""
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        return False
    if host != "music.126.net" and not host.endswith(".music.126.net"):
        return False
    return bool(_DIRECT_AUDIO_PATH_RE.search(parsed.path))


class NetEaseProvider(BaseAudioProvider):
    """
    网易云音乐音频提供者

    主要职责：
    1. 识别网易云音乐URL（含短链接、嵌入代码）
    2. 提取音频元数据并生成规范化URL，入队时检查可播放性
    3. 在播放前解析规范化URL为可播放直链
    4. 下载音频文件（优先使用本地缓存）
    """

    def __init__(self, temp_dir: str = "./temp", config: Optional[ConfigManager] = None):
        """
        初始化网易云音乐提供者

        Args:
            temp_dir: 临时文件目录
            config: 配置管理器实例，用于反向代理配置
        """
        super().__init__("NetEase", temp_dir)
        self.config = config

        # 初始化API客户端
        self.api_client = NetEaseApiClient(config)

        # 包含歌曲ID的URL模式
        self.song_url_patterns = [
            r'music\.163\.com/song\?id=(\d+)',
            r'music\.163\.com/#/song\?id=(\d+)',
            r'music\.163\.com/m/song\?id=(\d+)',
            r'y\.music\.163\.com/m/song\?id=(\d+)',
            r'music\.163\.com/(?:#/)?(?:m/)?song/(\d+)(?=$|[/?#&\s"\'<>])',
            r'music\.163\.com/song/media/outer/url\?id=(\d+)',
            r'api\.paugram\.com/netease/\?id=(\d+)',
        ]
        # 分享短链接（需要异步解析）
        self.short_link_patterns = [
            r'(?<![\w.-])(?:www\.)?163cn\.tv/[A-Za-z0-9]+',
            r'(?<![\w.-])(?:www\.)?163cn\.link/[A-Za-z0-9]+',
        ]
        # 直接音频URL（不包含歌曲ID，降级处理）
        self.direct_audio_patterns = [
            r'[a-z0-9]+\.music\.126\.net/.+\.(mp3|flac|m4a|aac)',
            r'music\.126\.net/.+\.(mp3|flac|m4a|aac)',
        ]
        # 嵌入播放器（type=2）由 api_client.is_outchain_song_url 单独判断

        self.url_patterns = self.song_url_patterns + self.short_link_patterns + self.direct_audio_patterns
        self.compiled_patterns = [re.compile(pattern, re.IGNORECASE) for pattern in self.url_patterns]
        self._compiled_direct_patterns = [re.compile(pattern, re.IGNORECASE) for pattern in self.direct_audio_patterns]
        self._compiled_id_and_short_patterns = [
            re.compile(pattern, re.IGNORECASE) for pattern in self.song_url_patterns + self.short_link_patterns
        ]

        # 下载超时：无总时长限制（无损文件较大），只限制连接与单次读取
        self.download_timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=30)
        self.timeout = self.download_timeout  # 兼容旧属性名

        self.logger.debug("网易云音乐提供者初始化完成")

    # ------------------------------------------------------------------
    # URL 识别与规范化
    # ------------------------------------------------------------------

    def is_supported_url(self, url: str) -> bool:
        """
        检查URL是否为支持的网易云音乐链接

        Args:
            url: 要检查的URL

        Returns:
            如果支持则返回True
        """
        if not url:
            return False

        for pattern in self._compiled_id_and_short_patterns:
            if pattern.search(url):
                return True
        if self._is_direct_audio_url(url):
            return True

        # 嵌入播放器（仅 type=2 单曲）以及其他能解析出歌曲ID的官方链接
        if self.api_client.is_outchain_song_url(url):
            return True
        return self.api_client.parse_song_id(url) is not None

    def normalize_url(self, url: str) -> str:
        """
        规范化URL（同步、无网络IO）

        能同步提取歌曲ID时返回 https://music.163.com/song?id={id}；
        否则（短链接、CDN直链）原样返回。
        """
        song_id = self.api_client.parse_song_id(url)
        if song_id:
            return canonical_song_url(song_id)
        return url

    def cache_file_prefixes(self, url: str) -> List[str]:
        """缓存文件名前缀：歌曲为 netease_{id}_，CDN 直链为 netease_direct_{md5}"""
        song_id = self.api_client.parse_song_id(url)
        if song_id:
            return [f"netease_{song_id}_"]
        if is_netease_cdn_audio_url(url):
            return [os.path.basename(self._direct_file_path(url))]
        return []

    def _direct_file_path(self, url: str) -> str:
        """CDN 直链（降级模式）的本地缓存路径"""
        url_key = hashlib.md5(url.split('?', 1)[0].encode('utf-8')).hexdigest()[:16]
        return os.path.join(self.temp_dir, f"netease_direct_{url_key}.mp3")

    def _extract_song_id(self, url: str) -> Optional[str]:
        """
        从URL中同步提取歌曲ID（短链接返回 None）

        Args:
            url: 网易云音乐URL

        Returns:
            歌曲ID，提取失败时返回None
        """
        return self.api_client.extract_song_id_from_url(url)

    async def resolve_song_id(self, url: str) -> Optional[str]:
        """
        解析歌曲ID（短链接会发起网络请求）

        Returns:
            歌曲ID；CDN直链等无ID的URL返回 None

        Raises:
            ProviderError: 短链接解析失败
        """
        return await self.api_client.resolve_song_id(url)

    def _is_direct_audio_url(self, url: str) -> bool:
        """
        检查是否为直接音频URL（music.126.net CDN 链接）

        Args:
            url: 要检查的URL

        Returns:
            如果是直接音频URL则返回True
        """
        return is_netease_cdn_audio_url(url)

    # ------------------------------------------------------------------
    # 入队：信息提取 + 可播放性检查
    # ------------------------------------------------------------------

    async def _extract_audio_info_impl(self, url: str) -> Optional[AudioInfo]:
        """
        从网易云音乐URL提取音频信息，并在入队时检查可播放性

        流程：解析歌曲ID（短链接异步解析）→ 并发获取元数据与播放链接；
        无法播放时抛出 ProviderError（附带原因）。

        Args:
            url: 网易云音乐URL

        Returns:
            音频信息（url 为规范化URL）

        Raises:
            ProviderError: 链接无法识别、短链接解析失败、元数据获取失败或歌曲无法播放
        """
        self.logger.debug(f"开始提取网易云音频信息: {url}")

        # 1. 解析歌曲ID
        song_id = await self.resolve_song_id(url)
        if not song_id:
            # 无法提取ID的直链：降级处理，信息不完整且过期后无法重播
            if self._is_direct_audio_url(url):
                await self._probe_direct_audio(url)
                return await self._extract_audio_info_from_direct_url(url)
            raise ProviderError(MSG_UNRECOGNIZED_URL, ErrorKind.CONTENT, detail=f"无法从URL中提取 song_id: {url}")

        # 2. 获取歌曲元数据，同时检查可播放性（两者互不依赖，并发以减少入队等待）
        #    本地已有缓存文件时无需检查：播放时直接使用缓存（会员失效等情况下仍可播放）
        cached_file = self._find_cached_file(song_id)
        if cached_file:
            metadata = await self.api_client.get_song_metadata(song_id)
            playback_url, reason, kind = cached_file, None, None
        else:
            metadata, (playback_url, reason, kind) = await asyncio.gather(
                self.api_client.get_song_metadata(song_id),
                self.api_client.fetch_playback_url_detailed(song_id),
            )
        if not metadata:
            raise ProviderError(MSG_METADATA_FAILED, ErrorKind.UNKNOWN, detail=f"无法获取歌曲元数据: {song_id}")

        # 3. 不可播放时给出原因
        if not playback_url:
            raise ProviderError(
                reason or MSG_METADATA_FAILED,
                kind or ErrorKind.UNKNOWN,
                detail=f"歌曲不可播放: {song_id} ({metadata.get('title')})"
            )

        # 4. 构建规范化URL（存储包含ID的永久URL，而不是临时播放链接）
        canonical_url = canonical_song_url(song_id)
        audio_info = AudioInfo(
            title=metadata['title'],
            uploader=metadata['artist'],
            duration=metadata['duration'],
            url=canonical_url,
            thumbnail_url=metadata.get('cover_url'),
            file_format='mp3'
        )

        self.logger.debug(f"提取信息成功，规范化URL: {canonical_url}")
        return audio_info

    async def resolve_playable_url(self, canonical_url: str) -> Optional[str]:
        """
        将规范化的URL解析为当前可播放的音频直链

        Args:
            canonical_url: 规范化URL（如 https://music.163.com/song?id=123456）

        Returns:
            可播放的音频直链，解析失败时返回None
        """
        try:
            song_id = await self.resolve_song_id(canonical_url)
        except ProviderError as e:
            self.logger.error(f"无法解析歌曲ID: {canonical_url} ({e.detail or e.user_message})")
            return None
        except Exception as e:
            self.logger.error(f"解析可播放URL时出错: {e}", exc_info=True)
            return None

        if not song_id:
            if self._is_direct_audio_url(canonical_url):
                self.logger.debug(f"CDN直链（降级模式）直接作为播放链接: {canonical_url}")
                return canonical_url
            self.logger.error(f"无法从规范化URL中解析song_id: {canonical_url}")
            return None

        self.logger.debug(f"开始为 song_id={song_id} 解析可播放链接...")
        playback_url, reason, _ = await self.api_client.fetch_playback_url_detailed(song_id)
        if playback_url:
            self.logger.debug(f"成功解析可播放链接: {song_id}")
            return playback_url

        self.logger.error(f"无法解析可播放链接: {song_id} ({reason})")
        return None

    async def _extract_audio_info_from_direct_url(self, url: str) -> Optional[AudioInfo]:
        """
        从直接音频URL提取音频信息（降级处理）

        这种情况下无法获取歌曲ID，信息会不完整且无法重播

        Args:
            url: 直接音频URL

        Returns:
            音频信息，失败时返回None
        """
        try:
            self.logger.warning(f"处理直接音频URL（降级模式）: {url}")

            # 从文件路径提取基本信息
            parsed = urlparse(url)
            path_parts = parsed.path.split('/')
            filename = path_parts[-1] if path_parts else "unknown"
            title = os.path.splitext(filename)[0]

            # 如果标题是哈希值或无意义字符串，使用默认值
            if len(title) > 32 or not any(c.isalpha() for c in title):
                title = "网易云音乐会员音频"

            # 创建音频信息对象（注意：这里直接使用原始URL，因为无法生成规范化URL）
            audio_info = AudioInfo(
                title=title,
                uploader="网易云音乐",
                duration=0,  # 无法获取准确时长
                url=url,  # 直接使用原始URL
                thumbnail_url=None,
                file_format='mp3'
            )

            self.logger.debug(f"从直接URL提取音频信息成功（降级模式）: {title}")
            return audio_info

        except Exception as e:
            self.logger.error(f"从直接URL提取音频信息失败: {e}")
            return None

    # ------------------------------------------------------------------
    # 下载
    # ------------------------------------------------------------------

    async def _download_audio_impl(
        self,
        url: str,
        progress_callback: Optional[ProgressCallback] = None
    ) -> Tuple[bool, Optional[AudioInfo], Optional[str]]:
        """
        下载网易云音乐音频文件

        1. 先查本地缓存（netease_{id}_*.mp3），命中则不发起任何网络请求
        2. 未命中：获取元数据与播放链接（各一次）→ 下载到 .part → 原子替换

        Args:
            url: 网易云音乐URL（通常为规范化URL）
            progress_callback: 进度回调

        Returns:
            (成功标志, 音频信息, 错误消息)

        Raises:
            ProviderError: 链接无法识别、歌曲不可播放或下载失败
        """
        progress_tracker = progress_callback

        # 1. 解析歌曲ID（同步优先；短链接才需要网络）
        song_id = self._extract_song_id(url)
        if not song_id and self.api_client.is_short_link(url):
            song_id = await self.resolve_song_id(url)

        if not song_id:
            if self._is_direct_audio_url(url):
                return await self._download_direct_audio(url, progress_tracker)
            raise ProviderError(MSG_UNRECOGNIZED_URL, ErrorKind.CONTENT, detail=f"无法从URL中提取 song_id: {url}")

        # 2. 本地缓存
        cached_path = self._find_cached_file(song_id)
        if cached_path:
            self.logger.debug(f"使用已缓存的网易云音频: {cached_path}")
            audio_info = self._build_cached_audio_info(song_id, cached_path)
            await self._report_progress(progress_tracker, ProgressStatus.COMPLETED, 100.0, "使用已缓存的音频文件")
            return True, audio_info, None

        # 3. 获取元数据与播放链接（并发，各一次）
        await self._report_progress(progress_tracker, ProgressStatus.IN_PROGRESS, 0.0, "正在获取歌曲信息...")
        metadata, (playback_url, reason, kind) = await asyncio.gather(
            self._get_metadata_for_download(song_id),
            self.api_client.fetch_playback_url_detailed(song_id),
        )
        if not playback_url:
            raise ProviderError(
                reason or MSG_DOWNLOAD_NETWORK,
                kind or ErrorKind.UNKNOWN,
                detail=f"下载时无法获取播放链接: {song_id}"
            )

        title = (metadata or {}).get('title') or f"网易云音乐 {song_id}"
        file_path = self._build_cache_path(song_id, title)

        await self._report_progress(progress_tracker, ProgressStatus.IN_PROGRESS, 30.0, "开始下载音频文件...")

        # 4. 下载
        await self._download_file(playback_url, file_path, progress_tracker)

        audio_info = AudioInfo(
            title=title,
            uploader=(metadata or {}).get('artist') or "网易云音乐",
            duration=(metadata or {}).get('duration') or 0,
            url=canonical_song_url(song_id),
            thumbnail_url=(metadata or {}).get('cover_url'),
            file_path=file_path,
            file_size=os.path.getsize(file_path),
            file_format='mp3'
        )

        await self._report_progress(progress_tracker, ProgressStatus.COMPLETED, 100.0, "下载完成")
        return True, audio_info, None

    async def _get_metadata_for_download(self, song_id: str) -> Optional[Dict[str, Any]]:
        """下载时获取元数据；失败不影响下载（只影响标题/文件名）"""
        try:
            metadata = await self.api_client.get_song_metadata(song_id)
        except Exception as e:
            self.logger.warning(f"下载时获取歌曲元数据出错: {song_id}: {e}")
            return None
        if not metadata:
            self.logger.warning(f"下载时无法获取歌曲元数据，使用默认标题: {song_id}")
        return metadata

    async def _probe_direct_audio(self, url: str) -> None:
        """
        入队时探测 CDN 直链是否仍然有效（这类链接带时效签名，历史记录里的大多已过期）

        Raises:
            ProviderError: 链接已过期或无法访问
        """
        headers = {
            'User-Agent': BROWSER_USER_AGENT,
            'Range': 'bytes=0-0',
            'Accept-Encoding': 'identity',
            'Referer': NETEASE_REFERER,
        }
        request_url, request_headers = self.api_client.proxy_manager.process_url_and_headers(url, headers)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                async with session.get(request_url, headers=request_headers, allow_redirects=False) as response:
                    content_type = response.headers.get('Content-Type', '').lower()
                    if response.status in (200, 206) and is_audio_content_type(content_type):
                        return
                    raise ProviderError(
                        MSG_DIRECT_LINK_EXPIRED,
                        ErrorKind.CONTENT,
                        detail=f"直链探测失败: HTTP {response.status}, {content_type}"
                    )
        except ProviderError:
            raise
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            raise ProviderError(MSG_DOWNLOAD_NETWORK, ErrorKind.NETWORK, detail=f"直链探测出错: {e!r}")

    async def _download_direct_audio(
        self,
        url: str,
        progress_tracker: Optional[ProgressCallback] = None
    ) -> Tuple[bool, Optional[AudioInfo], Optional[str]]:
        """下载无法提取ID的 CDN 直链（降级模式）"""
        file_path = self._direct_file_path(url)

        audio_info = await self._extract_audio_info_from_direct_url(url)
        if not audio_info:
            raise ProviderError(MSG_UNRECOGNIZED_URL, ErrorKind.CONTENT, detail=f"无法解析直链: {url}")

        if not self._is_usable_file(file_path):
            await self._report_progress(progress_tracker, ProgressStatus.IN_PROGRESS, 30.0, "开始下载音频文件...")
            await self._download_file(url, file_path, progress_tracker, direct_link=True)
        else:
            self.logger.debug(f"使用已缓存的网易云直链音频: {file_path}")

        audio_info.file_path = file_path
        audio_info.file_size = os.path.getsize(file_path)

        await self._report_progress(progress_tracker, ProgressStatus.COMPLETED, 100.0, "下载完成")
        return True, audio_info, None

    # ------------------------------------------------------------------
    # 缓存
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_title(title: str) -> str:
        """文件名中使用的安全标题（与旧版缓存文件命名一致）"""
        return re.sub(r'[^\w\s-]', '', title or '')[:50]

    def _build_cache_path(self, song_id: str, title: str) -> str:
        """缓存文件路径：netease_{id}_{safe_title}.mp3"""
        return os.path.join(self.temp_dir, f"netease_{song_id}_{self._safe_title(title)}.mp3")

    @staticmethod
    def _is_usable_file(path: str) -> bool:
        try:
            return os.path.isfile(path) and os.path.getsize(path) > 0
        except OSError:
            return False

    def _find_cached_file(self, song_id: str) -> Optional[str]:
        """
        查找已下载的缓存文件（netease_{id}_*.mp3，忽略 *.part 和空文件）

        不发起任何网络请求。
        """
        if not song_id or not str(song_id).isdigit():
            return None

        pattern = os.path.join(glob.escape(self.temp_dir), f"netease_{song_id}_*.mp3")
        candidates = []
        for path in glob.glob(pattern):
            try:
                if os.path.isfile(path) and os.path.getsize(path) > 0:
                    candidates.append((os.path.getmtime(path), path))
            except OSError:
                continue

        if not candidates:
            return None
        return max(candidates)[1]

    def _build_cached_audio_info(self, song_id: str, file_path: str) -> AudioInfo:
        """根据缓存文件构建最小 AudioInfo（标题取自文件名）"""
        filename = os.path.basename(file_path)
        prefix = f"netease_{song_id}_"
        title = filename[len(prefix):] if filename.startswith(prefix) else filename
        if title.lower().endswith('.mp3'):
            title = title[:-4]
        title = title.strip() or f"网易云音乐 {song_id}"

        try:
            file_size = os.path.getsize(file_path)
        except OSError:
            file_size = None

        return AudioInfo(
            title=title,
            uploader="网易云音乐",
            duration=0,
            url=canonical_song_url(song_id),
            file_path=file_path,
            file_size=file_size,
            file_format='mp3'
        )

    # ------------------------------------------------------------------
    # 底层下载
    # ------------------------------------------------------------------

    async def _report_progress(
        self,
        progress_tracker: Optional[ProgressCallback],
        status: ProgressStatus,
        percentage: float,
        message: str,
        **kwargs
    ) -> None:
        """发送进度更新（回调出错不影响下载）"""
        if not progress_tracker:
            return
        try:
            await progress_tracker(ProgressInfo(
                operation="netease_download",
                status=status,
                percentage=percentage,
                message=message,
                **kwargs
            ))
        except Exception as e:
            self.logger.debug(f"进度回调出错: {e}")

    def _http_status_error(self, status: int, direct_link: bool) -> ProviderError:
        """把下载请求的 HTTP 状态码映射为 ProviderError"""
        detail = f"下载请求失败，HTTP {status}"
        if status in (403, 404, 410):
            if direct_link:
                return ProviderError(MSG_DIRECT_LINK_EXPIRED, ErrorKind.CONTENT, detail=detail)
            return ProviderError(MSG_DOWNLOAD_REJECTED, ErrorKind.ENVIRONMENT, detail=detail)
        if status == 429 or status >= 500:
            return ProviderError(MSG_DOWNLOAD_SERVER_ERROR, ErrorKind.NETWORK, detail=detail)
        return ProviderError(f"网易云音频下载失败（HTTP {status}）", ErrorKind.UNKNOWN, detail=detail)

    async def _download_file(
        self,
        url: str,
        file_path: str,
        progress_tracker: Optional[ProgressCallback] = None,
        direct_link: bool = False
    ) -> bool:
        """
        下载文件到指定路径

        先写入 <path>.<随机>.part，完成后 os.replace 到目标路径，
        避免中断的下载被当作缓存命中。

        Args:
            url: 下载URL（实时解析的可播放直链，或降级模式的CDN直链）
            file_path: 保存路径
            progress_tracker: 进度跟踪器
            direct_link: 是否为用户提供的CDN直链（403/404 表示已过期）

        Returns:
            True（失败时抛出 ProviderError）

        Raises:
            ProviderError: 下载失败
        """
        directory = os.path.dirname(file_path)
        if directory:
            os.makedirs(directory, exist_ok=True)

        headers = {
            'User-Agent': BROWSER_USER_AGENT,
            'Accept': 'audio/mpeg, audio/*, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Accept-Encoding': 'identity',
            'Referer': NETEASE_REFERER,
        }
        download_url, proxy_headers = self.api_client.proxy_manager.process_url_and_headers(url, headers)

        part_path = f"{file_path}.{uuid.uuid4().hex[:8]}.part"
        self.logger.debug(f"开始下载NetEase音频: {download_url}")

        try:
            async with aiohttp.ClientSession(timeout=self.download_timeout) as session:
                # 用户提供的直链不跟随重定向，避免被引导到其他主机
                async with session.get(download_url, headers=proxy_headers, allow_redirects=not direct_link) as response:
                    if response.status not in (200, 206):
                        self.logger.debug(f"响应头: {dict(response.headers)}")
                        raise self._http_status_error(response.status, direct_link)

                    content_type = response.headers.get('Content-Type', '').lower()
                    self.logger.debug(f"响应内容类型: {content_type}")

                    if not is_audio_content_type(content_type):
                        try:
                            preview = (await response.content.read(300)).decode('utf-8', 'replace')
                        except Exception:
                            preview = ''
                        raise ProviderError(
                            MSG_DOWNLOAD_NOT_AUDIO,
                            ErrorKind.ENVIRONMENT,
                            detail=f"响应不是音频内容，内容类型: {content_type}，内容: {preview[:200]}"
                        )

                    try:
                        total_size = int(response.headers.get('Content-Length') or 0)
                    except ValueError:
                        total_size = 0
                    downloaded = 0
                    last_reported = -1

                    self.logger.debug(f"开始下载音频文件，大小: {total_size} 字节")

                    with open(part_path, 'wb') as f:
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            f.write(chunk)
                            downloaded += len(chunk)

                            if progress_tracker and total_size > 0:
                                percent = int(downloaded * 100 / total_size)
                                if percent != last_reported:
                                    last_reported = percent
                                    progress = 30.0 + (downloaded / total_size) * 60.0
                                    await self._report_progress(
                                        progress_tracker,
                                        ProgressStatus.IN_PROGRESS,
                                        min(progress, 90.0),
                                        f"下载中... {downloaded}/{total_size} 字节",
                                        current_size=downloaded,
                                        total_size=total_size,
                                    )

            if downloaded <= 0:
                raise ProviderError(MSG_DOWNLOAD_EMPTY, ErrorKind.UNKNOWN, detail=f"下载的文件为空: {download_url}")
            if total_size and downloaded < total_size:
                raise ProviderError(
                    MSG_DOWNLOAD_INCOMPLETE, ErrorKind.NETWORK,
                    detail=f"下载不完整: {downloaded}/{total_size} 字节"
                )

            os.replace(part_path, file_path)
            self.logger.debug(f"NetEase音频文件下载完成: {file_path}, 大小: {downloaded} 字节")
            return True

        except ProviderError:
            raise
        except asyncio.TimeoutError as e:
            raise ProviderError(MSG_DOWNLOAD_TIMEOUT, ErrorKind.NETWORK, detail=f"下载超时: {e!r}")
        except aiohttp.ClientError as e:
            raise ProviderError(MSG_DOWNLOAD_NETWORK, ErrorKind.NETWORK, detail=f"下载网络错误: {e!r}")
        except OSError as e:
            raise ProviderError(MSG_DOWNLOAD_SAVE_FAILED, ErrorKind.ENVIRONMENT, detail=f"写入文件失败: {e!r}")
        finally:
            # 清理未完成的临时文件（成功时已被 os.replace 移走）
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except OSError:
                    pass

    async def is_member_required(self, url: str) -> bool:
        """
        检查歌曲是否需要会员权限

        Args:
            url: 歌曲URL

        Returns:
            如果需要会员权限则返回True
        """
        try:
            song_id = self._extract_song_id(url)
            if not song_id:
                return False

            return await self.api_client.is_song_available_for_member(song_id)
        except Exception as e:
            self.logger.warning(f"检查会员权限时出错: {e}")
            return False
