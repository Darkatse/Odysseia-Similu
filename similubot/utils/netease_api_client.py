"""
网易云音乐 API 客户端 - 封装所有对网易云API的直接请求

负责处理网易云音乐的所有API调用，包括：
- 歌曲元数据获取
- 歌曲ID解析（含 163cn.tv / 163cn.link 分享短链接）
- 播放链接获取（会员直链 → 经代理的外链重定向）
- 代理和会员认证处理

播放链接获取顺序：
1. 会员认证启用且 Cookie 有效时，使用 EAPI 会员直链
2. 通过反向代理请求 outer 外链（不跟随重定向），仅当重定向到 music.126.net
   的 CDN 音频地址（而不是 /404）时视为可播放
3. paugram 接口只作为元数据来源，永远不会作为播放链接返回
"""

import asyncio
import logging
import re
from typing import Optional, Dict, Any, Tuple
from urllib.parse import urlparse, parse_qs, urljoin

import aiohttp

from similubot.utils.netease_search import get_song_details, search_songs
from similubot.utils.netease_proxy import get_proxy_manager
from similubot.utils.netease_member import get_member_auth
from similubot.utils.config_manager import ConfigManager


# 浏览器 UA（与其他提供者保持一致）
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
)
NETEASE_REFERER = "https://music.163.com/"

# outer 外链（经代理请求时，免费歌曲会 302 到 music.126.net 的 CDN 地址）
OUTER_URL_TEMPLATE = "https://music.163.com/song/media/outer/url?id={song_id}.mp3"

AUDIO_CONTENT_TYPES = ("audio/", "application/octet-stream", "binary/octet-stream")
REDIRECT_STATUSES = (301, 302, 303, 307, 308)

# 短链接最多跟随的跳转次数
SHORT_LINK_MAX_HOPS = 3

# 面向用户的原因说明
MSG_MEMBER_COOKIE_EXPIRED = "网易云会员 Cookie 已失效，且该歌曲无法免费播放"
MSG_MEMBER_OR_NO_COPYRIGHT = "该歌曲需要网易云会员或暂无版权"
MSG_PLAYBACK_NETWORK_ERROR = "暂时无法连接网易云音乐，请稍后再试"
MSG_PLAYBACK_UNKNOWN_ERROR = "获取网易云播放链接时出错，请稍后再试"
MSG_SHORT_LINK_FAILED = "无法解析网易云短链接"
MSG_SHORT_LINK_NOT_SONG = "该网易云分享链接不是单曲（可能是歌单、专辑或其他内容）"

# 网易云官方主机（用于通用 id 查询参数回退解析）
_SONG_PAGE_HOSTS = ("music.163.com", "y.music.163.com")
_SHORT_LINK_HOSTS = ("163cn.tv", "163cn.link")

# 包含歌曲ID的URL模式（re.search，容忍前后多余文本）
_SONG_ID_PATTERNS = [
    # music.163.com/song?id=N、/#/song?id=N、/m/song?id=N、y.music.163.com/m/song?id=N
    re.compile(r"music\.163\.com/(?:#/)?(?:m/)?song\?id=(\d+)", re.IGNORECASE),
    # 路径形式：music.163.com/song/N（可带结尾斜杠或查询参数）
    re.compile(r"music\.163\.com/(?:#/)?(?:m/)?song/(\d+)(?=$|[/?#&\s\"'<>])", re.IGNORECASE),
    # outer 外链
    re.compile(r"music\.163\.com/song/media/outer/url\?id=(\d+)", re.IGNORECASE),
    # 旧版入队URL（paugram 元数据接口）
    re.compile(r"api\.paugram\.com/netease/?\?id=(\d+)", re.IGNORECASE),
]

# 官方嵌入播放器：music.163.com/outchain/player?type=2&id=N（type=2 才是单曲）
_OUTCHAIN_PATTERN = re.compile(
    r"music\.163\.com/(?:#/)?outchain/player\?([^\s\"'<>]*)", re.IGNORECASE
)

