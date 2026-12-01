"""
用户输入链接预处理 - 从任意文本中提取可处理的 URL

用户点歌时粘贴的内容往往不是一个干净的 URL，例如：
- 分享文案：`分享X的单曲《Y》: https://163cn.tv/xxxx (来自@网易云音乐)`
- B站分享：`【标题-哔哩哔哩】 https://b23.tv/xxxx`
- 嵌入代码：`<iframe src="//music.163.com/outchain/player?type=2&id=1&auto=1"></iframe>`
- 夹带零宽字符：`https://www.youtube.com/watch?v=xxxx\u2060`
- 文字与链接粘连：`断线-游客j6jsyhttps://music.163.com/#/song?id=1`
- 旧命令前缀或缺少协议头：`!music https://youtu.be/xxxx`、`youtube.com/watch?v=xxxx`

本模块只做纯文本处理（无网络 IO），供提供者工厂在所有入口统一调用。
"""

import re
from typing import List, Optional, Tuple

# 零宽及不可见格式字符（软连字符、零宽空格/连接符、方向标记、词连接符、BOM 等）
_INVISIBLE_RE = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")

# URL 终止字符：空白、引号、尖括号、常见中文全角标点，以及中日韩文字/全角字符
# （支持的平台链接本身都是 ASCII，分享文案里紧跟在链接后的中文不属于链接）
_URL_STOP_CHARS = (
    "\\s<>\"'`（）【】《》「」『』，。！？、；：…"
    "\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef"
)
_URL_RE = re.compile(r"https?://[^" + _URL_STOP_CHARS + r"]+", re.IGNORECASE)

# HTML 嵌入代码中的 src 属性（支持协议相对地址 //host/path）
_IFRAME_SRC_RE = re.compile(r"""src\s*=\s*["']((?:https?:)?//[^"']+)["']""", re.IGNORECASE)

# 缺少协议头时可识别的已知域名
_KNOWN_HOSTS = (
    r"youtube\.com", r"youtu\.be", r"youtube-nocookie\.com",
    r"bilibili\.com", r"b23\.tv", r"bili2233\.cn",
    r"music\.163\.com", r"163cn\.tv", r"163cn\.link",
    r"catbox\.moe", r"soundcloud\.com",
)
_SCHEMELESS_RE = re.compile(
    r"(?<![\w./:@-])((?:[a-z0-9-]+\.)*(?:" + "|".join(_KNOWN_HOSTS) + r")/[^" + _URL_STOP_CHARS + r"]*)",
    re.IGNORECASE,
)

# URL 末尾常见的误带标点
_TRAILING_PUNCT = ".,;:!?'\"）)]}>，。；：！？"

# 分享文案中的平台尾巴，用于提取搜索关键词
_PLATFORM_NOISE_RE = re.compile(
    r"[（(]\s*来自\s*@?[^）)]*[）)]"      # (来自@网易云音乐)
    r"|@\s*(?:汽水音乐|网易云音乐|QQ音乐|酷狗音乐|酷我音乐)"
    r"|[-－—]\s*哔哩哔哩"
    r"|^\s*!\s*music\b"
    r"|分享[^《】]*?的(?:单曲|歌曲|专辑|视频)\s*",
    re.IGNORECASE,
)
_BOOK_TITLE_RE = re.compile(r"《([^《》]{1,100})》")


def clean_text(text: Optional[str]) -> str:
    """
    去除不可见字符并还原 HTML 实体

    Args:
        text: 原始输入

    Returns:
        清理后的文本
    """
    if not text:
        return ""
    text = _INVISIBLE_RE.sub("", text)
    # 只还原 &amp;（嵌入代码中的转义）；不能整体 html.unescape，
    # 否则 "&timestamp=" 这类参数会被当作无分号实体 "&times" 解码成 "×tamp="
    text = text.replace("&amp;", "&").replace("&#38;", "&").replace("&#x26;", "&")
    return text.strip()


def _strip_trailing_punct(url: str) -> str:
    """剥离 URL 末尾误带的标点，同时保留成对出现的括号"""
    while url and url[-1] in _TRAILING_PUNCT:
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def _find_urls_with_spans(text: str) -> List[Tuple[int, int, str]]:
    """查找文本中的 URL 及其位置（按出现顺序）"""
    found: List[Tuple[int, int, str]] = []
    occupied: List[Tuple[int, int]] = []

    def overlaps(start: int, end: int) -> bool:
        return any(start < o_end and end > o_start for o_start, o_end in occupied)

    # 1. 嵌入代码 src
    for m in _IFRAME_SRC_RE.finditer(text):
        src = m.group(1)
        if src.startswith("//"):
            src = "https:" + src
        found.append((m.start(1), m.end(1), _strip_trailing_punct(src)))
        occupied.append((m.start(), m.end()))

    # 2. 带协议头的 URL
    for m in _URL_RE.finditer(text):
        if overlaps(m.start(), m.end()):
            continue
        found.append((m.start(), m.end(), _strip_trailing_punct(m.group(0))))
        occupied.append((m.start(), m.end()))

    # 3. 缺少协议头的已知域名
    for m in _SCHEMELESS_RE.finditer(text):
        if overlaps(m.start(), m.end()):
            continue
        url = _strip_trailing_punct(m.group(1))
        if "/" not in url.rstrip("/"):
            # 仅有域名没有路径，不视为有效资源链接
            continue
        found.append((m.start(), m.end(), "https://" + url))
        occupied.append((m.start(), m.end()))

    found.sort(key=lambda item: item[0])
    return found


def extract_urls(text: Optional[str]) -> List[str]:
    """
    从任意文本中按出现顺序提取 URL（去重）

    Args:
        text: 用户输入

    Returns:
        URL 列表，可能为空
    """
    cleaned = clean_text(text)
    if not cleaned:
        return []

    urls: List[str] = []
    for _, _, url in _find_urls_with_spans(cleaned):
        if url and url not in urls:
            urls.append(url)
    return urls


def extract_search_hint(text: Optional[str]) -> Optional[str]:
    """
    从包含（不受支持的）链接的分享文案中提取可用于搜索的关键词

    优先取《》中的内容；否则去掉链接与平台尾巴后取剩余文字。

    Args:
        text: 用户输入

    Returns:
        搜索关键词，无法提取时返回 None
    """
    cleaned = clean_text(text)
    if not cleaned:
        return None

    title = _BOOK_TITLE_RE.search(cleaned)
    if title and title.group(1).strip():
        return title.group(1).strip()

    remainder = cleaned
    for start, end, _ in sorted(_find_urls_with_spans(cleaned), key=lambda item: item[0], reverse=True):
        remainder = remainder[:start] + " " + remainder[end:]
    remainder = re.sub(r"<[^>]*(?:>|$)", " ", remainder)  # 去掉残留的 HTML 标签（含未闭合的）
    remainder = _PLATFORM_NOISE_RE.sub(" ", remainder)
    remainder = re.sub(r"[【】\[\]「」『』:：|｜]+", " ", remainder)
    remainder = re.sub(r"\s+", " ", remainder).strip(" -—_·")

    if len(remainder) < 2:
        return None
    return remainder[:100]


def looks_like_url_input(text: Optional[str]) -> bool:
    """判断输入中是否包含任何链接"""
    return bool(extract_urls(text))
