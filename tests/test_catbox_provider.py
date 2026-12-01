"""
Catbox 提供者单元测试

不访问真实网络：在 127.0.0.1 上运行一个模拟 Catbox 行为的 aiohttp 服务器，
并通过覆盖 `_request_url` 把 Catbox 链接映射到本地服务器。
"""

import asyncio
import io
import os
import re
import socket
import time
import wave
from typing import Dict, List, Optional, Set
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from aiohttp import web

from similubot.provider.catbox_provider import CatboxProvider, detect_truncation
from similubot.provider.errors import ErrorKind


# ----------------------------------------------------------------------
# 测试工具
# ----------------------------------------------------------------------

def make_wav(seconds: float, rate: int = 8000, title: Optional[str] = None,
             artist: Optional[str] = None, scratch_dir: Optional[str] = None) -> bytes:
    """生成单声道 8 位 WAV 数据（码率 = rate * 8 bit/s），可选写入 ID3 标签"""
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(rate)
        w.writeframes(bytes([128]) * int(rate * seconds))
    data = buf.getvalue()

    if title or artist:
        from mutagen.id3 import TIT2, TPE1
        from mutagen.wave import WAVE

        assert scratch_dir, "写入标签需要 scratch_dir"
        path = os.path.join(scratch_dir, f"tagged_{time.monotonic_ns()}.wav")
        with open(path, 'wb') as f:
            f.write(data)
        audio = WAVE(path)
        audio.add_tags()
        if title:
            audio.tags.add(TIT2(encoding=3, text=[title]))
        if artist:
            audio.tags.add(TPE1(encoding=3, text=[artist]))
        audio.save()
        with open(path, 'rb') as f:
            data = f.read()
        os.remove(path)

    return data


class FakeCatbox:
    """
    模拟 Catbox 的 HTTP 行为

    - HEAD 对任意路径返回 200 + Content-Length 0（与真实 Catbox 一致）
    - 带 Range 的 GET：存在 → 206 + Content-Range；空文件 → 200 + Content-Length 0；不存在 → 404
    - 不带 Range 的 GET：返回完整内容
    路径形如 `/files/<name>.<ext>` 或 `/litter/<name>.<ext>`。
    """

    def __init__(self):
        self.files: Dict[str, bytes] = {}
        self.status: Dict[str, int] = {}
        self.claimed_total: Dict[str, int] = {}
        self.full_body: Dict[str, bytes] = {}
        self.ignore_range: Set[str] = set()
        self.head_requests: List[str] = []
        self.range_requests: List[str] = []
        self.full_requests: List[str] = []
        self.base_url = ""

    async def handle(self, request: web.Request) -> web.StreamResponse:
        path = request.path

        if request.method == 'HEAD':
            self.head_requests.append(path)
            return web.Response(status=200, headers={'Content-Length': '0'})

        range_header = request.headers.get('Range')
        if range_header:
            self.range_requests.append(path)
        else:
            self.full_requests.append(path)

        if path in self.status:
            return web.Response(status=self.status[path])
        if path not in self.files:
            return web.Response(status=404, text="404 Not Found")

        data = self.files[path]
        if range_header and data and path not in self.ignore_range:
            match = re.fullmatch(r'bytes=(\d+)-(\d+)', range_header)
            start, end = int(match.group(1)), int(match.group(2))
            total = self.claimed_total.get(path, len(data))
            return web.Response(
                status=206,
                body=data[start:end + 1],
                headers={'Content-Range': f'bytes {start}-{end}/{total}'},
            )

        body = self.full_body.get(path, data) if not range_header else data
        return web.Response(status=200, body=body)


def local_request_url(base_url: str, url: str) -> str:
    """把公开的 Catbox 链接映射到本地模拟服务器上的路径"""
    parts = urlsplit(url)
    tag = 'litter' if parts.netloc.lower().startswith('litter.') else 'files'
    return f"{base_url}/{tag}{parts.path}"


class LocalCatboxProvider(CatboxProvider):
    """把 Catbox 请求映射到本地模拟服务器，并记录操作结果"""

    def __init__(self, temp_dir: str, base_url: str):
        super().__init__(temp_dir)
        self.base_url = base_url
        self.results: List[tuple] = []

    def _request_url(self, url: str) -> str:
        return local_request_url(self.base_url, url)

    def _on_operation_result(self, operation, url, success, kind=None, detail=None):
        self.results.append((operation, success, kind))