# 分享短链接：163cn.tv/<code>、163cn.link/<code>
_SHORT_LINK_PATTERN = re.compile(
    r"(?<![\w.-])(?:www\.)?163cn\.(?:tv|link)/[A-Za-z0-9]+", re.IGNORECASE
)

# 通用回退解析时允许的歌曲页面路径
_SONG_PATH_PATTERN = re.compile(r"^/(?:m/)?song/?$", re.IGNORECASE)

# 明确不是单曲的网易云页面路径（短链接跳转到这些页面时直接判定失败）
_NON_SONG_PATH_PATTERN = re.compile(
    r"/(?:playlist|album|artist|user|dj|djradio|program|mv|video|event|radio)\b",
    re.IGNORECASE,
)


def is_audio_content_type(content_type: Optional[str]) -> bool:
    """判断 Content-Type 是否为音频内容"""
    if not content_type:
        return False
    lowered = content_type.lower()
    return any(audio_type in lowered for audio_type in AUDIO_CONTENT_TYPES)


def build_outer_url(song_id: str) -> str:
    """构建 outer 外链（未经代理处理）"""
    return OUTER_URL_TEMPLATE.format(song_id=song_id)


def _host_of(url: str) -> str:
    """获取URL的小写主机名（无端口），失败时返回空字符串"""
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _host_matches(host: str, domain: str) -> bool:
    """主机名等于域名或为其子域名"""
    return host == domain or host.endswith("." + domain)


