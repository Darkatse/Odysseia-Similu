"""
Catbox 集成测试

覆盖点歌（提取信息时下载）与播放（PlaybackEngine 通过 download_audio(song.url) 取本地文件）
两个阶段的衔接，以及经由 AudioProviderFactory 的完整调用路径。
网络请求全部指向本地模拟服务器（见 tests/test_catbox_provider.py）。
"""

import os
from unittest.mock import MagicMock

import pytest

from similubot.provider.provider_factory import AudioProviderFactory
from tests.test_catbox_provider import (  # noqa: F401  (catbox_server 是 fixture)
    LocalCatboxProvider,
    catbox_server,
    local_request_url,
    make_wav,
)


@pytest.fixture
def temp_dir(tmp_path):
    path = tmp_path / "temp"
    path.mkdir()
    return str(path)


@pytest.fixture
def provider(temp_dir, catbox_server):
    return LocalCatboxProvider(temp_dir, catbox_server.base_url)


@pytest.fixture
def factory(temp_dir, catbox_server, monkeypatch):
    factory = AudioProviderFactory(temp_dir, config=MagicMock())
    catbox = factory.get_provider_by_name('catbox')
    monkeypatch.setattr(catbox, '_request_url', lambda url: local_request_url(catbox_server.base_url, url))
    return factory


class TestEnqueueThenPlay:

    @pytest.mark.asyncio
    async def test_litterbox_song_still_plays_after_link_expires(self, provider, catbox_server):
        catbox_server.files["/litter/q1w2e3.wav"] = make_wav(12)

        # 点歌：下载到本地
        info, error = await provider.extract_audio_info_detailed("https://litter.catbox.moe/q1w2e3.wav")
        assert error is None
        assert os.path.isfile(info.file_path)

        # 排队期间临时链接过期
        catbox_server.status["/litter/q1w2e3.wav"] = 404
        requests_before = len(catbox_server.range_requests) + len(catbox_server.full_requests)

        # 播放：PlaybackEngine 使用 song.url（即 info.url）调用 download_audio
        success, played, error = await provider.download_audio(info.url)

        assert success is True
        assert error is None
        assert played.file_path == info.file_path
        assert played.duration == 12
        assert len(catbox_server.range_requests) + len(catbox_server.full_requests) == requests_before

    @pytest.mark.asyncio
    async def test_redownloads_after_local_file_was_cleaned_up(self, provider, catbox_server):
        catbox_server.files["/files/a1b2c3.wav"] = make_wav(5)

        info, error = await provider.extract_audio_info_detailed("https://files.catbox.moe/a1b2c3.wav")
        assert error is None
        os.remove(info.file_path)  # 例如跳过歌曲时 PlaybackEngine 清理了文件

        success, played, error = await provider.download_audio(info.url)

        assert success is True
        assert os.path.isfile(played.file_path)
        assert catbox_server.full_requests == ["/files/a1b2c3.wav", "/files/a1b2c3.wav"]

    @pytest.mark.asyncio
    async def test_expired_link_without_local_file_reports_reason(self, provider, catbox_server):
        catbox_server.files["/litter/z9y8x7.wav"] = make_wav(5)

        info, error = await provider.extract_audio_info_detailed("https://litter.catbox.moe/z9y8x7.wav")
        assert error is None
        os.remove(info.file_path)
        catbox_server.status["/litter/z9y8x7.wav"] = 404

        success, played, error = await provider.download_audio(info.url)

        assert success is False
        assert played is None
        assert "临时链接已过期" in error


class TestFactoryIntegration:

    @pytest.mark.parametrize("text", [
        "https://files.catbox.moe/abc123.mp3",
        "https://litter.catbox.moe/abc123.wav",
        "https://catbox.moe/abc123.flac",
    ])
    def test_factory_routes_catbox_urls(self, factory, text):
        provider = factory.detect_provider_for_url(text)
        assert provider is not None
        assert provider.name == "Catbox"

    def test_factory_does_not_route_lookalike_hosts(self, factory):
        provider = factory.detect_provider_for_url("https://catbox.moe.evil.com/abc123.mp3")
        assert provider is None or provider.name != "Catbox"

    @pytest.mark.asyncio
    async def test_extract_and_download_through_factory(self, factory, catbox_server, temp_dir):
        catbox_server.files["/litter/k8j7h6.wav"] = make_wav(9)

        info, error = await factory.extract_audio_info_detailed("https://litter.catbox.moe/k8j7h6.wav?src=share")

        assert error is None
        assert info.url == "https://litter.catbox.moe/k8j7h6.wav"
        assert info.duration == 9
        assert info.file_path == os.path.join(temp_dir, "catbox_litter_k8j7h6.wav")

        catbox_server.status["/litter/k8j7h6.wav"] = 404
        success, played, error = await factory.download_audio(info.url)

        assert success is True
        assert played.file_path == info.file_path

    @pytest.mark.asyncio
    async def test_factory_surfaces_catbox_reason(self, factory, catbox_server):
        catbox_server.files["/files/empty9.mp3"] = b""

        info, error = await factory.extract_audio_info_detailed("https://files.catbox.moe/empty9.mp3")

        assert info is None
        assert "0 字节" in error
