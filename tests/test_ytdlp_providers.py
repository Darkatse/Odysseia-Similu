"""
基于 yt-dlp 的 YouTube / Bilibili 提供者测试

yt-dlp 本身被替换为假实现，测试不访问网络。
"""

import os
import tempfile
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from similubot.provider import ytdlp_provider
from similubot.provider.bilibili_provider import BilibiliProvider
from similubot.provider.errors import ErrorKind
from similubot.provider.youtube_provider import YouTubeProvider
from similubot.provider.ytdlp_provider import classify_ytdlp_error


class FakeYoutubeDL:
    """可编程的 YoutubeDL 替身：记录调用并返回预设结果"""

    calls: List[Dict[str, Any]] = []
    result: Any = None
    write_file: Optional[str] = None

    def __init__(self, params):
        self.params = params

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        FakeYoutubeDL.calls.append({"url": url, "download": download, "params": self.params})
        if isinstance(FakeYoutubeDL.result, Exception):
            raise FakeYoutubeDL.result
        info = dict(FakeYoutubeDL.result)
        if download and FakeYoutubeDL.write_file:
            with open(FakeYoutubeDL.write_file, "wb") as f:
                f.write(b"\x00" * 128)
            info["requested_downloads"] = [{"filepath": FakeYoutubeDL.write_file}]
        return info

    close_error: Optional[Exception] = None
    seen_cookiefiles: List[Optional[str]] = []

    def close(self):
        # 真实 yt-dlp 在关闭时会把 cookies 写回 cookiefile
        cookiefile = self.params.get("cookiefile")
        FakeYoutubeDL.seen_cookiefiles.append(cookiefile)
        if cookiefile:
            with open(cookiefile, "a") as f:
                f.write("# rotated\n")
        if FakeYoutubeDL.close_error:
            raise FakeYoutubeDL.close_error

    def prepare_filename(self, info):
        return os.path.join(os.path.dirname(self.params["outtmpl"]), f"x_{info.get('id')}.m4a")


@pytest.fixture
def fake_ydl(monkeypatch):
    FakeYoutubeDL.calls = []
    FakeYoutubeDL.result = None
    FakeYoutubeDL.write_file = None
    FakeYoutubeDL.close_error = None
    FakeYoutubeDL.seen_cookiefiles = []
    monkeypatch.setattr(ytdlp_provider.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    return FakeYoutubeDL


@pytest.fixture
def temp_dir():
    with tempfile.TemporaryDirectory() as directory:
        yield directory


YOUTUBE_INFO = {
    "id": "D_IsZ3-BUNY",
    "title": "SadSvit - Персонажі",
    "duration": 195.4,
    "uploader": "SadSvit",
    "thumbnail": "https://i.ytimg.com/x.jpg",
    "webpage_url": "https://www.youtube.com/watch?v=D_IsZ3-BUNY",
    "live_status": "not_live",
}


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "message, kind",
    [
        ("ERROR: [youtube] U582ZTZYMmM: Video unavailable. This video is not available", ErrorKind.CONTENT),
        ("ERROR: [youtube] x: Private video. Sign in if you've been granted access", ErrorKind.CONTENT),
        ("ERROR: [youtube] x: Sign in to confirm your age", ErrorKind.CONTENT),
        ("ERROR: [BiliBili] 80433022: This video may be deleted or geo-restricted.", ErrorKind.CONTENT),
        ("ERROR: 1iR1TzmEis: An extractor error has occurred. (caused by KeyError('bvid'))", ErrorKind.CONTENT),
        ("ERROR: [youtube] x: Sign in to confirm you’re not a bot", ErrorKind.ENVIRONMENT),
        ("ERROR: [youtube] x: Sign in to confirm you're not a bot", ErrorKind.ENVIRONMENT),
        ("ERROR: [download] Got error: HTTP Error 567: Unknown Status", ErrorKind.ENVIRONMENT),
        ("ERROR: unable to download video data: HTTP Error 403: Forbidden", ErrorKind.ENVIRONMENT),
        ("ERROR: [youtube] x: Requested format is not available", ErrorKind.ENVIRONMENT),
        ("ERROR: [youtube] x: Unable to extract nsig function", ErrorKind.ENVIRONMENT),
        ("ERROR: Unable to download webpage: The read operation timed out", ErrorKind.NETWORK),
        ("ERROR: Failed to resolve 'b23.tv'", ErrorKind.NETWORK),
        ("ERROR: something completely new", ErrorKind.UNKNOWN),
        (None, ErrorKind.UNKNOWN),
    ],
)
def test_classify_ytdlp_error(message, kind):
    got_kind, user_message = classify_ytdlp_error(message)
    assert got_kind == kind
    assert user_message  # 总有一条中文说明


