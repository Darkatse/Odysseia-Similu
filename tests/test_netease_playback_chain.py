"""
网易云播放链路测试

覆盖：
- URL 识别与歌曲ID提取（含短链接、嵌入代码、路径形式、历史URL形式）
- 短链接异步解析（多跳、失败）
- normalize_url
- 播放链接获取顺序：会员直链 → 经代理的 outer 外链；paugram 永不作为播放链接
- outer 外链探测结果判定与失败原因
- 入队时可播放性检查
- 下载：本地缓存命中不发起任何网络请求、.part 临时文件处理、错误映射

所有网络请求均被打桩，不会访问真实网络。
"""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from multidict import CIMultiDict

from similubot.provider.errors import ErrorKind, ProviderError
from similubot.provider.netease_provider import (
    MSG_DIRECT_LINK_EXPIRED,
    MSG_DOWNLOAD_NOT_AUDIO,
    MSG_DOWNLOAD_NETWORK,
    MSG_DOWNLOAD_TIMEOUT,
    MSG_METADATA_FAILED,
    MSG_UNRECOGNIZED_URL,
    NetEaseProvider,
)
from similubot.utils import netease_api_client as api_module
from similubot.utils.netease_api_client import (
    MSG_MEMBER_COOKIE_EXPIRED,
    MSG_MEMBER_OR_NO_COPYRIGHT,
    MSG_PLAYBACK_NETWORK_ERROR,
    MSG_SHORT_LINK_FAILED,
    MSG_SHORT_LINK_NOT_SONG,
)
from similubot.utils.netease_proxy import NetEaseProxyManager
from similubot.utils.netease_search import canonical_song_url


PROXY_HOST = "10.0.0.1:8080"
SONG_ID = "2091609144"
CDN_URL = "http://m801.music.126.net/20261201/abcdef/jd-musicrep/xyz.mp3?vuutv=token"
PROXIED_OUTER_URL = f"http://{PROXY_HOST}/song/media/outer/url?id={SONG_ID}.mp3"

METADATA = {
    "song_id": SONG_ID,
    "title": "测试歌曲",
    "artist": "测试歌手",
    "duration": 215,
    "cover_url": "http://p1.music.126.net/cover.jpg",
    "album": "测试专辑",
    "source": "NetEase",
}


# ----------------------------------------------------------------------
# 构建工具
# ----------------------------------------------------------------------

def make_config() -> MagicMock:
    """与生产环境一致的代理配置：music.163.com / y.music.163.com 走代理，其余直连"""
    config = MagicMock()
    config.is_netease_proxy_enabled.return_value = True
    config.get_netease_domain_mapping.return_value = {
        "music.163.com": PROXY_HOST,
        "y.music.163.com": PROXY_HOST,
        "music.126.net": "music.126.net",
        "api.paugram.com": "api.paugram.com",
    }
    config.get_netease_proxy_domain.return_value = None
    config.should_use_https_for_proxy.return_value = False
    config.should_log_domain_replacement.return_value = False
    config.should_preserve_referer.return_value = True
    config.should_preserve_host.return_value = False
    config.get_netease_proxy_custom_headers.return_value = {}
    config.should_log_proxy_requests.return_value = False
    return config


def make_member_auth(enabled: bool = False, valid: bool = True, member_url=None) -> MagicMock:
    member_auth = MagicMock()
    member_auth.is_enabled.return_value = enabled
    member_auth.check_member_status = AsyncMock(
        return_value=SimpleNamespace(is_valid=True) if valid else None
    )
    member_auth.get_member_audio_url = AsyncMock(return_value=member_url)
    return member_auth


def build_provider(temp_dir: str, member_auth: MagicMock = None) -> NetEaseProvider:
    """构建提供者；打桩全局单例工厂，避免污染其他测试"""
    config = make_config()
    member_auth = member_auth or make_member_auth()
    with patch.object(api_module, "get_proxy_manager", return_value=NetEaseProxyManager(config)), \
            patch.object(api_module, "get_member_auth", return_value=member_auth):
        return NetEaseProvider(temp_dir, config)


@pytest.fixture
def provider(tmp_path):
    return build_provider(str(tmp_path))


@pytest.fixture
def client(provider):
    return provider.api_client


# ----------------------------------------------------------------------
# 伪造的 aiohttp 会话
# ----------------------------------------------------------------------

class FakeContent:
    def __init__(self, chunks, error=None, on_chunk=None):
        self._chunks = list(chunks)
        self._error = error
        self._on_chunk = on_chunk

    async def iter_chunked(self, _size):
        for chunk in self._chunks:
            if self._on_chunk:
                self._on_chunk()
            yield chunk
        if self._error is not None:
            raise self._error

    async def read(self, n=-1):
        data = b"".join(self._chunks)
        return data if n is None or n < 0 else data[:n]


