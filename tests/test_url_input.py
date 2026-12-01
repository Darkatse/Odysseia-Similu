"""
用户输入链接预处理测试

样本全部来自生产日志与历史数据库中用户真实发送过的内容。
"""

import pytest

from similubot.utils.url_input import clean_text, extract_search_hint, extract_urls, looks_like_url_input


@pytest.mark.parametrize(
    "text, expected",
    [
        # 网易云分享文案 + 163cn 短链
        ("分享HOYO-MiX的单曲《琴弦呀，琴弦 O Strings, My Strings》: https://163cn.tv/bmdNXVAX (来自@网易云音乐)",
         ["https://163cn.tv/bmdNXVAX"]),
        # B站分享文案 + b23 短链（标题内含全角标点和特殊字体）
        ("【【𝐇𝐢-𝐑𝐞𝐬无损音质】｜《发如雪》- 周杰伦 -‘你发如雪’-哔哩哔哩】 https://b23.tv/F8cjmfB",
         ["https://b23.tv/F8cjmfB"]),
        # 标题与链接之间无空格
        ("【deepseek翻唱《One Last Kiss》感谢】https://www.bilibili.com/video/BV1iR1TzmEis?vd_source=873fd6",
         ["https://www.bilibili.com/video/BV1iR1TzmEis?vd_source=873fd6"]),
        # 网易云 iframe 外链播放器（协议相对地址）
        ('<iframe frameborder="no" width=330 height=86 '
         'src="//music.163.com/outchain/player?type=2&id=2741141448&auto=1&height=66"></iframe>',
         ["https://music.163.com/outchain/player?type=2&id=2741141448&auto=1&height=66"]),
        # B站 iframe（未闭合）
        ('<iframe src="//player.bilibili.com/player.html?isOutside=true&aid=80433022&bvid=BV1GJ411x7h7&p=1" scrolling="no"',
         ["https://player.bilibili.com/player.html?isOutside=true&aid=80433022&bvid=BV1GJ411x7h7&p=1"]),
        # 末尾零宽连接符 U+2060
        ("https://www.youtube.com/watch?v=jdf3gxFP0F8⁠", ["https://www.youtube.com/watch?v=jdf3gxFP0F8"]),
        ("https://www.bilibili.com/video/BV1BJ411g7AE/⁠", ["https://www.bilibili.com/video/BV1BJ411g7AE/"]),
        # 文字与链接粘连
        ("断线-游客j6jsyhttps://music.163.com/#/song?id=3339477211", ["https://music.163.com/#/song?id=3339477211"]),
        # 旧命令前缀
        ("!music https://youtu.be/7349tcyyE-c?si=puxsvmVPKmrVewSe", ["https://youtu.be/7349tcyyE-c?si=puxsvmVPKmrVewSe"]),
        # 缺少协议头
        ("youtube.com/watch?v=dQw4w9WgXcQ", ["https://youtube.com/watch?v=dQw4w9WgXcQ"]),
        # 括号包裹
        ("(https://files.catbox.moe/abc123.mp3)", ["https://files.catbox.moe/abc123.mp3"]),
        # HTML 实体
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&amp;t=10", ["https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10"]),
        # 多个链接按出现顺序、去重
        ("a https://youtu.be/aaaaaaaaaaa b https://b23.tv/xyz https://youtu.be/aaaaaaaaaaa",
         ["https://youtu.be/aaaaaaaaaaa", "https://b23.tv/xyz"]),
        # 普通参数中的 & 不能被当作 HTML 实体（&timestamp 曾被解码成 ×tamp）
        ("https://www.bilibili.com/video/BV1xx411c7mD?p=2&timestamp=1700000000&unique_k=abc",
         ["https://www.bilibili.com/video/BV1xx411c7mD?p=2&timestamp=1700000000&unique_k=abc"]),
        # 链接后直接跟中文
        ("https://b23.tv/abc123来自哔哩哔哩", ["https://b23.tv/abc123"]),
        ("https://files.catbox.moe/abc123.mp3这首好听", ["https://files.catbox.moe/abc123.mp3"]),
        # 纯文字
        ("周杰伦 晴天", []),
        ("", []),
        (None, []),
        # 仅域名不算资源链接
        ("我在用 youtube.com 听歌", []),
    ],
)
def test_extract_urls_real_world_samples(text, expected):
    assert extract_urls(text) == expected


def test_clean_text_removes_invisible_characters():
    assert clean_text("​https://x.y/⁠﻿ ") == "https://x.y/"
    assert clean_text(None) == ""


@pytest.mark.parametrize(
    "text, expected",
    [
        ('《Mr. "Broken Heart"》@汽水音乐 https://qishui.douyin.com/s/i4doQQEj/', 'Mr. "Broken Heart"'),
        ("分享Famishin的单曲《恋ひ恋ふ縁》: https://t1.kugou.com/2PLaLf6G7V3 (来自@酷狗音乐)", "恋ひ恋ふ縁"),
        ("晴天 周杰伦 https://t1.kugou.com/2PLaLf6G7V3", "晴天 周杰伦"),
        ("https://t1.kugou.com/2PLaLf6G7V3", None),
        ('<iframe src="//example.com/player?id=1" scrolling="no"', None),
    ],
)
def test_extract_search_hint(text, expected):
    assert extract_search_hint(text) == expected


def test_looks_like_url_input():
    assert looks_like_url_input("看看这个 https://example.com/a")
    assert not looks_like_url_input("只是歌名")