# ---------------------------------------------------------------------------
# YouTube 链接识别
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url, canonical",
    [
        ("https://www.youtube.com/watch?v=D_IsZ3-BUNY", "https://www.youtube.com/watch?v=D_IsZ3-BUNY"),
        ("https://youtu.be/D_IsZ3-BUNY?si=MY3HHgs2qNZaSwmS", "https://www.youtube.com/watch?v=D_IsZ3-BUNY"),
        ("https://www.youtube.com/watch?v=WPl10ZrhCtk&list=RDWPl10ZrhCtk&start_radio=1", "https://www.youtube.com/watch?v=WPl10ZrhCtk"),
        ("https://m.youtube.com/watch?v=Wc-dAEub5k8&list=RD&pp=oAcB", "https://www.youtube.com/watch?v=Wc-dAEub5k8"),
        ("https://music.youtube.com/watch?v=U582ZTZYMmM", "https://www.youtube.com/watch?v=U582ZTZYMmM"),
        ("https://www.youtube.com/watch?app=desktop&v=D_IsZ3-BUNY", "https://www.youtube.com/watch?v=D_IsZ3-BUNY"),
        ("https://www.youtube.com/shorts/aqz-KE-bpKQ", "https://www.youtube.com/watch?v=aqz-KE-bpKQ"),
        ("https://www.youtube.com/live/aqz-KE-bpKQ?si=1", "https://www.youtube.com/watch?v=aqz-KE-bpKQ"),
        ("https://www.youtube-nocookie.com/embed/aqz-KE-bpKQ", "https://www.youtube.com/watch?v=aqz-KE-bpKQ"),
    ],
)
def test_youtube_recognition_and_normalization(temp_dir, url, canonical):
    provider = YouTubeProvider(temp_dir)
    assert provider.is_supported_url(url)
    assert provider.normalize_url(url) == canonical


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/playlist?list=PL123",
        "https://www.youtube.com/watch?v=short",
        "https://youtube.com.evil.com/watch?v=D_IsZ3-BUNY",
        "https://www.bilibili.com/video/BV1vb4y1R71i",
        "",
    ],
)
def test_youtube_rejects_other_urls(temp_dir, url):
    assert not YouTubeProvider(temp_dir).is_supported_url(url)