class FakeResponse:
    def __init__(self, status=200, headers=None, chunks=(), error=None, on_chunk=None):
        self.status = status
        self.headers = CIMultiDict(headers or {})
        self.content = FakeContent(chunks, error=error, on_chunk=on_chunk)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSessionFactory:
    """替代 aiohttp.ClientSession：按顺序返回预设响应并记录请求"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.timeouts = []

    def __call__(self, *args, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        return _FakeSession(self)


class _FakeSession:
    def __init__(self, factory):
        self._factory = factory

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self._factory.calls.append((url, kwargs))
        response = self._factory.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def forbid_network():
    """任何 ClientSession 创建都视为测试失败"""
    return patch.object(aiohttp, "ClientSession", MagicMock(side_effect=AssertionError("不应发起网络请求")))


# ----------------------------------------------------------------------
# URL 识别与歌曲ID提取
# ----------------------------------------------------------------------

ID_CASES = [
    ("https://music.163.com/song?id=2091609144", "2091609144"),
    ("http://music.163.com/#/song?id=123456", "123456"),
    ("https://music.163.com/m/song?id=789012", "789012"),
    ("https://y.music.163.com/m/song?id=2091609144&userid=42&uct2=abc", "2091609144"),
    ("https://music.163.com/song/media/outer/url?id=517567145.mp3", "517567145"),
    ("https://api.paugram.com/netease/?id=517567145", "517567145"),
    ("https://music.163.com/song/1234567", "1234567"),
    ("https://music.163.com/song/1234567/", "1234567"),
    ("https://music.163.com/song/1234567?userid=1", "1234567"),
    ("https://music.163.com/song?userid=1&id=555", "555"),
    ("https://music.163.com/#/song?userid=1&id=556", "556"),
    ("https://music.163.com/outchain/player?type=2&id=2741141448&auto=1&height=66", "2741141448"),
    ("//music.163.com/outchain/player?type=2&id=2741141448&auto=1&height=66", "2741141448"),
    ("//music.163.com/outchain/player?type=2&amp;id=2741141448&amp;auto=1", "2741141448"),
    (
        '<iframe frameborder="no" border="0" marginwidth="0" marginheight="0" width=330 height=86 '
        'src="//music.163.com/outchain/player?type=2&id=2741141448&auto=1&height=66"></iframe>',
        "2741141448",
    ),
    (
        "分享测试歌手的单曲《测试歌曲》: https://y.music.163.com/m/song?id=2091609144&uct2=x (来自@网易云音乐)",
        "2091609144",
    ),
]

NO_ID_CASES = [
    "https://music.163.com/outchain/player?type=0&id=24381616&auto=1&height=430",
    "https://music.163.com/outchain/player?type=1&id=34720827&auto=1&height=430",
    "https://music.163.com/outchain/player?id=2741141448&auto=1",
    "https://music.163.com/playlist?id=123",
    "https://music.163.com/#/album?id=123",
    "https://music.163.com/#/artist?id=123",
    "https://example.com/song?id=123",
    "https://www.youtube.com/watch?v=abc&id=123",
    "https://music.163.com.example.com/song?foo=1&id=1",
    "https://163cn.tv/bmgemGyG",
    "https://163cn.link/abc123",
    "https://m801.music.126.net/20240101/abc/jd-musicrep/xyz.mp3",
    "invalid_url",
    "",
]


class TestSongIdExtraction:

    @pytest.mark.parametrize("url,expected", ID_CASES)
    def test_extract_song_id(self, client, url, expected):
        assert client.extract_song_id_from_url(url) == expected

    @pytest.mark.parametrize("url", NO_ID_CASES)
    def test_no_song_id(self, client, url):
        assert client.extract_song_id_from_url(url) is None

    def test_provider_extract_uses_client(self, provider):
        assert provider._extract_song_id("https://music.163.com/song?id=1") == "1"


class TestUrlRecognition:

    @pytest.mark.parametrize("url", [case[0] for case in ID_CASES] + [
        "https://163cn.tv/bmgemGyG",
        "https://163cn.link/abc123",
        "分享测试歌手的单曲《测试歌曲》: https://163cn.tv/bmgemGyG (来自@网易云音乐)",
        "https://m801.music.126.net/20240101/abc/jd-musicrep/xyz.mp3",
        "http://music.126.net/abc/xyz.flac",
    ])
    def test_supported(self, provider, url):
        assert provider.is_supported_url(url)

    @pytest.mark.parametrize("url", [
        "https://music.163.com/outchain/player?type=0&id=24381616&auto=1&height=430",
        "https://music.163.com/outchain/player?type=1&id=34720827&auto=1&height=430",
        "https://music.163.com/playlist?id=123",
        "https://www.youtube.com/watch?v=abc",
        "https://example.com/song",
        "https://x163cn.tv/abc",
        "",
    ])
    def test_unsupported(self, provider, url):
        assert not provider.is_supported_url(url)


class TestNormalizeUrl:

    @pytest.mark.parametrize("url,expected", ID_CASES)
    def test_id_forms_become_canonical(self, provider, url, expected):
        assert provider.normalize_url(url) == f"https://music.163.com/song?id={expected}"

    @pytest.mark.parametrize("url", [
        "https://163cn.tv/bmgemGyG",
        "https://163cn.link/abc123",
        "https://m801.music.126.net/20240101/abc/jd-musicrep/xyz.mp3",
        "https://music.163.com/outchain/player?type=1&id=34720827",
    ])
    def test_others_unchanged(self, provider, url):
        assert provider.normalize_url(url) == url

    def test_normalize_does_no_io(self, provider):
        with forbid_network(), \
                patch.object(provider.api_client, "_fetch_redirect_location", AsyncMock()) as fetch:
            provider.normalize_url("https://163cn.tv/bmgemGyG")
        fetch.assert_not_called()

    def test_canonical_song_url_helper(self):
        assert canonical_song_url("42") == "https://music.163.com/song?id=42"


# ----------------------------------------------------------------------
# 短链接解析
# ----------------------------------------------------------------------

class TestShortLinkResolution:

    @pytest.mark.asyncio
    async def test_single_hop(self, client):
        fetch = AsyncMock(return_value=f"https://y.music.163.com/m/song?id={SONG_ID}&uct2=abc")
        with patch.object(client, "_fetch_redirect_location", fetch):
            assert await client.resolve_song_id("https://163cn.tv/bmgemGyG") == SONG_ID
        fetch.assert_awaited_once_with("https://163cn.tv/bmgemGyG")

    @pytest.mark.asyncio
    async def test_share_text(self, provider):
        fetch = AsyncMock(return_value=f"https://y.music.163.com/m/song?id={SONG_ID}")
        text = "分享测试歌手的单曲《测试歌曲》: https://163cn.tv/bmgemGyG (来自@网易云音乐)"
        with patch.object(provider.api_client, "_fetch_redirect_location", fetch):
            assert await provider.resolve_song_id(text) == SONG_ID
        fetch.assert_awaited_once_with("https://163cn.tv/bmgemGyG")

    @pytest.mark.asyncio
    async def test_163cn_link(self, client):
        fetch = AsyncMock(return_value="https://music.163.com/song?id=77")
        with patch.object(client, "_fetch_redirect_location", fetch):
            assert await client.resolve_song_id("https://163cn.link/abc123") == "77"

    @pytest.mark.asyncio
    async def test_multi_hop(self, client):
        fetch = AsyncMock(side_effect=[
            "http://163cn.tv/bmgemGyG",
            f"https://y.music.163.com/m/song?id={SONG_ID}",
        ])
        with patch.object(client, "_fetch_redirect_location", fetch):
            assert await client.resolve_song_id("https://163cn.tv/bmgemGyG") == SONG_ID
        assert fetch.await_count == 2
        assert fetch.await_args_list[1].args[0] == "http://163cn.tv/bmgemGyG"

    @pytest.mark.asyncio
    async def test_too_many_hops(self, client):
        fetch = AsyncMock(return_value="https://163cn.tv/again")
        with patch.object(client, "_fetch_redirect_location", fetch):
            with pytest.raises(ProviderError) as exc_info:
                await client.resolve_song_id("https://163cn.tv/bmgemGyG")
        assert fetch.await_count == 3
        assert exc_info.value.user_message == MSG_SHORT_LINK_FAILED
        assert exc_info.value.kind == ErrorKind.CONTENT

    @pytest.mark.asyncio
    async def test_no_redirect(self, client):
        with patch.object(client, "_fetch_redirect_location", AsyncMock(return_value=None)):
            with pytest.raises(ProviderError) as exc_info:
                await client.resolve_song_id("https://163cn.tv/expired")
        assert exc_info.value.user_message == MSG_SHORT_LINK_FAILED
        assert exc_info.value.kind == ErrorKind.CONTENT

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [
        aiohttp.ClientConnectionError("connection reset"),
        asyncio.TimeoutError(),
    ])
    async def test_network_failure(self, client, error):
        with patch.object(client, "_fetch_redirect_location", AsyncMock(side_effect=error)):
            with pytest.raises(ProviderError) as exc_info:
                await client.resolve_song_id("https://163cn.tv/bmgemGyG")
        assert exc_info.value.user_message == MSG_SHORT_LINK_FAILED
        assert exc_info.value.kind == ErrorKind.NETWORK

    @pytest.mark.asyncio
    @pytest.mark.parametrize("location", [
        "https://y.music.163.com/m/playlist?id=123",
        "https://example.com/somewhere",
    ])
    async def test_redirect_to_non_song(self, client, location):
        with patch.object(client, "_fetch_redirect_location", AsyncMock(return_value=location)):
            with pytest.raises(ProviderError) as exc_info:
                await client.resolve_song_id("https://163cn.tv/bmgemGyG")
        assert exc_info.value.user_message == MSG_SHORT_LINK_NOT_SONG
        assert exc_info.value.kind == ErrorKind.CONTENT

    @pytest.mark.asyncio
    async def test_non_short_link_without_id_returns_none(self, client):
        fetch = AsyncMock()
        with patch.object(client, "_fetch_redirect_location", fetch):
            assert await client.resolve_song_id("https://m801.music.126.net/a/b/xyz.mp3") is None
        fetch.assert_not_called()

    @pytest.mark.asyncio
    async def test_fetch_redirect_location_request(self, client):
        """真实请求方法：GET、不跟随重定向、浏览器UA、短链接不经代理"""
        factory = FakeSessionFactory([
            FakeResponse(302, {"Location": f"https://y.music.163.com/m/song?id={SONG_ID}"}),
        ])
        with patch.object(aiohttp, "ClientSession", factory):
            location = await client._fetch_redirect_location("https://163cn.tv/bmgemGyG")

        assert location == f"https://y.music.163.com/m/song?id={SONG_ID}"
        url, kwargs = factory.calls[0]
        assert url == "https://163cn.tv/bmgemGyG"
        assert kwargs["allow_redirects"] is False
        assert "Mozilla" in kwargs["headers"]["User-Agent"]
        assert factory.timeouts[0].total == 10

    @pytest.mark.asyncio
    async def test_fetch_redirect_location_non_redirect(self, client):
        factory = FakeSessionFactory([FakeResponse(200, {"Content-Type": "text/html"})])
        with patch.object(aiohttp, "ClientSession", factory):
            assert await client._fetch_redirect_location("https://163cn.tv/bmgemGyG") is None


# ----------------------------------------------------------------------
# 播放链接获取
# ----------------------------------------------------------------------

class TestPlaybackChain:

    @pytest.mark.asyncio
    async def test_member_url_first(self, tmp_path):
        member = make_member_auth(enabled=True, valid=True, member_url="http://m701.music.126.net/member.flac")
        client = build_provider(str(tmp_path), member).api_client
        probe = AsyncMock()
        with patch.object(client, "_request_outer_url", probe):
            result = await client.fetch_playback_url_detailed(SONG_ID)

        assert result == ("http://m701.music.126.net/member.flac", None, None)
        member.get_member_audio_url.assert_awaited_once_with(SONG_ID)
        probe.assert_not_called()

    @pytest.mark.asyncio
    async def test_outer_after_member_failure(self, tmp_path):
        member = make_member_auth(enabled=True, valid=True, member_url=None)
        client = build_provider(str(tmp_path), member).api_client
        probe = AsyncMock(return_value=(302, CDN_URL, ""))
        with patch.object(client, "_request_outer_url", probe):
            result = await client.fetch_playback_url_detailed(SONG_ID)

        assert result == (CDN_URL, None, None)
        member.get_member_audio_url.assert_awaited_once()
        probe.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_member_disabled_skips_member(self, tmp_path):
        member = make_member_auth(enabled=False)
        client = build_provider(str(tmp_path), member).api_client
        with patch.object(client, "_request_outer_url", AsyncMock(return_value=(302, CDN_URL, ""))):
            url = await client.fetch_playback_url(SONG_ID)

        assert url == CDN_URL
        member.check_member_status.assert_not_called()
        member.get_member_audio_url.assert_not_called()

    @pytest.mark.asyncio
    async def test_outer_goes_through_proxy(self, client):
        probe = AsyncMock(return_value=(302, CDN_URL, ""))
        with patch.object(client, "_request_outer_url", probe):
            await client.fetch_playback_url_detailed(SONG_ID)

        url, headers = probe.await_args.args
        assert url == PROXIED_OUTER_URL
        assert "Mozilla" in headers["User-Agent"]
        assert headers["Referer"] == "https://music.163.com/"

    @pytest.mark.asyncio
    async def test_paugram_never_returned(self, client):
        """即使外链不可用，也不会退回 paugram 元数据地址"""
        with patch.object(client, "_request_outer_url",
                          AsyncMock(return_value=(302, "http://music.163.com/404", ""))):
            url, reason, kind = await client.fetch_playback_url_detailed(SONG_ID)

        assert url is None
        assert reason == MSG_MEMBER_OR_NO_COPYRIGHT
        assert kind == ErrorKind.CONTENT

    @pytest.mark.asyncio
    async def test_paugram_never_returned_from_any_outcome(self, client):
        outcomes = [
            (302, CDN_URL, ""),
            (302, "http://music.163.com/404", ""),
            (200, None, "audio/mpeg"),
            (200, None, "text/json"),
            (404, None, "text/html"),
        ]
        for outcome in outcomes:
            with patch.object(client, "_request_outer_url", AsyncMock(return_value=outcome)):
                url = await client.fetch_playback_url(SONG_ID)
            assert url is None or "paugram" not in url

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome,expected", [
        ((302, CDN_URL, ""), CDN_URL),
        ((301, "https://m10.music.126.net/x/y.mp3", ""), "https://m10.music.126.net/x/y.mp3"),
        ((302, "http://music.163.com/404", ""), None),
        ((302, "https://m10.music.126.net/404", ""), None),
        ((302, "http://example.com/a.mp3", ""), None),
        ((200, None, "audio/mpeg"), PROXIED_OUTER_URL),
        ((200, None, "text/json"), None),
        ((404, None, "text/html"), None),
        ((302, None, ""), None),
    ])
    async def test_outer_probe_outcomes(self, client, outcome, expected):
        with patch.object(client, "_request_outer_url", AsyncMock(return_value=outcome)):
            url, reason, kind = await client.fetch_playback_url_detailed(SONG_ID)
        assert url == expected
        if expected is None:
            assert reason == MSG_MEMBER_OR_NO_COPYRIGHT
            assert kind == ErrorKind.CONTENT
        else:
            assert reason is None and kind is None

    @pytest.mark.asyncio
    async def test_reason_cookie_expired(self, tmp_path):
        member = make_member_auth(enabled=True, valid=False)
        client = build_provider(str(tmp_path), member).api_client
        with patch.object(client, "_request_outer_url",
                          AsyncMock(return_value=(302, "http://music.163.com/404", ""))):
            url, reason, kind = await client.fetch_playback_url_detailed(SONG_ID)

        assert url is None
        assert reason == MSG_MEMBER_COOKIE_EXPIRED
        assert kind == ErrorKind.ENVIRONMENT
        member.get_member_audio_url.assert_not_called()

    @pytest.mark.asyncio
    async def test_cookie_expired_but_free_song_still_plays(self, tmp_path):
        member = make_member_auth(enabled=True, valid=False)
        client = build_provider(str(tmp_path), member).api_client
        with patch.object(client, "_request_outer_url", AsyncMock(return_value=(302, CDN_URL, ""))):
            assert await client.fetch_playback_url(SONG_ID) == CDN_URL

    @pytest.mark.asyncio
    async def test_reason_member_valid_but_unavailable(self, tmp_path):
        member = make_member_auth(enabled=True, valid=True, member_url=None)
        client = build_provider(str(tmp_path), member).api_client
        with patch.object(client, "_request_outer_url",
                          AsyncMock(return_value=(302, "http://music.163.com/404", ""))):
            url, reason, kind = await client.fetch_playback_url_detailed(SONG_ID)

        assert url is None
        assert reason == MSG_MEMBER_OR_NO_COPYRIGHT
        assert kind == ErrorKind.CONTENT

    @pytest.mark.asyncio
    async def test_reason_network_error(self, client):
        with patch.object(client, "_request_outer_url",
                          AsyncMock(side_effect=aiohttp.ClientConnectionError("boom"))):
            url, reason, kind = await client.fetch_playback_url_detailed(SONG_ID)

        assert url is None
        assert reason == MSG_PLAYBACK_NETWORK_ERROR
        assert kind == ErrorKind.NETWORK

    @pytest.mark.asyncio
    async def test_request_outer_url_does_not_follow_redirects(self, client):
        factory = FakeSessionFactory([FakeResponse(302, {"Location": CDN_URL})])
        with patch.object(aiohttp, "ClientSession", factory):
            result = await client._request_outer_url(PROXIED_OUTER_URL, {"User-Agent": "x"})

        assert result == (302, CDN_URL, "")
        url, kwargs = factory.calls[0]
        assert url == PROXIED_OUTER_URL
        assert kwargs["allow_redirects"] is False

    @pytest.mark.asyncio
    async def test_resolve_playable_url(self, provider):
        with patch.object(provider.api_client, "_request_outer_url", AsyncMock(return_value=(302, CDN_URL, ""))):
            assert await provider.resolve_playable_url(canonical_song_url(SONG_ID)) == CDN_URL
        with patch.object(provider.api_client, "_request_outer_url",
                          AsyncMock(return_value=(302, "http://music.163.com/404", ""))):
            assert await provider.resolve_playable_url(canonical_song_url(SONG_ID)) is None


# ----------------------------------------------------------------------
# 入队：信息提取与可播放性检查
# ----------------------------------------------------------------------

class TestEnqueue:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", [
        f"https://music.163.com/song?id={SONG_ID}",
        f"https://music.163.com/#/song?id={SONG_ID}",
        f"https://y.music.163.com/m/song?id={SONG_ID}&userid=1",
        f"https://music.163.com/song/media/outer/url?id={SONG_ID}.mp3",
        f"https://api.paugram.com/netease/?id={SONG_ID}",
        f"//music.163.com/outchain/player?type=2&id={SONG_ID}&auto=1&height=66",
    ])
    async def test_playable_song_returns_canonical_url(self, provider, url):
        client = provider.api_client
        with patch.object(client, "get_song_metadata", AsyncMock(return_value=METADATA)), \
                patch.object(client, "_request_outer_url", AsyncMock(return_value=(302, CDN_URL, ""))):
            audio_info, error = await provider.extract_audio_info_detailed(url)

        assert error is None
        assert audio_info.url == canonical_song_url(SONG_ID)
        assert audio_info.title == "测试歌曲"
        assert audio_info.uploader == "测试歌手"
        assert audio_info.duration == 215

    @pytest.mark.asyncio
    async def test_short_link_enqueue(self, provider):
        client = provider.api_client
        with patch.object(client, "_fetch_redirect_location",
                          AsyncMock(return_value=f"https://y.music.163.com/m/song?id={SONG_ID}&uct2=x")), \
                patch.object(client, "get_song_metadata", AsyncMock(return_value=METADATA)) as metadata, \
                patch.object(client, "_request_outer_url", AsyncMock(return_value=(302, CDN_URL, ""))):
            audio_info, error = await provider.extract_audio_info_detailed(
                "分享测试歌手的单曲《测试歌曲》: https://163cn.tv/bmgemGyG (来自@网易云音乐)"
            )

        assert error is None
        assert audio_info.url == canonical_song_url(SONG_ID)
        metadata.assert_awaited_once_with(SONG_ID)

    @pytest.mark.asyncio
    async def test_unplayable_raises_with_reason(self, provider):
        client = provider.api_client
        with patch.object(client, "get_song_metadata", AsyncMock(return_value=METADATA)), \
                patch.object(client, "_request_outer_url",
                             AsyncMock(return_value=(302, "http://music.163.com/404", ""))):
            with pytest.raises(ProviderError) as exc_info:
                await provider._extract_audio_info_impl(canonical_song_url(SONG_ID))
            assert exc_info.value.user_message == MSG_MEMBER_OR_NO_COPYRIGHT
            assert exc_info.value.kind == ErrorKind.CONTENT

            audio_info, error = await provider.extract_audio_info_detailed(canonical_song_url(SONG_ID))
        assert audio_info is None
        assert error == MSG_MEMBER_OR_NO_COPYRIGHT

    @pytest.mark.asyncio
    async def test_unplayable_cookie_expired_reason(self, tmp_path):
        provider = build_provider(str(tmp_path), make_member_auth(enabled=True, valid=False))
        client = provider.api_client
        with patch.object(client, "get_song_metadata", AsyncMock(return_value=METADATA)), \
                patch.object(client, "_request_outer_url",
                             AsyncMock(return_value=(302, "http://music.163.com/404", ""))):
            audio_info, error = await provider.extract_audio_info_detailed(canonical_song_url(SONG_ID))
        assert audio_info is None
        assert error == MSG_MEMBER_COOKIE_EXPIRED

    @pytest.mark.asyncio
    async def test_short_link_failure_reason(self, provider):
        with patch.object(provider.api_client, "_fetch_redirect_location",
                          AsyncMock(side_effect=aiohttp.ClientConnectionError("x"))):
            audio_info, error = await provider.extract_audio_info_detailed("https://163cn.tv/bmgemGyG")
        assert audio_info is None
        assert error == MSG_SHORT_LINK_FAILED

    @pytest.mark.asyncio
    async def test_metadata_failure(self, provider):
        client = provider.api_client
        with patch.object(client, "get_song_metadata", AsyncMock(return_value=None)), \
                patch.object(client, "_request_outer_url", AsyncMock(return_value=(302, CDN_URL, ""))):
            audio_info, error = await provider.extract_audio_info_detailed(canonical_song_url(SONG_ID))
        assert audio_info is None
        assert error == MSG_METADATA_FAILED

    @pytest.mark.asyncio
    async def test_direct_cdn_link_degraded_mode(self, provider):
        client = provider.api_client
        url = "https://m801.music.126.net/20240101/abc/jd-musicrep/xyz.mp3"
        # 直链入队时会探测一次是否仍有效（Range: bytes=0-0），这里模拟有效链接
        sessions = FakeSessionFactory([FakeResponse(status=206, headers={"Content-Type": "audio/mpeg"})])
        with patch.object(client, "get_song_metadata", AsyncMock()) as metadata, \
                patch.object(client, "_request_outer_url", AsyncMock()) as probe, \
                patch.object(aiohttp, "ClientSession", sessions):
            audio_info, error = await provider.extract_audio_info_detailed(url)
        assert error is None
        assert audio_info.url == url
        metadata.assert_not_called()
        probe.assert_not_called()

    @pytest.mark.asyncio
    async def test_unrecognized_url(self, provider):
        audio_info, error = await provider.extract_audio_info_detailed("https://music.163.com/playlist?id=1")
        assert audio_info is None
        assert error == MSG_UNRECOGNIZED_URL


# ----------------------------------------------------------------------
# 下载
# ----------------------------------------------------------------------

def audio_response(chunks=(b"ID3", b"audio-data"), content_type="audio/mpeg", **kwargs):
    total = sum(len(c) for c in chunks)
    return FakeResponse(200, {"Content-Type": content_type, "Content-Length": str(total)}, chunks, **kwargs)


class TestDownload:

    def test_download_timeout_config(self, provider):
        assert provider.download_timeout.total is None
        assert provider.download_timeout.connect == 15
        assert provider.download_timeout.sock_read == 30

    @pytest.mark.asyncio
    async def test_cache_hit_makes_no_network_calls(self, provider, tmp_path):
        cached = tmp_path / f"netease_{SONG_ID}_测试歌曲.mp3"
        cached.write_bytes(b"cached-audio")
        client = provider.api_client

        with forbid_network(), \
                patch.object(client, "get_song_metadata", AsyncMock()) as metadata, \
                patch.object(client, "fetch_playback_url_detailed", AsyncMock()) as playback, \
                patch.object(client, "_fetch_redirect_location", AsyncMock()) as redirect:
            success, audio_info, error = await provider.download_audio(canonical_song_url(SONG_ID))

        assert success is True and error is None
        assert audio_info.file_path == str(cached)
        assert audio_info.title == "测试歌曲"
        assert audio_info.url == canonical_song_url(SONG_ID)
        metadata.assert_not_called()
        playback.assert_not_called()
        redirect.assert_not_called()

    @pytest.mark.asyncio
    async def test_cache_hit_from_history_url_form(self, provider, tmp_path):
        cached = tmp_path / f"netease_{SONG_ID}_old.mp3"
        cached.write_bytes(b"cached-audio")
        with forbid_network():
            success, audio_info, _ = await provider.download_audio(f"https://api.paugram.com/netease/?id={SONG_ID}")
        assert success and audio_info.file_path == str(cached)

    @pytest.mark.asyncio
    async def test_cache_ignores_part_empty_and_other_ids(self, provider, tmp_path):
        (tmp_path / f"netease_{SONG_ID}_a.mp3.part").write_bytes(b"partial")
        (tmp_path / f"netease_{SONG_ID}_b.mp3.1234abcd.part").write_bytes(b"partial")
        (tmp_path / f"netease_{SONG_ID}_empty.mp3").write_bytes(b"")
        (tmp_path / f"netease_{SONG_ID}9_other.mp3").write_bytes(b"other song")
        assert provider._find_cached_file(SONG_ID) is None

    @pytest.mark.asyncio
    async def test_cache_miss_downloads_via_part_file(self, provider, tmp_path):
        client = provider.api_client
        final_path = tmp_path / f"netease_{SONG_ID}_测试歌曲.mp3"
        observed = []

        def on_chunk():
            names = os.listdir(tmp_path)
            observed.append((
                any(name.endswith(".part") for name in names),
                final_path.name in names,
            ))

        factory = FakeSessionFactory([audio_response(on_chunk=on_chunk)])
        with patch.object(aiohttp, "ClientSession", factory), \
                patch.object(client, "get_song_metadata", AsyncMock(return_value=METADATA)) as metadata, \
                patch.object(client, "_request_outer_url", AsyncMock(return_value=(302, CDN_URL, ""))) as probe:
            success, audio_info, error = await provider.download_audio(canonical_song_url(SONG_ID))

        assert success is True and error is None
        assert audio_info.file_path == str(final_path)
        assert final_path.read_bytes() == b"ID3audio-data"
        assert audio_info.title == "测试歌曲"
        # 每次下载只调用一次元数据与播放链接接口
        metadata.assert_awaited_once_with(SONG_ID)
        probe.assert_awaited_once()
        # 下载过程中只存在 .part 文件，最终文件在完成后才出现
        assert observed and all(part and not final for part, final in observed)
        assert not any(name.endswith(".part") for name in os.listdir(tmp_path))
        # 下载的是外链重定向得到的 CDN 地址（直连，不经代理）
        assert factory.calls[0][0] == CDN_URL
        assert factory.timeouts[0] is provider.download_timeout

        # 第二次下载命中缓存
        with forbid_network():
            success, cached_info, _ = await provider.download_audio(canonical_song_url(SONG_ID))
        assert success and cached_info.file_path == str(final_path)

    @pytest.mark.asyncio
    async def test_metadata_failure_does_not_block_download(self, provider, tmp_path):
        client = provider.api_client
        factory = FakeSessionFactory([audio_response()])
        with patch.object(aiohttp, "ClientSession", factory), \
                patch.object(client, "get_song_metadata", AsyncMock(return_value=None)), \
                patch.object(client, "_request_outer_url", AsyncMock(return_value=(302, CDN_URL, ""))):
            success, audio_info, error = await provider.download_audio(canonical_song_url(SONG_ID))

        assert success and error is None
        assert os.path.basename(audio_info.file_path).startswith(f"netease_{SONG_ID}_")
        assert provider._find_cached_file(SONG_ID) == audio_info.file_path

    @pytest.mark.asyncio
    async def test_interrupted_download_leaves_no_files(self, provider, tmp_path):
        client = provider.api_client
        factory = FakeSessionFactory([
            audio_response(chunks=(b"ID3", b"partial"), error=aiohttp.ClientPayloadError("cut")),
        ])
        with patch.object(aiohttp, "ClientSession", factory), \
                patch.object(client, "get_song_metadata", AsyncMock(return_value=METADATA)), \
                patch.object(client, "_request_outer_url", AsyncMock(return_value=(302, CDN_URL, ""))):
            success, audio_info, error = await provider.download_audio(canonical_song_url(SONG_ID))

        assert success is False and audio_info is None
        assert error == MSG_DOWNLOAD_NETWORK
        assert os.listdir(tmp_path) == []

    @pytest.mark.asyncio
    async def test_timeout_maps_to_network(self, provider, tmp_path):
        factory = FakeSessionFactory([asyncio.TimeoutError()])
        with patch.object(aiohttp, "ClientSession", factory):
            with pytest.raises(ProviderError) as exc_info:
                await provider._download_file(CDN_URL, str(tmp_path / "x.mp3"))
        assert exc_info.value.user_message == MSG_DOWNLOAD_TIMEOUT
        assert exc_info.value.kind == ErrorKind.NETWORK

    @pytest.mark.asyncio
    async def test_non_audio_response_rejected(self, provider, tmp_path):
        """paugram 式的 JSON 响应不会被当作音频保存"""
        client = provider.api_client
        factory = FakeSessionFactory([
            FakeResponse(200, {"Content-Type": "text/json"}, [b'{"id": 1, "link": "..."}']),
        ])
        with patch.object(aiohttp, "ClientSession", factory), \
                patch.object(client, "get_song_metadata", AsyncMock(return_value=METADATA)), \
                patch.object(client, "_request_outer_url", AsyncMock(return_value=(200, None, "audio/mpeg"))):
            success, _, error = await provider.download_audio(canonical_song_url(SONG_ID))

        assert success is False
        assert error == MSG_DOWNLOAD_NOT_AUDIO
        assert os.listdir(tmp_path) == []

    @pytest.mark.asyncio
    async def test_unplayable_song_download_reports_reason(self, provider, tmp_path):
        client = provider.api_client
        with forbid_network(), \
                patch.object(client, "get_song_metadata", AsyncMock(return_value=METADATA)) as metadata, \
                patch.object(client, "_request_outer_url",
                             AsyncMock(return_value=(302, "http://music.163.com/404", ""))) as probe:
            success, audio_info, error = await provider.download_audio(canonical_song_url(SONG_ID))

        assert success is False and audio_info is None
        assert error == MSG_MEMBER_OR_NO_COPYRIGHT
        metadata.assert_awaited_once()
        probe.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 404])
    async def test_expired_direct_link(self, provider, tmp_path, status):
        url = "https://m801.music.126.net/20240101/abc/jd-musicrep/xyz.mp3"
        factory = FakeSessionFactory([FakeResponse(status, {"Content-Type": "text/html"})])
        with patch.object(aiohttp, "ClientSession", factory):
            success, audio_info, error = await provider.download_audio(url)
        assert success is False and audio_info is None
        assert error == MSG_DIRECT_LINK_EXPIRED

        factory = FakeSessionFactory([FakeResponse(status, {"Content-Type": "text/html"})])
        with patch.object(aiohttp, "ClientSession", factory):
            with pytest.raises(ProviderError) as exc_info:
                await provider._download_file(url, str(tmp_path / "x.mp3"), direct_link=True)
        assert exc_info.value.kind == ErrorKind.CONTENT

    @pytest.mark.asyncio
    async def test_direct_link_download(self, provider, tmp_path):
        url = "https://m801.music.126.net/20240101/abc/jd-musicrep/xyz.mp3"
        factory = FakeSessionFactory([audio_response()])
        with patch.object(aiohttp, "ClientSession", factory):
            success, audio_info, error = await provider.download_audio(url)
        assert success and error is None
        assert os.path.exists(audio_info.file_path)
        assert audio_info.url == url
        assert factory.calls[0][0] == url  # music.126.net 直连


@pytest.mark.asyncio
async def test_enqueue_skips_playability_check_when_cached(tmp_path):
    """本地已有缓存时，即使当前无法获取播放链接（如会员失效）也允许入队"""
    from unittest.mock import AsyncMock as _AsyncMock, MagicMock as _MagicMock, patch as _patch
    from similubot.provider.netease_provider import NetEaseProvider as _Provider

    with _patch("similubot.utils.netease_api_client.get_proxy_manager"), \
         _patch("similubot.utils.netease_api_client.get_member_auth"):
        provider = _Provider(str(tmp_path), _MagicMock())
    cached = tmp_path / "netease_287719_晴天.mp3"
    cached.write_bytes(b"\x00" * 64)
    provider.api_client.get_song_metadata = _AsyncMock(return_value={
        "title": "晴天", "artist": "周杰伦", "duration": 269, "cover_url": None,
    })
    provider.api_client.fetch_playback_url_detailed = _AsyncMock(return_value=(None, "该歌曲需要网易云会员或暂无版权", "content"))

    info, error = await provider.extract_audio_info_detailed("https://music.163.com/song?id=287719")

    assert error is None and info.url == "https://music.163.com/song?id=287719"
    provider.api_client.fetch_playback_url_detailed.assert_not_awaited()


# ----------------------------------------------------------------------
# CDN 直链：主机名校验与入队探测（代码审查发现的 SSRF 风险）
# ----------------------------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/admin/music.126.net/x.mp3",
        "http://169.254.169.254/latest/meta-data/?x=a.music.126.net/a.mp3",
        "https://music.126.net.evil.com/x.mp3",
        "https://evilmusic.126.net/x.mp3",
    ],
)
def test_direct_link_requires_real_cdn_host(provider, url):
    assert not provider.is_supported_url(url)


@pytest.mark.asyncio
async def test_expired_direct_link_rejected_at_enqueue(provider):
    url = "https://m801.music.126.net/20261201004956/f9ac/jdymusic/obj/x.mp3"
    sessions = FakeSessionFactory([FakeResponse(status=403, headers={"Content-Type": "text/html"})])
    with patch.object(aiohttp, "ClientSession", sessions):
        info, error = await provider.extract_audio_info_detailed(url)

    assert info is None
    assert "过期" in error
    request_url, kwargs = sessions.calls[0]
    assert kwargs["allow_redirects"] is False
    assert kwargs["headers"]["Range"] == "bytes=0-0"


@pytest.mark.asyncio
async def test_valid_direct_link_accepted_at_enqueue(provider):
    url = "https://m801.music.126.net/20261201004956/f9ac/jdymusic/obj/x.mp3"
    sessions = FakeSessionFactory([FakeResponse(status=206, headers={"Content-Type": "audio/mpeg"})])
    with patch.object(aiohttp, "ClientSession", sessions):
        info, error = await provider.extract_audio_info_detailed(url)

    assert error is None and info.url == url
