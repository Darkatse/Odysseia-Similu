"""
Bilibili 音频提供者 - 基于 yt-dlp

支持的链接形式：
- https://www.bilibili.com/video/BVxxxxxxxxxx（含 m. 子域、?p=N 分P、spm/vd_source 等跟踪参数）
- https://www.bilibili.com/video/av123456
- https://b23.tv/xxxx、https://bili2233.cn/xxxx（短链，由 yt-dlp 解析）
- https://player.bilibili.com/player.html?bvid=BV...&p=N（嵌入播放器）
- 任意带 bvid= 参数的 bilibili.com 页面（稍后再看、收藏夹播放页等）

规范化 URL：https://www.bilibili.com/video/{BV号|av号}，仅当分P大于 1 时保留 ?p=N。

注意：B站 CDN 要求有界 Range 请求，依赖基类中的 http_chunk_size 分块下载。
"""

import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .ytdlp_provider import YtDlpAudioProvider, _first_match

_BVID = r"(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])"

_VIDEO_PAGE_RE = re.compile(r"^https?://(?:(?:www|m)\.)?bilibili\.com/video/(?:" + _BVID + r"|[aA][vV](\d+))", re.IGNORECASE)
_SHORT_LINK_RE = re.compile(r"^https?://(?:b23\.tv|bili2233\.cn)/[A-Za-z0-9]+", re.IGNORECASE)
_PLAYER_RE = re.compile(r"^https?://player\.bilibili\.com/player\.html\?", re.IGNORECASE)
_BVID_PARAM_RE = re.compile(r"^https?://(?:(?:www|m)\.)?bilibili\.com/\S*?[?&]bvid=" + _BVID, re.IGNORECASE)
_INFO_ID_RE = re.compile(r"^(BV[0-9A-Za-z]{10})(?:_p(\d+))?$")


def _page_from_query(query: Dict[str, List[str]]) -> int:
    try:
        return max(1, int(query.get("p", ["1"])[0]))
    except (ValueError, TypeError):
        return 1


def _canonical(video_id: str, page: int) -> str:
    url = f"https://www.bilibili.com/video/{video_id}"
    return f"{url}?p={page}" if page > 1 else url


class BilibiliProvider(YtDlpAudioProvider):
    """Bilibili 音频提供者"""

    FILE_PREFIX = "bilibili"

    # 兼容旧代码引用的类属性
    BILIBILI_URL_PATTERNS = [
        _VIDEO_PAGE_RE.pattern, _SHORT_LINK_RE.pattern, _PLAYER_RE.pattern, _BVID_PARAM_RE.pattern,
    ]

    def __init__(self, temp_dir: str = "./temp", config=None):
        super().__init__("Bilibili", temp_dir, config)

    # ------------------------------------------------------------------
    # URL 识别与规范化
    # ------------------------------------------------------------------

    @staticmethod
    def parse_video_reference(url: str) -> Optional[Tuple[str, int]]:
        """
        解析出 (视频ID, 分P)，视频ID 为 BV 号或 'av' + 数字；短链返回 None

        Args:
            url: 已提取出的单个链接
        """
        if not url:
            return None
        url = url.strip()
        parsed = urlparse(url)
        query = parse_qs(parsed.query)

        match = _VIDEO_PAGE_RE.match(url)
        if match:
            video_id = match.group(1) or f"av{match.group(2)}"
            return video_id, _page_from_query(query)

        if _PLAYER_RE.match(url):
            bvid = (query.get("bvid") or [None])[0]
            aid = (query.get("aid") or [None])[0]
            if bvid and re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
                return bvid, _page_from_query(query)
            if aid and aid.isdigit():
                return f"av{aid}", _page_from_query(query)
            return None

        match = _BVID_PARAM_RE.match(url)
        if match:
            return match.group(1), _page_from_query(query)

        return None

    def is_supported_url(self, url: str) -> bool:
        if not url:
            return False
        url = url.strip()
        if _SHORT_LINK_RE.match(url):
            return True
        return self.parse_video_reference(url) is not None

    def normalize_url(self, url: str) -> str:
        reference = self.parse_video_reference(url)
        if reference:
            return _canonical(*reference)
        if url:
            short = _SHORT_LINK_RE.match(url.strip())
            if short:
                # 只保留短链本身，去掉粘连在后面的文字或参数
                return short.group(0)
        return url.strip() if url else url

    def cache_keys_from_url(self, url: str) -> List[str]:
        reference = self.parse_video_reference(url)
        if not reference:
            return []
        video_id, page = reference
        if not video_id.startswith("BV"):
            # av 号对应的 yt-dlp id 形式不固定，交给 yt-dlp 自行判断
            return []
        if page > 1:
            return [f"{video_id}_p{page}"]
        # 单P视频 id 为 BVxxx，多P视频第一P为 BVxxx_p1
        return [video_id, f"{video_id}_p1"]

    def canonical_url_from_info(self, info: Dict[str, Any], requested_url: str) -> str:
        match = _INFO_ID_RE.match(str(info.get("id") or ""))
        if match:
            page = int(match.group(2)) if match.group(2) else 1
            return _canonical(match.group(1), page)

        reference = self.parse_video_reference(info.get("webpage_url") or "")
        if reference:
            return _canonical(*reference)
        return self.normalize_url(requested_url)