# ---------------------------------------------------------------------------
# Bilibili 链接识别
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url, canonical, cache_keys",
    [
        ("https://www.bilibili.com/video/BV1vb4y1R71i?t=225.2&p=2",
         "https://www.bilibili.com/video/BV1vb4y1R71i?p=2", ["BV1vb4y1R71i_p2"]),
        ("https://www.bilibili.com/video/BV1faak6AEzm/?spm_id_from=333.337.search-card.all.click&vd_source=9bbc",
         "https://www.bilibili.com/video/BV1faak6AEzm", ["BV1faak6AEzm", "BV1faak6AEzm_p1"]),
        ("https://m.bilibili.com/video/BV1eCei6EEdH",
         "https://www.bilibili.com/video/BV1eCei6EEdH", ["BV1eCei6EEdH", "BV1eCei6EEdH_p1"]),
        ("https://www.bilibili.com/video/av80433022/",
         "https://www.bilibili.com/video/av80433022", []),
        ("https://player.bilibili.com/player.html?isOutside=true&aid=80433022&bvid=BV1GJ411x7h7&cid=1&p=1",
         "https://www.bilibili.com/video/BV1GJ411x7h7", ["BV1GJ411x7h7", "BV1GJ411x7h7_p1"]),
        ("https://player.bilibili.com/player.html?aid=80433022&p=3",
         "https://www.bilibili.com/video/av80433022?p=3", []),
        ("https://www.bilibili.com/list/watchlater?oid=1&bvid=BV1GJ411x7h7&p=3",
         "https://www.bilibili.com/video/BV1GJ411x7h7?p=3", ["BV1GJ411x7h7_p3"]),
        ("https://b23.tv/F8cjmfB", "https://b23.tv/F8cjmfB", []),
        ("https://bili2233.cn/abcd123", "https://bili2233.cn/abcd123", []),
    ],
)
def test_bilibili_recognition_normalization_cache_keys(temp_dir, url, canonical, cache_keys):
    provider = BilibiliProvider(temp_dir)
    assert provider.is_supported_url(url)
    assert provider.normalize_url(url) == canonical
    assert provider.cache_keys_from_url(provider.normalize_url(url)) == cache_keys


@pytest.mark.parametrize(
    "url",
    ["https://space.bilibili.com/123", "https://www.bilibili.com/", "https://www.youtube.com/watch?v=D_IsZ3-BUNY"],
)
def test_bilibili_rejects_other_urls(temp_dir, url):
    assert not BilibiliProvider(temp_dir).is_supported_url(url)


@pytest.mark.parametrize(
    "info_id, expected",
    [
        ("BV1vb4y1R71i_p2", "https://www.bilibili.com/video/BV1vb4y1R71i?p=2"),
        ("BV1vb4y1R71i_p1", "https://www.bilibili.com/video/BV1vb4y1R71i"),
        ("BV1eCei6EEdH", "https://www.bilibili.com/video/BV1eCei6EEdH"),
    ],
)
def test_bilibili_canonical_url_from_info(temp_dir, info_id, expected):
    provider = BilibiliProvider(temp_dir)
    assert provider.canonical_url_from_info({"id": info_id}, "https://b23.tv/x") == expected


# ---------------------------------------------------------------------------
# yt-dlp 选项
# ---------------------------------------------------------------------------

def test_build_options_defaults(temp_dir):
    provider = YouTubeProvider(temp_dir)
    options = provider.build_ydl_options(download=True)
    assert options["js_runtimes"] == {"node": {}}
    assert options["http_chunk_size"] == 8 * 1024 * 1024
    assert options["noplaylist"] is True
    assert options["outtmpl"] == os.path.join(temp_dir, "youtube_%(id)s.%(ext)s")
    assert "cookiefile" not in options
    assert "skip_download" not in options
    # 文件 mtime 是缓存 LRU 时间，不能被改成服务器的 Last-Modified（否则新下载的文件最先被淘汰）
    assert options["updatetime"] is False
    assert provider.build_ydl_options(download=False)["skip_download"] is True


def test_build_options_from_config(temp_dir):
    cookies = os.path.join(temp_dir, "cookies.txt")
    with open(cookies, "w") as f:
        f.write("# Netscape HTTP Cookie File\n")
    values = {
        "ytdlp.js_runtime": "deno",
        "ytdlp.js_runtime_path": "/opt/deno",
        "ytdlp.cookies_file": cookies,
        "ytdlp.max_concurrent": 3,
        "ytdlp.http_chunk_size": 1048576,
    }
    config = MagicMock()
    config.get.side_effect = lambda key, default=None: values.get(key, default)

    provider = BilibiliProvider(temp_dir, config)
    options = provider.build_ydl_options(download=True)
    assert options["js_runtimes"] == {"deno": {"path": "/opt/deno"}}
    assert options["cookiefile"] == cookies
    assert options["http_chunk_size"] == 1048576
    assert provider.max_concurrent == 3
    assert options["outtmpl"].endswith("bilibili_%(id)s.%(ext)s")


