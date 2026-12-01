"""
提供者工厂路由与缓存测试

重点验证历史数据库中真实存在的各种 URL 形式（包括整段分享文案）都能被路由到正确的提供者，
并被规范化，以保证抽卡与队列恢复不受影响。
"""

import os
import tempfile
from unittest.mock import AsyncMock, MagicMock

import pytest

from similubot.core.interfaces import AudioInfo
from similubot.provider.provider_factory import AudioProviderFactory


@pytest.fixture
def factory():
    with tempfile.TemporaryDirectory() as temp_dir:
        yield AudioProviderFactory(temp_dir, config=MagicMock())


@pytest.mark.parametrize(
    "text, provider_name, normalized",
    [
        ("!music https://youtu.be/D_IsZ3-BUNY", "YouTube", "https://www.youtube.com/watch?v=D_IsZ3-BUNY"),
        ("https://www.youtube.com/watch?v=jdf3gxFP0F8⁠", "YouTube", "https://www.youtube.com/watch?v=jdf3gxFP0F8"),
        ("youtube.com/watch?v=dQw4w9WgXcQ", "YouTube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("【【官方 MV】Never Gonna Give You Up - Rick Astley】 https://www.bilibili.com/video/BV1GJ411x7h7/?share_source=copy_web&vd_source=05dab",
         "Bilibili", "https://www.bilibili.com/video/BV1GJ411x7h7"),
        ("【发如雪-哔哩哔哩】 https://b23.tv/F8cjmfB", "Bilibili", "https://b23.tv/F8cjmfB"),
        ("https://bili2233.cn/abcd123", "Bilibili", "https://bili2233.cn/abcd123"),
        ('<iframe src="//player.bilibili.com/player.html?aid=80433022&bvid=BV1GJ411x7h7&p=2"></iframe>',
         "Bilibili", "https://www.bilibili.com/video/BV1GJ411x7h7?p=2"),
        ("https://files.catbox.moe/xugifs.mp3?download=1", "Catbox", "https://files.catbox.moe/xugifs.mp3"),
        ("https://litter.catbox.moe/vjhjc5hhv3oo03sr.mp3", "Catbox", "https://litter.catbox.moe/vjhjc5hhv3oo03sr.mp3"),
        ("https://music.163.com/song?id=3339257959", "NetEase", "https://music.163.com/song?id=3339257959"),
        ("https://y.music.163.com/m/song?id=86365&userid=591968742&dlt=0846#?thirdfrom=wx",
         "NetEase", "https://music.163.com/song?id=86365"),
        ("断线-游客j6jsyhttps://music.163.com/#/song?id=3339477211", "NetEase", "https://music.163.com/song?id=3339477211"),
        ("https://api.paugram.com/netease/?id=86365", "NetEase", "https://music.163.com/song?id=86365"),
        ('<iframe src="//music.163.com/outchain/player?type=2&id=2741141448&auto=1&height=66"></iframe>',
         "NetEase", "https://music.163.com/song?id=2741141448"),
        ("分享HOYO-MiX的单曲《琴弦呀》: https://163cn.tv/bmdNXVAX (来自@网易云音乐)", "NetEase", "https://163cn.tv/bmdNXVAX"),
    ],
)
def test_resolve_input_routes_real_world_inputs(factory, text, provider_name, normalized):
    url, provider = factory.resolve_input(text)
    assert provider is not None and provider.name == provider_name
    assert url == normalized
    assert factory.is_supported_url(text)
    assert factory.detect_provider_for_url(text) is provider


@pytest.mark.parametrize(
    "text",
    [
        "https://t1.kugou.com/2PLaLf6G7V3",
        "《Mr. Broken Heart》@汽水音乐 https://qishui.douyin.com/s/i4doQQEj/",
        '<iframe src="//music.163.com/outchain/player?type=0&id=123"></iframe>',  # 歌单不是单曲
        "周杰伦 晴天",
        "",
        # “网易云直链”必须真的是 music.126.net 主机，不能借子串让机器人请求内网/任意地址
        "http://127.0.0.1:8080/admin/music.126.net/x.mp3",
        "http://169.254.169.254/latest/meta-data/?x=a.music.126.net/a.mp3",
        "https://music.126.net.evil.com/x.mp3",
        "https://www.youtube.com/embed/videoseries?list=PL123",
    ],
)
def test_resolve_input_rejects_unsupported(factory, text):
    assert factory.resolve_input(text) == (None, None)
    assert not factory.is_supported_url(text)