class NetEaseApiClient:
    """
    网易云音乐 API 客户端

    封装所有对网易云音乐API的直接调用，处理代理、会员认证等复杂逻辑。
    提供统一的接口供 NetEaseProvider 使用。
    """

    def __init__(self, config: Optional[ConfigManager] = None):
        """
        初始化网易云音乐 API 客户端

        Args:
            config: 配置管理器实例，用于反向代理和会员认证配置
        """
        self.config = config
        self.logger = logging.getLogger("similubot.utils.netease_api_client")

        # 初始化代理管理器
        self.proxy_manager = get_proxy_manager(config)

        # 初始化会员认证管理器
        self.member_auth = get_member_auth(config)

        # 外链探测与短链接解析的超时
        self.probe_timeout = aiohttp.ClientTimeout(total=10)
        self.short_link_timeout = aiohttp.ClientTimeout(total=10)

        self.logger.debug("网易云音乐 API 客户端初始化完成")

    async def get_song_metadata(self, song_id: str) -> Optional[Dict[str, Any]]:
        """
        通过歌曲ID获取完整的歌曲元数据

        Args:
            song_id: 歌曲ID

        Returns:
            歌曲元数据字典，包含title、artist、duration等信息
        """
        try:
            self.logger.debug(f"开始获取歌曲元数据: {song_id}")

            # 使用现有的歌曲详情API
            song_details = await get_song_details(song_id)
            if not song_details:
                self.logger.warning(f"无法获取歌曲详情: {song_id}")
                return None

            # 提取基本信息
            title = song_details.get('title', '未知歌曲')
            artist = song_details.get('artist', '未知艺术家')

            # 获取时长信息 - 通过搜索API获取更准确的时长
            duration = await self._get_song_duration(song_id, title, artist)

            # 构建完整的元数据
            metadata = {
                'song_id': song_id,
                'title': title,
                'artist': artist,
                'duration': duration,
                'cover_url': song_details.get('cover_url') or song_details.get('cover'),
                'album': song_details.get('album'),
                'source': 'NetEase'
            }

            self.logger.debug(f"获取歌曲元数据成功: {title} - {artist} (ID: {song_id})")
            return metadata

        except Exception as e:
            self.logger.error(f"获取歌曲元数据失败 (ID: {song_id}): {e}", exc_info=True)
            return None

    # ------------------------------------------------------------------
    # 播放链接获取
    # ------------------------------------------------------------------

    async def fetch_playback_url(self, song_id: str) -> Optional[str]:
        """
        获取歌曲的可播放直链URL（兼容接口）

        Args:
            song_id: 歌曲ID

        Returns:
            可播放的直链URL，获取失败时返回None
        """
        playback_url, _, _ = await self.fetch_playback_url_detailed(song_id)
        return playback_url

    async def fetch_playback_url_detailed(
        self, song_id: str
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        获取歌曲的可播放直链URL，失败时给出面向用户的原因

        顺序：会员直链 → 经代理的 outer 外链重定向。paugram 地址永远不会被返回。

        Args:
            song_id: 歌曲ID

        Returns:
            (播放URL, 失败原因, 错误类别)；成功时后两项为 None，失败时第一项为 None
        """
        from similubot.provider.errors import ErrorKind

        try:
            self.logger.debug(f"开始获取播放链接: {song_id}")

            # 1. 会员直链
            member_enabled = self._is_member_enabled()
            member_valid = False
            if member_enabled:
                member_valid = await self._is_member_status_valid()
                if member_valid:
                    member_url = await self._get_member_url(song_id)
                    if member_url:
                        self.logger.debug(f"使用会员音频URL: {song_id}")
                        return member_url, None, None
                    self.logger.debug(f"会员音频URL获取失败，尝试免费外链: {song_id}")
                else:
                    self.logger.warning(f"网易云会员状态检查失败（Cookie 可能已失效），尝试免费外链: {song_id}")

            # 2. 经代理的 outer 外链
            try:
                outer_url = await self._get_outer_playback_url(song_id)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.logger.warning(f"探测网易云外链时网络错误 (ID: {song_id}): {e!r}")
                return None, MSG_PLAYBACK_NETWORK_ERROR, ErrorKind.NETWORK

            if outer_url:
                self.logger.debug(f"使用外链播放URL: {song_id}")
                return outer_url, None, None

            # 3. 都不可用：给出原因
            if member_enabled and not member_valid:
                self.logger.warning(f"网易云会员 Cookie 失效且歌曲无法免费播放: {song_id}")
                return None, MSG_MEMBER_COOKIE_EXPIRED, ErrorKind.ENVIRONMENT

            self.logger.info(f"网易云歌曲不可播放（需要会员或暂无版权）: {song_id}")
            return None, MSG_MEMBER_OR_NO_COPYRIGHT, ErrorKind.CONTENT

        except Exception as e:
            self.logger.error(f"获取播放链接时出错 (ID: {song_id}): {e}", exc_info=True)
            return None, MSG_PLAYBACK_UNKNOWN_ERROR, ErrorKind.UNKNOWN

    def _is_member_enabled(self) -> bool:
        """会员认证是否启用（出错时视为未启用）"""
        try:
            return bool(self.member_auth.is_enabled())
        except Exception as e:
            self.logger.warning(f"检查会员认证开关时出错: {e}")
            return False

    async def _is_member_status_valid(self) -> bool:
        """检查会员 Cookie 是否有效（结果由 NetEaseMemberAuth 缓存）"""
        try:
            member_info = await self.member_auth.check_member_status()
            return bool(member_info and getattr(member_info, "is_valid", False))
        except Exception as e:
            self.logger.warning(f"检查会员状态时出错: {e}")
            return False

    async def _get_member_url(self, song_id: str) -> Optional[str]:
        """获取会员音频直链，出错时返回 None"""
        try:
            return await self.member_auth.get_member_audio_url(song_id)
        except Exception as e:
            self.logger.warning(f"获取会员音频URL时出错: {e}")
            return None

    async def _get_outer_playback_url(self, song_id: str) -> Optional[str]:
        """
        通过代理请求 outer 外链并判断是否可播放

        - 3xx 且 Location 指向 *.music.126.net（路径不是 /404）→ 返回该 CDN 地址
        - 200 且为音频内容 → 返回经代理处理后的外链
        - 其他情况 → None（需要会员或暂无版权）

        网络错误（aiohttp.ClientError / asyncio.TimeoutError）会向上抛出。
        """
        outer_url = build_outer_url(song_id)
        headers = {
            "User-Agent": BROWSER_USER_AGENT,
            "Referer": NETEASE_REFERER,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        }
        request_url, request_headers = self.proxy_manager.process_url_and_headers(outer_url, headers)

        status, location, content_type = await self._request_outer_url(request_url, request_headers)
        self.logger.debug(f"外链探测结果 (ID: {song_id}): HTTP {status}, Location={location}, Content-Type={content_type}")

        if status in REDIRECT_STATUSES and location:
            target = urljoin(request_url, location)
            if self._is_cdn_audio_location(target):
                return target
            self.logger.info(f"网易云外链不可用 (ID: {song_id})，重定向到: {target}")
            return None

        if status == 200 and is_audio_content_type(content_type):
            return request_url

        self.logger.info(f"网易云外链不可用 (ID: {song_id})：HTTP {status}, Content-Type={content_type}")
        return None

    async def _request_outer_url(
        self, url: str, headers: Dict[str, str]
    ) -> Tuple[int, Optional[str], str]:
        """
        发送外链探测请求（不跟随重定向，不读取响应体）

        Returns:
            (状态码, Location 头, Content-Type)
        """
        async with aiohttp.ClientSession(timeout=self.probe_timeout) as session:
            async with session.get(url, headers=headers, allow_redirects=False) as response:
                return (
                    response.status,
                    response.headers.get("Location"),
                    response.headers.get("Content-Type", ""),
                )

    @staticmethod
    def _is_cdn_audio_location(url: str) -> bool:
        """重定向目标是否为 music.126.net 的 CDN 音频地址（而不是 /404 页面）"""
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        host = (parsed.hostname or "").lower()
        if not _host_matches(host, "music.126.net"):
            return False
        path = parsed.path.rstrip("/")
        return bool(path) and path != "/404"

    # ------------------------------------------------------------------
    # 其他 API
    # ------------------------------------------------------------------

    async def _get_song_duration(self, song_id: str, title: str, artist: str) -> int:
        """
        获取歌曲时长信息

        由于歌曲详情API不包含时长信息，需要通过搜索API获取

        Args:
            song_id: 歌曲ID
            title: 歌曲标题
            artist: 艺术家名称

        Returns:
            歌曲时长（秒），获取失败时返回0
        """
        try:
            # 构建搜索查询，优先使用标题+艺术家
            if artist and artist != '未知艺术家':
                query = f"{title} {artist}"
            else:
                query = title

            self.logger.debug(f"搜索歌曲时长: {query}")

            # 搜索歌曲
            search_results = await search_songs(query, limit=10)

            if not search_results:
                self.logger.warning(f"搜索无结果，无法获取时长: {query}")
                return 0

            # 查找匹配的歌曲ID
            for result in search_results:
                if result.song_id == song_id:
                    self.logger.debug(f"找到匹配歌曲，时长: {result.duration}秒")
                    return result.duration

            # 如果没有找到完全匹配的ID，使用第一个结果的时长作为估计
            # 这种情况可能发生在搜索结果中有相同歌曲的不同版本时
            first_result = search_results[0]
            if (first_result.title.lower() == title.lower() or
                title.lower() in first_result.title.lower() or
                first_result.title.lower() in title.lower()):
                self.logger.debug(f"使用相似歌曲的时长估计: {first_result.duration}秒")
                return first_result.duration

            self.logger.warning(f"未找到匹配的歌曲ID {song_id}，无法获取准确时长")
            return 0

        except Exception as e:
            self.logger.error(f"获取歌曲时长时出错: {e}", exc_info=True)
            return 0

    async def is_song_available_for_member(self, song_id: str) -> bool:
        """
        检查歌曲是否对会员可用

        Args:
            song_id: 歌曲ID

        Returns:
            如果对会员可用则返回True
        """
        if not self.member_auth.is_enabled():
            return False

        try:
            return await self.member_auth.is_song_available_for_member(song_id)
        except Exception as e:
            self.logger.warning(f"检查会员权限时出错: {e}")
            return False

    # ------------------------------------------------------------------
    # 歌曲ID解析
    # ------------------------------------------------------------------

    def extract_song_id_from_url(self, url: str) -> Optional[str]:
        """
        从各种网易云音乐URL中提取歌曲ID（同步、无网络IO）

        支持：
        - music.163.com/song?id=N、/#/song?id=N、/m/song?id=N、y.music.163.com/m/song?id=N
        - music.163.com/song/N（路径形式）
        - music.163.com/outchain/player?type=2&id=N（仅 type=2 单曲）
        - music.163.com/song/media/outer/url?id=N.mp3
        - api.paugram.com/netease/?id=N（旧版入队URL）
        - music.163.com / y.music.163.com 歌曲页面上任意位置的 id 查询参数

        分享短链接（163cn.tv / 163cn.link）需要网络解析，这里返回 None，
        请使用 resolve_song_id()。

        Args:
            url: 网易云音乐URL

        Returns:
            歌曲ID，提取失败时返回None
        """
        song_id = self.parse_song_id(url)
        if song_id:
            self.logger.debug(f"从URL提取歌曲ID: {song_id}")
        elif url and self.is_short_link(url):
            self.logger.debug(f"分享短链接需要异步解析: {url}")
        else:
            self.logger.debug(f"无法从URL提取歌曲ID: {url}")
        return song_id

    def parse_song_id(self, url: str) -> Optional[str]:
        """
        extract_song_id_from_url 的静默版本（不记录日志），供URL识别使用
        """
        if not url:
            return None

        try:
            # 嵌入播放器：只有 type=2 是单曲，其余类型（歌单/专辑等）一律不当作歌曲ID
            outchain_match = _OUTCHAIN_PATTERN.search(url)
            if outchain_match:
                return self._parse_outchain_query(outchain_match.group(1))

            for pattern in _SONG_ID_PATTERNS:
                match = pattern.search(url)
                if match:
                    return match.group(1)

            return self._parse_song_id_from_query(url)

        except Exception as e:
            self.logger.error(f"提取歌曲ID时出错: {e}")
            return None

    def is_outchain_song_url(self, url: str) -> bool:
        """是否为单曲（type=2）的官方嵌入播放器链接"""
        if not url:
            return False
        match = _OUTCHAIN_PATTERN.search(url)
        return bool(match and self._parse_outchain_query(match.group(1)))

    @staticmethod
    def _parse_outchain_query(query: str) -> Optional[str]:
        """解析嵌入播放器的查询参数，仅 type=2 时返回歌曲ID"""
        params = parse_qs(query.replace("&amp;", "&"))
        if params.get("type", [""])[0] != "2":
            return None
        song_id = params.get("id", [""])[0]
        return song_id if song_id.isdigit() else None

    @staticmethod
    def _parse_song_id_from_query(url: str) -> Optional[str]:
        """
        通用回退：仅对 music.163.com / y.music.163.com 的歌曲页面
        （含 #/ 片段形式）读取 id 查询参数
        """
        candidate = url.strip()
        if candidate.startswith("//"):
            candidate = "https:" + candidate
        elif "://" not in candidate:
            candidate = "https://" + candidate

        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
        if host not in _SONG_PAGE_HOSTS:
            return None

        locations = [(parsed.path, parsed.query)]
        if parsed.fragment:
            fragment = urlparse(parsed.fragment)
            locations.append((fragment.path, fragment.query))

        for path, query in locations:
            if not query or not _SONG_PATH_PATTERN.match(path or ""):
                continue
            song_id = parse_qs(query).get("id", [""])[0]
            if song_id.isdigit():
                return song_id

        return None

    @staticmethod
    def is_short_link(url: str) -> bool:
        """是否为网易云分享短链接（163cn.tv / 163cn.link）"""
        return bool(url and _SHORT_LINK_PATTERN.search(url))

    @staticmethod
    def _extract_short_link(url: str) -> Optional[str]:
        """从文本中取出干净的短链接URL"""
        match = _SHORT_LINK_PATTERN.search(url or "")
        if not match:
            return None
        return "https://" + match.group(0)

    async def resolve_song_id(self, url: str) -> Optional[str]:
        """
        解析歌曲ID（短链接需要网络请求）

        Args:
            url: 网易云音乐URL

        Returns:
            歌曲ID；无法从非短链接URL中得到ID时返回 None（例如CDN直链）

        Raises:
            ProviderError: 短链接解析失败
        """
        song_id = self.extract_song_id_from_url(url)
        if song_id:
            return song_id

        if self.is_short_link(url):
            return await self.resolve_short_link(url)

        return None

    async def resolve_short_link(self, url: str) -> str:
        """
        解析分享短链接为歌曲ID

        依次请求（不自动跟随重定向）并读取 Location，最多跟随 SHORT_LINK_MAX_HOPS 次。

        Raises:
            ProviderError: 网络错误（NETWORK）或无法得到歌曲ID（CONTENT）
        """
        from similubot.provider.errors import ProviderError, ErrorKind

        current = self._extract_short_link(url)
        if not current:
            raise ProviderError(MSG_SHORT_LINK_FAILED, ErrorKind.CONTENT, detail=f"不是短链接: {url}")

        self.logger.debug(f"开始解析网易云短链接: {current}")

        for hop in range(1, SHORT_LINK_MAX_HOPS + 1):
            try:
                location = await self._fetch_redirect_location(current)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                raise ProviderError(
                    MSG_SHORT_LINK_FAILED, ErrorKind.NETWORK, detail=f"请求 {current} 失败: {e!r}"
                )

            if not location:
                raise ProviderError(
                    MSG_SHORT_LINK_FAILED, ErrorKind.CONTENT, detail=f"短链接未返回重定向: {current}"
                )

            target = urljoin(current, location)
            self.logger.debug(f"短链接第 {hop} 次跳转: {current} -> {target}")

            song_id = self.parse_song_id(target)
            if song_id:
                self.logger.debug(f"短链接解析成功: {url} -> 歌曲ID {song_id}")
                return song_id

            if not self._is_followable_redirect(target):
                raise ProviderError(
                    MSG_SHORT_LINK_NOT_SONG, ErrorKind.CONTENT, detail=f"短链接跳转到非单曲页面: {target}"
                )

            current = target

        raise ProviderError(
            MSG_SHORT_LINK_FAILED, ErrorKind.CONTENT,
            detail=f"短链接超过最大跳转次数 ({SHORT_LINK_MAX_HOPS}): {url}"
        )

    @staticmethod
    def _is_followable_redirect(url: str) -> bool:
        """短链接的中间跳转是否值得继续跟随（只跟随网易云自家域名，且不是歌单/专辑等页面）"""
        host = _host_of(url)
        if any(_host_matches(host, domain) for domain in _SHORT_LINK_HOSTS):
            return True
        if not _host_matches(host, "163.com"):
            return False
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        return not _NON_SONG_PATH_PATTERN.search(f"{parsed.path}#{parsed.fragment}")

    async def _fetch_redirect_location(self, url: str) -> Optional[str]:
        """
        请求一次URL（不跟随重定向），返回 Location 头；非重定向响应返回 None

        短链接域名直接请求；网易云自家域名经代理处理。
        """
        headers = {
            "User-Agent": BROWSER_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,*/*",
            "Accept-Encoding": "identity",
        }
        host = _host_of(url)
        if any(_host_matches(host, domain) for domain in _SHORT_LINK_HOSTS):
            request_url, request_headers = url, headers
        else:
            request_url, request_headers = self.proxy_manager.process_url_and_headers(url, headers)

        async with aiohttp.ClientSession(timeout=self.short_link_timeout) as session:
            async with session.get(request_url, headers=request_headers, allow_redirects=False) as response:
                if response.status in REDIRECT_STATUSES:
                    return response.headers.get("Location")
                self.logger.debug(f"短链接请求未返回重定向: {request_url} -> HTTP {response.status}")
                return None