def test_missing_cookies_file_is_ignored(temp_dir):
    config = MagicMock()
    config.get.side_effect = lambda key, default=None: "/nonexistent/cookies.txt" if key == "ytdlp.cookies_file" else default
    provider = YouTubeProvider(temp_dir, config)
    assert "cookiefile" not in provider.build_ydl_options(download=True)


# ---------------------------------------------------------------------------
# 提取与下载
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extract_maps_info_to_audio_info(temp_dir, fake_ydl):
    fake_ydl.result = YOUTUBE_INFO
    provider = YouTubeProvider(temp_dir)

    info, error = await provider.extract_audio_info_detailed("https://www.youtube.com/watch?v=D_IsZ3-BUNY")

    assert error is None
    assert info.title == "SadSvit - Персонажі"
    assert info.duration == 195
    assert info.uploader == "SadSvit"
    assert info.url == "https://www.youtube.com/watch?v=D_IsZ3-BUNY"
    assert info.thumbnail_url == "https://i.ytimg.com/x.jpg"
    assert fake_ydl.calls[0]["download"] is False


@pytest.mark.asyncio
async def test_extract_uploader_fallback_and_missing_duration(temp_dir, fake_ydl):
    fake_ydl.result = {"id": "D_IsZ3-BUNY", "title": "t", "channel": "Channel Name"}
    info = await YouTubeProvider(temp_dir).extract_audio_info("https://youtu.be/D_IsZ3-BUNY")
    assert info.uploader == "Channel Name"
    assert info.duration == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("live_status", ["is_live", "is_upcoming"])
async def test_extract_rejects_live(temp_dir, fake_ydl, live_status):
    fake_ydl.result = {**YOUTUBE_INFO, "live_status": live_status}
    info, error = await YouTubeProvider(temp_dir).extract_audio_info_detailed("https://youtu.be/D_IsZ3-BUNY")
    assert info is None
    assert "直播" in error


@pytest.mark.asyncio
async def test_extract_error_is_classified(temp_dir, fake_ydl):
    fake_ydl.result = Exception("ERROR: [youtube] x: Sign in to confirm you're not a bot")
    provider = YouTubeProvider(temp_dir)
    kinds = []
    provider._on_operation_result = lambda op, url, ok, kind=None, detail=None: kinds.append((op, ok, kind))

    info, error = await provider.extract_audio_info_detailed("https://youtu.be/D_IsZ3-BUNY")

    assert info is None
    assert "风控" in error
    assert error.kind == ErrorKind.ENVIRONMENT  # 消息携带错误类别，供播放循环区分网络错误
    assert kinds == [("extract", False, ErrorKind.ENVIRONMENT)]


@pytest.mark.asyncio
async def test_operation_listener_receives_detail(temp_dir, fake_ydl):
    fake_ydl.result = Exception("ERROR: [youtube] x: Sign in to confirm you're not a bot")
    provider = YouTubeProvider(temp_dir)
    calls = []
    provider.operation_listener = lambda *args: calls.append(args)

    await provider.extract_audio_info_detailed("https://youtu.be/D_IsZ3-BUNY")

    assert len(calls) == 1
    name, op, url, ok, kind, detail = calls[0]
    assert (name, op, ok, kind) == ("YouTube", "extract", False, ErrorKind.ENVIRONMENT)
    assert "not a bot" in detail


@pytest.mark.asyncio
async def test_bilibili_extract_uses_canonical_url_from_result(temp_dir, fake_ydl):
    fake_ydl.result = {"id": "BV18gxq6HEgX", "title": "发如雪", "duration": 299.2, "uploader": "VV音乐局"}
    info = await BilibiliProvider(temp_dir).extract_audio_info("https://b23.tv/F8cjmfB")
    assert info.url == "https://www.bilibili.com/video/BV18gxq6HEgX"
    assert info.duration == 299