@pytest.mark.asyncio
async def test_extract_unsupported_returns_reason(factory):
    assert await factory.extract_audio_info_detailed("https://t1.kugou.com/x") == (None, "不支持的链接")


@pytest.mark.asyncio
async def test_metadata_cache_avoids_second_extraction(factory):
    youtube = factory.get_provider_by_name("youtube")
    info = AudioInfo(title="t", duration=10, url="https://www.youtube.com/watch?v=D_IsZ3-BUNY", uploader="u")
    youtube.extract_audio_info_detailed = AsyncMock(return_value=(info, None))

    first, error = await factory.extract_audio_info_detailed("https://youtu.be/D_IsZ3-BUNY?si=abc")
    second = await factory.extract_audio_info("https://www.youtube.com/watch?v=D_IsZ3-BUNY&list=RD")

    assert error is None
    assert first == info and second == info
    assert first is not info and second is not first  # 返回副本，避免队列间共享可变对象
    youtube.extract_audio_info_detailed.assert_awaited_once_with("https://www.youtube.com/watch?v=D_IsZ3-BUNY")


@pytest.mark.asyncio
async def test_metadata_cache_does_not_store_failures(factory):
    youtube = factory.get_provider_by_name("youtube")
    youtube.extract_audio_info_detailed = AsyncMock(return_value=(None, "视频不可用"))

    assert await factory.extract_audio_info_detailed("https://youtu.be/D_IsZ3-BUNY") == (None, "视频不可用")
    assert await factory.extract_audio_info_detailed("https://youtu.be/D_IsZ3-BUNY") == (None, "视频不可用")
    assert youtube.extract_audio_info_detailed.await_count == 2


@pytest.mark.asyncio
async def test_metadata_cache_expires(factory, monkeypatch):
    youtube = factory.get_provider_by_name("youtube")
    info = AudioInfo(title="t", duration=10, url="https://www.youtube.com/watch?v=D_IsZ3-BUNY", uploader="u")
    youtube.extract_audio_info_detailed = AsyncMock(return_value=(info, None))

    clock = [1000.0]
    monkeypatch.setattr("similubot.provider.provider_factory.time.monotonic", lambda: clock[0])
    await factory.extract_audio_info("https://youtu.be/D_IsZ3-BUNY")
    clock[0] += factory.METADATA_CACHE_TTL + 1
    await factory.extract_audio_info("https://youtu.be/D_IsZ3-BUNY")
    assert youtube.extract_audio_info_detailed.await_count == 2


@pytest.mark.asyncio
async def test_download_routes_normalized_url(factory):
    bilibili = factory.get_provider_by_name("bilibili")
    bilibili.download_audio = AsyncMock(return_value=(True, MagicMock(), None))

    await factory.download_audio("【标题】 https://www.bilibili.com/video/BV1vb4y1R71i?t=225.2&p=2")
    bilibili.download_audio.assert_awaited_once_with("https://www.bilibili.com/video/BV1vb4y1R71i?p=2", None)

    assert await factory.download_audio("https://t1.kugou.com/x") == (False, None, "不支持的URL格式")



def test_netease_cdn_direct_link_still_supported(factory):
    url, provider = factory.resolve_input("https://m801.music.126.net/20261201/abc/obj/x.mp3?vuutv=1")
    assert provider is not None and provider.name == "NetEase"


@pytest.mark.asyncio
async def test_bilibili_page_survives_timestamp_param(factory):
    url, provider = factory.resolve_input("https://www.bilibili.com/video/BV1xx411c7mD?p=2&timestamp=1700000000")
    assert provider.name == "Bilibili"
    assert url == "https://www.bilibili.com/video/BV1xx411c7mD?p=2"