@pytest_asyncio.fixture
async def catbox_server():
    fake = FakeCatbox()
    app = web.Application()
    app.router.add_route('*', '/{tail:.*}', fake.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = runner.addresses[0][1]
    fake.base_url = f"http://127.0.0.1:{port}"
    try:
        yield fake
    finally:
        await runner.cleanup()


@pytest.fixture
def temp_dir(tmp_path):
    path = tmp_path / "temp"
    path.mkdir()
    return str(path)


@pytest.fixture
def scratch_dir(tmp_path):
    path = tmp_path / "scratch"
    path.mkdir()
    return str(path)


@pytest.fixture
def provider(temp_dir, catbox_server):
    return LocalCatboxProvider(temp_dir, catbox_server.base_url)


def temp_files(temp_dir: str) -> List[str]:
    return sorted(os.listdir(temp_dir))


# ----------------------------------------------------------------------
# URL 识别与规范化
# ----------------------------------------------------------------------

class TestUrlHandling:

    @pytest.mark.parametrize("url", [
        "https://files.catbox.moe/abc123.mp3",
        "https://litter.catbox.moe/x1y2z3.wav",
        "https://catbox.moe/abc123.ogg",
        "https://www.catbox.moe/abc123.flac",
        "http://files.catbox.moe/abc123.m4a",
        "https://files.catbox.moe/abc123.MP3",
        "https://files.catbox.moe/abc123.Opus",
        "https://files.catbox.moe/my_song-01.aac",
        "https://files.catbox.moe/abc123.mp3?download=1",
        "https://files.catbox.moe/abc123.mp3#t=30",
        "https://files.catbox.moe/abc123.oga",
        "https://files.catbox.moe/abc123.wma",
        "https://files.catbox.moe/abc123.webm",
        "https://files.catbox.moe/abc123.mp4",
        "  https://files.catbox.moe/abc123.mp3  ",
    ])
    def test_accepts_catbox_audio_urls(self, temp_dir, url):
        assert CatboxProvider(temp_dir).is_supported_url(url)

    @pytest.mark.parametrize("url", [
        "",
        None,
        "not a url",
        "https://files.catbox.moe/",
        "https://files.catbox.moe/abc123",
        "https://files.catbox.moe/abc123.txt",
        "https://files.catbox.moe/abc123.png",
        "https://files.catbox.moe/dir/abc123.mp3",
        "https://files.catbox.moe/abc.123.mp3",
        "https://catbox.moe.evil.com/abc123.mp3",
        "https://files.catbox.moe.evil.com/abc123.mp3",
        "https://evilcatbox.moe/abc123.mp3",
        "https://files.catbox.moe@evil.com/abc123.mp3",
        "https://example.com/files.catbox.moe/abc123.mp3",
        "https://cdn.catbox.moe/abc123.mp3",
        "ftp://files.catbox.moe/abc123.mp3",
        "听这个 https://files.catbox.moe/abc123.mp3",
        "https://files.catbox.moe/abc123.mp3 好听",
        "https://www.youtube.com/watch?v=abc123",
    ])
    def test_rejects_other_urls(self, temp_dir, url):
        assert not CatboxProvider(temp_dir).is_supported_url(url)

    @pytest.mark.parametrize("url, expected", [
        ("https://files.catbox.moe/abc123.mp3", "https://files.catbox.moe/abc123.mp3"),
        ("https://files.catbox.moe/abc123.mp3?download=1&x=2", "https://files.catbox.moe/abc123.mp3"),
        ("https://litter.catbox.moe/abc123.MP3#frag", "https://litter.catbox.moe/abc123.MP3"),
        ("https://files.catbox.moe/AbC123.mp3?", "https://files.catbox.moe/AbC123.mp3"),
    ])
    def test_normalize_url(self, temp_dir, url, expected):
        provider = CatboxProvider(temp_dir)
        assert provider.normalize_url(url) == expected

    def test_provider_identity(self, temp_dir):
        provider = CatboxProvider(temp_dir)
        assert provider.name == "Catbox"
        assert not hasattr(provider, "_estimate_duration_from_size")


# ----------------------------------------------------------------------
# 截断检测
# ----------------------------------------------------------------------

class TestDetectTruncation:

    def test_truncated_upload_from_production(self):
        # 483 KB 的文件，MP3 头声明 352 秒 / 320 kbps
        actual = detect_truncation(483 * 1024, 352.0, 320000)
        assert actual is not None
        assert 11 < actual < 13

    def test_complete_file(self):
        size = int(352 * 320000 / 8)
        assert detect_truncation(size, 352.0, 320000) is None

    def test_slightly_smaller_file_is_not_truncated(self):
        size = int(0.6 * 200 * 128000 / 8)
        assert detect_truncation(size, 200.0, 128000) is None

    def test_short_audio_is_skipped(self):
        assert detect_truncation(1000, 30.0, 320000) is None

    def test_unknown_bitrate_is_skipped(self):
        assert detect_truncation(1000, 300.0, 0) is None


# ----------------------------------------------------------------------
# 探测失败
# ----------------------------------------------------------------------

class TestProbeErrors:

    @pytest.mark.asyncio
    async def test_missing_file(self, provider, catbox_server, temp_dir):
        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/nothere.mp3")

        assert info is None
        assert "Catbox 文件不存在或已过期" in error
        assert "临时链接" not in error
        assert provider.results[-1] == ("extract", False, ErrorKind.CONTENT)
        assert catbox_server.full_requests == []
        assert catbox_server.head_requests == []
        assert temp_files(temp_dir) == []

    @pytest.mark.asyncio
    async def test_expired_litterbox_file(self, provider):
        info, error = await provider.extract_audio_info_detailed("https://litter.catbox.moe/gone12.wav")

        assert info is None
        assert "Catbox 文件不存在或已过期" in error
        assert "临时链接已过期" in error

    @pytest.mark.asyncio
    async def test_gone_status(self, provider, catbox_server):
        catbox_server.files["/files/gone.mp3"] = b"x" * 100
        catbox_server.status["/files/gone.mp3"] = 410

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/gone.mp3")

        assert info is None
        assert "不存在或已过期" in error

    @pytest.mark.asyncio
    async def test_unexpected_status(self, provider, catbox_server):
        catbox_server.files["/files/blocked.mp3"] = b"x" * 100
        catbox_server.status["/files/blocked.mp3"] = 403

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/blocked.mp3")

        assert info is None
        assert "403" in error
        assert provider.results[-1] == ("extract", False, ErrorKind.ENVIRONMENT)

    @pytest.mark.asyncio
    async def test_empty_file(self, provider, catbox_server, temp_dir):
        catbox_server.files["/files/empty1.mp3"] = b""

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/empty1.mp3")

        assert info is None
        assert "0 字节" in error
        assert "重新上传" in error
        assert provider.results[-1] == ("extract", False, ErrorKind.CONTENT)
        assert catbox_server.full_requests == []
        assert temp_files(temp_dir) == []

    @pytest.mark.asyncio
    async def test_tiny_file(self, provider, catbox_server, temp_dir):
        catbox_server.files["/files/tiny01.mp3"] = b"ID3" + b"\0" * 4093

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/tiny01.mp3")

        assert info is None
        assert "过小" in error
        assert "4096" in error
        assert catbox_server.full_requests == []
        assert temp_files(temp_dir) == []

    @pytest.mark.asyncio
    async def test_oversize_file(self, provider, catbox_server, temp_dir):
        catbox_server.files["/files/huge01.flac"] = b"x" * 1024
        catbox_server.claimed_total["/files/huge01.flac"] = 300 * 1024 * 1024

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/huge01.flac")

        assert info is None
        assert "过大" in error
        assert "200 MB" in error
        assert catbox_server.full_requests == []
        assert temp_files(temp_dir) == []

    @pytest.mark.asyncio
    async def test_connection_error(self, temp_dir):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        provider = LocalCatboxProvider(temp_dir, f"http://127.0.0.1:{port}")

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/abc123.mp3")

        assert info is None
        assert "无法连接 Catbox" in error
        assert provider.results[-1] == ("extract", False, ErrorKind.NETWORK)

    @pytest.mark.asyncio
    async def test_unsupported_url(self, provider):
        info, error = await provider.extract_audio_info_detailed("https://example.com/abc.mp3")

        assert info is None
        assert "Catbox" in error


# ----------------------------------------------------------------------
# 下载与解析
# ----------------------------------------------------------------------

class TestDownload:

    @pytest.mark.asyncio
    async def test_successful_download(self, provider, catbox_server, temp_dir):
        data = make_wav(20)
        catbox_server.files["/files/song01.wav"] = data

        info, error = await provider.extract_audio_info_detailed(
            "https://files.catbox.moe/song01.wav?download=1"
        )

        assert error is None
        expected_path = os.path.join(temp_dir, "catbox_files_song01.wav")
        assert info.file_path == expected_path
        assert os.path.isfile(expected_path)
        assert temp_files(temp_dir) == ["catbox_files_song01.wav"]
        assert info.duration == 20
        assert info.title == "song01"
        assert info.uploader == "Catbox"
        assert info.url == "https://files.catbox.moe/song01.wav"
        assert info.file_size == len(data)
        assert info.file_format == "wav"
        assert catbox_server.head_requests == []
        assert catbox_server.range_requests == ["/files/song01.wav"]
        assert catbox_server.full_requests == ["/files/song01.wav"]

    @pytest.mark.asyncio
    async def test_litterbox_file_name_and_uppercase_ext(self, provider, catbox_server, temp_dir):
        catbox_server.files["/litter/tmp9xk.WAV"] = make_wav(5)

        info, error = await provider.extract_audio_info_detailed("https://litter.catbox.moe/tmp9xk.WAV")

        assert error is None
        assert info.file_path == os.path.join(temp_dir, "catbox_litter_tmp9xk.wav")
        assert info.file_format == "wav"
        assert info.duration == 5

    @pytest.mark.asyncio
    async def test_tags_are_used(self, provider, catbox_server, scratch_dir):
        catbox_server.files["/files/tagged.wav"] = make_wav(
            3, title="测试歌曲", artist="测试歌手", scratch_dir=scratch_dir
        )

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/tagged.wav")

        assert error is None
        assert info.title == "测试歌曲"
        assert info.uploader == "测试歌手"

    @pytest.mark.asyncio
    async def test_server_ignoring_range(self, provider, catbox_server):
        catbox_server.files["/files/norange.wav"] = make_wav(4)
        catbox_server.ignore_range.add("/files/norange.wav")

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/norange.wav")

        assert error is None
        assert info.duration == 4

    @pytest.mark.asyncio
    async def test_existing_complete_file_is_reused(self, provider, catbox_server):
        catbox_server.files["/files/reuse1.wav"] = make_wav(6)
        url = "https://files.catbox.moe/reuse1.wav"

        first, error = await provider.extract_audio_info_detailed(url)
        assert error is None
        second, error = await provider.extract_audio_info_detailed(url)
        assert error is None

        assert second.file_path == first.file_path
        assert catbox_server.full_requests == ["/files/reuse1.wav"]
        assert len(catbox_server.range_requests) == 2

    @pytest.mark.asyncio
    async def test_existing_file_with_wrong_size_is_redownloaded(self, provider, catbox_server, temp_dir):
        data = make_wav(6)
        catbox_server.files["/files/stale1.wav"] = data
        with open(os.path.join(temp_dir, "catbox_files_stale1.wav"), 'wb') as f:
            f.write(data[:20000])

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/stale1.wav")

        assert error is None
        assert info.file_size == len(data)
        assert catbox_server.full_requests == ["/files/stale1.wav"]

    @pytest.mark.asyncio
    async def test_download_audio_uses_local_file(self, provider, catbox_server):
        catbox_server.files["/files/local1.wav"] = make_wav(7)
        url = "https://files.catbox.moe/local1.wav"

        info, error = await provider.extract_audio_info_detailed(url)
        assert error is None
        requests_before = (len(catbox_server.range_requests), len(catbox_server.full_requests))

        success, downloaded, error = await provider.download_audio(url)

        assert success is True
        assert error is None
        assert downloaded.file_path == info.file_path
        assert downloaded.duration == 7
        assert (len(catbox_server.range_requests), len(catbox_server.full_requests)) == requests_before

    @pytest.mark.asyncio
    async def test_download_audio_without_local_file(self, provider, catbox_server):
        catbox_server.files["/files/fresh1.wav"] = make_wav(8)

        success, info, error = await provider.download_audio("https://files.catbox.moe/fresh1.wav")

        assert success is True
        assert error is None
        assert info.duration == 8
        assert os.path.isfile(info.file_path)
        assert catbox_server.full_requests == ["/files/fresh1.wav"]

    @pytest.mark.asyncio
    async def test_validate_audio_file_compat(self, provider, catbox_server):
        catbox_server.files["/files/compat.wav"] = make_wav(3)

        success, info, error = await provider.validate_audio_file("https://files.catbox.moe/compat.wav")
        assert success is True
        assert info.duration == 3

        success, info, error = await provider.validate_audio_file("https://files.catbox.moe/missing.wav")
        assert success is False
        assert info is None
        assert "不存在或已过期" in error

    @pytest.mark.asyncio
    async def test_concurrent_requests_download_once(self, provider, catbox_server):
        catbox_server.files["/files/same01.wav"] = make_wav(10)
        url = "https://files.catbox.moe/same01.wav"

        results = await asyncio.gather(*(provider.extract_audio_info_detailed(url) for _ in range(4)))

        assert all(error is None for _, error in results)
        assert len({info.file_path for info, _ in results}) == 1
        assert catbox_server.full_requests == ["/files/same01.wav"]
        assert provider._file_locks == {}

    @pytest.mark.asyncio
    async def test_incomplete_download(self, provider, catbox_server, temp_dir):
        data = make_wav(10)
        catbox_server.files["/files/short1.wav"] = data
        catbox_server.full_body["/files/short1.wav"] = data[: len(data) // 2]

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/short1.wav")

        assert info is None
        assert "下载不完整" in error
        assert provider.results[-1] == ("extract", False, ErrorKind.NETWORK)
        assert temp_files(temp_dir) == []

    @pytest.mark.asyncio
    async def test_truncated_upload_is_rejected(self, provider, catbox_server, temp_dir):
        # WAV 头声明 60 秒（64 kbps），实际只有 100000 字节 ≈ 12.5 秒
        catbox_server.files["/files/trunc1.wav"] = make_wav(60)[:100000]

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/trunc1.wav")

        assert info is None
        assert "1:00" in error
        assert "0:12" in error or "0:13" in error
        assert "重新上传" in error
        assert provider.results[-1] == ("extract", False, ErrorKind.CONTENT)
        assert temp_files(temp_dir) == []

    @pytest.mark.asyncio
    async def test_undecodable_file_is_rejected(self, provider, catbox_server, temp_dir):
        catbox_server.files["/files/noise1.mp3"] = bytes(range(256)) * 200

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/noise1.mp3")

        assert info is None
        assert "无法解析音频文件，可能已损坏" in error
        assert provider.results[-1] == ("extract", False, ErrorKind.CONTENT)
        assert temp_files(temp_dir) == []

    @pytest.mark.asyncio
    async def test_corrupted_local_file_on_download_audio(self, provider, catbox_server, temp_dir):
        path = os.path.join(temp_dir, "catbox_files_broken.mp3")
        with open(path, 'wb') as f:
            f.write(b"\0" * 50000)

        success, info, error = await provider.download_audio("https://files.catbox.moe/broken.mp3")

        assert success is False
        assert "无法解析音频文件" in error
        assert not os.path.exists(path)


# ----------------------------------------------------------------------
# 临时文件清理
# ----------------------------------------------------------------------

def test_cleanup_temp_files(temp_dir):
    provider = CatboxProvider(temp_dir)
    old_time = time.time() - 48 * 3600
    for name in ("catbox_files_old.mp3", "catbox_litter_old.wav.part", "youtube_old.mp4"):
        path = os.path.join(temp_dir, name)
        with open(path, 'wb') as f:
            f.write(b"x")
        os.utime(path, (old_time, old_time))
    with open(os.path.join(temp_dir, "catbox_files_new.mp3"), 'wb') as f:
        f.write(b"x")

    assert provider.cleanup_temp_files(24) == 2
    assert temp_files(temp_dir) == ["catbox_files_new.mp3", "youtube_old.mp4"]