@pytest.mark.asyncio
async def test_playlist_result_uses_first_entry(temp_dir, fake_ydl):
    fake_ydl.result = {"_type": "playlist", "entries": [None, {**YOUTUBE_INFO}]}
    info = await YouTubeProvider(temp_dir).extract_audio_info("https://youtu.be/D_IsZ3-BUNY")
    assert info.title == YOUTUBE_INFO["title"]


@pytest.mark.asyncio
async def test_download_returns_downloaded_file(temp_dir, fake_ydl):
    target = os.path.join(temp_dir, "youtube_D_IsZ3-BUNY.m4a")
    fake_ydl.result = YOUTUBE_INFO
    fake_ydl.write_file = target

    success, info, error = await YouTubeProvider(temp_dir).download_audio("https://www.youtube.com/watch?v=D_IsZ3-BUNY")

    assert success and error is None
    assert info.file_path == target
    assert info.file_format == "m4a"
    assert info.file_size == 128
    assert fake_ydl.calls[-1]["download"] is True


@pytest.mark.asyncio
async def test_download_uses_cache_without_calling_ytdlp(temp_dir, fake_ydl):
    cached = os.path.join(temp_dir, "bilibili_BV1vb4y1R71i_p2.m4a")
    with open(cached, "wb") as f:
        f.write(b"\x01" * 64)
    # 下载中的临时文件不应被当作缓存
    with open(os.path.join(temp_dir, "bilibili_BV1eCei6EEdH.m4a.part"), "wb") as f:
        f.write(b"\x01" * 64)

    provider = BilibiliProvider(temp_dir)
    success, info, _ = await provider.download_audio("https://www.bilibili.com/video/BV1vb4y1R71i?p=2")
    assert success and info.file_path == cached
    assert fake_ydl.calls == []

    fake_ydl.result = {"id": "BV1eCei6EEdH", "title": "t"}
    fake_ydl.write_file = os.path.join(temp_dir, "bilibili_BV1eCei6EEdH.m4a")
    success, info, _ = await provider.download_audio("https://www.bilibili.com/video/BV1eCei6EEdH")
    assert success and info.file_path.endswith("bilibili_BV1eCei6EEdH.m4a")
    assert len(fake_ydl.calls) == 1


@pytest.mark.asyncio
async def test_download_missing_file_reports_error(temp_dir, fake_ydl):
    fake_ydl.result = YOUTUBE_INFO  # 不写文件，也不返回路径
    success, info, error = await YouTubeProvider(temp_dir).download_audio("https://youtu.be/D_IsZ3-BUNY")
    assert not success and info is None
    assert "未找到音频文件" in error


@pytest.mark.asyncio
async def test_download_error_message_is_user_facing(temp_dir, fake_ydl):
    fake_ydl.result = Exception("ERROR: [download] Got error: HTTP Error 567: Unknown Status")
    success, _, error = await BilibiliProvider(temp_dir).download_audio("https://www.bilibili.com/video/BV1faak6AEzm")
    assert not success
    assert error == "平台拒绝了下载请求，请稍后再试"


@pytest.mark.asyncio
async def test_unavailable_ytdlp_reports_environment_error(temp_dir, monkeypatch):
    monkeypatch.setattr(ytdlp_provider, "YTDLP_AVAILABLE", False)
    info, error = await YouTubeProvider(temp_dir).extract_audio_info_detailed("https://youtu.be/D_IsZ3-BUNY")
    assert info is None
    assert "yt-dlp" in error


def test_invalid_config_values_fall_back_to_defaults(temp_dir):
    """MagicMock/错误类型的配置值不能泄漏进 yt-dlp 选项"""
    provider = YouTubeProvider(temp_dir, MagicMock())
    options = provider.build_ydl_options(download=True)
    assert options["js_runtimes"] == {"node": {}}
    assert options["http_chunk_size"] == 8 * 1024 * 1024
    assert "cookiefile" not in options
    assert provider.max_concurrent == 2

    config = MagicMock()
    config.get.side_effect = lambda key, default=None: {"ytdlp.js_runtime": "python", "ytdlp.max_concurrent": True}.get(key, default)
    provider = YouTubeProvider(temp_dir, config)
    assert provider.js_runtime == "node"
    assert provider.max_concurrent == 2