@pytest.mark.asyncio
async def test_unexpected_download_exception_is_not_shown_to_users(factory):
    youtube = factory.get_provider_by_name("youtube")

    async def boom(url, progress_callback=None):
        raise RuntimeError("/root/github/Odysseia-Similu/temp/secret: Permission denied")

    youtube._download_audio_impl = boom
    ok, _, error = await factory.download_audio("https://youtu.be/D_IsZ3-BUNY")
    assert not ok and error == "YouTube 音频下载失败"


# ----------------------------------------------------------------------
# M2：缓存与运维挂载点
# ----------------------------------------------------------------------

@pytest.mark.parametrize(
    "text, expected",
    [
        ("https://youtu.be/D_IsZ3-BUNY?si=x", ["youtube_D_IsZ3-BUNY."]),
        ("https://www.bilibili.com/video/BV1GJ411x7h7", ["bilibili_BV1GJ411x7h7.", "bilibili_BV1GJ411x7h7_p1."]),
        ("https://www.bilibili.com/video/BV1GJ411x7h7?p=3", ["bilibili_BV1GJ411x7h7_p3."]),
        ("https://b23.tv/F8cjmfB", []),  # 短链在解析前无法确定视频 ID
        ("https://music.163.com/song?id=86365", ["netease_86365_"]),
        ("https://files.catbox.moe/xugifs.mp3?download=1", ["catbox_files_xugifs.mp3"]),
        ("https://litter.catbox.moe/vjhjc5hhv3oo03sr.mp3", ["catbox_litter_vjhjc5hhv3oo03sr.mp3"]),
        ("https://t1.kugou.com/x", []),
    ],
)
def test_cache_file_prefixes(factory, text, expected):
    assert factory.cache_file_prefixes(text) == expected


def test_netease_direct_link_prefix_matches_download_path(factory):
    netease = factory.get_provider_by_name("netease")
    url = "https://m801.music.126.net/20261201/abc/obj/x.mp3?vuutv=1"
    prefixes = factory.cache_file_prefixes(url)
    assert len(prefixes) == 1 and prefixes[0].startswith("netease_direct_")
    assert prefixes[0] == os.path.basename(netease._direct_file_path(url))


@pytest.mark.asyncio
async def test_file_observer_sees_downloads_extracts_and_cache_hits(factory):
    seen = []
    factory.set_file_observer(seen.append)
    catbox = factory.get_provider_by_name("catbox")
    info = AudioInfo(title="t", duration=10, url="https://files.catbox.moe/abc123.mp3", uploader="u",
                     file_path="/tmp/catbox_files_abc123.mp3")
    catbox.extract_audio_info_detailed = AsyncMock(return_value=(info, None))
    catbox.download_audio = AsyncMock(return_value=(True, info, None))

    await factory.extract_audio_info_detailed("https://files.catbox.moe/abc123.mp3")
    await factory.extract_audio_info_detailed("https://files.catbox.moe/abc123.mp3")  # 元数据缓存命中
    await factory.download_audio("https://files.catbox.moe/abc123.mp3")

    assert seen == ["/tmp/catbox_files_abc123.mp3"] * 3


@pytest.mark.asyncio
async def test_file_observer_not_called_on_failure_or_without_file(factory):
    seen = []
    factory.set_file_observer(seen.append)
    youtube = factory.get_provider_by_name("youtube")
    youtube.download_audio = AsyncMock(return_value=(False, None, "x"))
    youtube.extract_audio_info_detailed = AsyncMock(
        return_value=(AudioInfo(title="t", duration=1, url="https://www.youtube.com/watch?v=D_IsZ3-BUNY", uploader="u"), None)
    )
    await factory.download_audio("https://youtu.be/D_IsZ3-BUNY")
    await factory.extract_audio_info_detailed("https://youtu.be/D_IsZ3-BUNY")
    assert seen == []


def test_operation_listener_is_installed_on_all_base_providers(factory):
    listener = MagicMock()
    factory.set_operation_listener(listener)
    for name in ("youtube", "bilibili", "netease", "catbox", "soundcloud"):
        assert factory.get_provider_by_name(name).operation_listener is listener
