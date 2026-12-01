"""
YouTube 音频提供者 - 基于 yt-dlp

支持的链接形式：
- https://www.youtube.com/watch?v=ID（也支持 v 不在第一个参数、music./m. 子域）
- https://youtu.be/ID?si=...
- https://www.youtube.com/shorts/ID、/live/ID、/embed/ID、/v/ID
- https://www.youtube-nocookie.com/embed/ID

规范化 URL：https://www.youtube.com/watch?v=ID（去掉 si、list、start_radio 等参数）
"""

import re
import time
import os
from typing import Any, Dict, List, Optional

from .ytdlp_provider import YtDlpAudioProvider, _first_match

_VIDEO_ID = r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"

YOUTUBE_URL_PATTERNS = [
    re.compile(r"^https?://(?:(?:www|m|music)\.)?youtube\.com/watch/?\?(?:[^#]*?&)?v=" + _VIDEO_ID, re.IGNORECASE),
    re.compile(r"^https?://(?:www\.)?youtu\.be/" + _VIDEO_ID, re.IGNORECASE),
    re.compile(r"^https?://(?:(?:www|m|music)\.)?youtube\.com/(?:shorts|live|embed|v)/(?!videoseries)" + _VIDEO_ID, re.IGNORECASE),
    re.compile(r"^https?://(?:www\.)?youtube-nocookie\.com/embed/(?!videoseries)" + _VIDEO_ID, re.IGNORECASE),
]


class YouTubeProvider(YtDlpAudioProvider):
    """YouTube 音频提供者"""

    FILE_PREFIX = "youtube"

    # 兼容旧代码引用的类属性
    YOUTUBE_URL_PATTERNS = [pattern.pattern for pattern in YOUTUBE_URL_PATTERNS]

    def __init__(self, temp_dir: str = "./temp", config=None):
        super().__init__("YouTube", temp_dir, config)

    @staticmethod
    def extract_video_id(url: str) -> Optional[str]:
        """从链接中提取 11 位视频 ID"""
        if not url:
            return None
        match = _first_match(YOUTUBE_URL_PATTERNS, url.strip())
        return match.group(1) if match else None

    # 兼容旧接口
    def _extract_video_id(self, url: str) -> Optional[str]:
        return self.extract_video_id(url)

    def is_supported_url(self, url: str) -> bool:
        return self.extract_video_id(url) is not None

    def normalize_url(self, url: str) -> str:
        video_id = self.extract_video_id(url)
        return f"https://www.youtube.com/watch?v={video_id}" if video_id else url

    def cache_keys_from_url(self, url: str) -> List[str]:
        video_id = self.extract_video_id(url)
        return [video_id] if video_id else []

    def canonical_url_from_info(self, info: Dict[str, Any], requested_url: str) -> str:
        video_id = info.get("id")
        if isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return f"https://www.youtube.com/watch?v={video_id}"
        return self.normalize_url(requested_url)

    def cleanup_temp_files(self, max_age_hours: int = 24) -> int:
        """清理过期的 YouTube 缓存文件（关闭时调用；M2 将由统一的缓存管理器接管）"""
        cleaned = 0
        try:
            cutoff = time.time() - max_age_hours * 3600
            for name in os.listdir(self.temp_dir):
                if not name.startswith(f"{self.FILE_PREFIX}_"):
                    continue
                path = os.path.join(self.temp_dir, name)
                try:
                    if os.path.getmtime(path) < cutoff:
                        os.remove(path)
                        cleaned += 1
                except OSError as e:
                    self.logger.warning(f"清理文件失败 - {name}: {e}")
        except OSError as e:
            self.logger.error(f"清理临时文件时发生错误: {e}")
        if cleaned:
            self.logger.info(f"清理了 {cleaned} 个过期的 YouTube 音频文件")
        return cleaned