def test_per_platform_proxy(temp_dir):
    values = {"ytdlp.proxies.youtube": "socks5://127.0.0.1:1080"}
    config = MagicMock()
    config.get.side_effect = lambda key, default=None: values.get(key, default)

    assert YouTubeProvider(temp_dir, config).build_ydl_options(download=True)["proxy"] == "socks5://127.0.0.1:1080"
    assert "proxy" not in BilibiliProvider(temp_dir, config).build_ydl_options(download=True)



def test_embed_videoseries_is_not_a_video(temp_dir):
    assert not YouTubeProvider(temp_dir).is_supported_url("https://www.youtube.com/embed/videoseries?list=PL123")


def test_bilibili_short_link_is_trimmed(temp_dir):
    provider = BilibiliProvider(temp_dir)
    assert provider.normalize_url("https://b23.tv/abc123?share_source=qq") == "https://b23.tv/abc123"


@pytest.mark.asyncio
async def test_cookies_file_is_never_written_back(temp_dir, fake_ydl):
    cookies = os.path.join(temp_dir, "cookies.txt")
    with open(cookies, "w") as f:
        f.write("# Netscape HTTP Cookie File\n")
    os.chmod(cookies, 0o400)  # 只读：真实 yt-dlp 写回时会抛 PermissionError
    config = MagicMock()
    config.get.side_effect = lambda key, default=None: cookies if key == "ytdlp.cookies_file" else default
    fake_ydl.result = YOUTUBE_INFO

    info = await YouTubeProvider(temp_dir, config).extract_audio_info("https://youtu.be/D_IsZ3-BUNY")

    assert info is not None
    used = fake_ydl.seen_cookiefiles[0]
    assert used and used != cookies          # 使用的是私有副本
    assert not os.path.exists(used)          # 副本用完即删
    with open(cookies) as f:
        assert "rotated" not in f.read()     # 原文件未被改写


@pytest.mark.asyncio
async def test_close_error_does_not_discard_result(temp_dir, fake_ydl):
    fake_ydl.result = YOUTUBE_INFO
    fake_ydl.close_error = PermissionError("cookies.txt is read-only")
    info, error = await YouTubeProvider(temp_dir).extract_audio_info_detailed("https://youtu.be/D_IsZ3-BUNY")
    assert error is None and info.title == YOUTUBE_INFO["title"]


def test_cache_lookup_ignores_intermediate_files(temp_dir):
    provider = YouTubeProvider(temp_dir)
    for name in ("youtube_D_IsZ3-BUNY.temp.m4a", "youtube_D_IsZ3-BUNY.m4a.part", "youtube_D_IsZ3-BUNY.m4a.part-Frag3"):
        with open(os.path.join(temp_dir, name), "wb") as f:
            f.write(b"\x00" * 32)
    assert provider.find_cached_file(["D_IsZ3-BUNY"]) is None

    final = os.path.join(temp_dir, "youtube_D_IsZ3-BUNY.webm")
    with open(final, "wb") as f:
        f.write(b"\x00" * 32)
    assert provider.find_cached_file(["D_IsZ3-BUNY"]) == final


@pytest.mark.asyncio
async def test_concurrent_downloads_of_same_video_run_once(temp_dir, fake_ydl):
    import asyncio as _asyncio

    fake_ydl.result = YOUTUBE_INFO
    fake_ydl.write_file = os.path.join(temp_dir, "youtube_D_IsZ3-BUNY.m4a")
    provider = YouTubeProvider(temp_dir)

    results = await _asyncio.gather(*[
        provider.download_audio("https://www.youtube.com/watch?v=D_IsZ3-BUNY") for _ in range(3)
    ])

    assert all(ok for ok, _, _ in results)
    assert len([c for c in fake_ydl.calls if c["download"]]) == 1
    assert provider._download_locks == {}


def test_continuedl_disabled(temp_dir):
    assert YouTubeProvider(temp_dir).build_ydl_options(download=True)["continuedl"] is False
