"""
yt-dlp 音频提供者基类 - YouTube、Bilibili 等站点的统一实现

选择 yt-dlp 的原因（2026-12 实测于生产服务器）：
- YouTube：pytubefix 旧版本频繁触发风控/签名解析失败；yt-dlp + Node.js 运行时稳定可用。
- Bilibili：CDN 要求有界 Range 请求（cosov 无 Range → 567，akamaized 非有界 → 403），
  yt-dlp 通过 http_chunk_size 分块下载即可满足；同时原生支持 b23.tv 短链与分P。

所有阻塞调用都放在线程池中执行，并通过全局信号量限制并发。
"""

import asyncio
import glob
import os
import re
import shutil
import tempfile
import weakref
from typing import Any, Dict, Iterable, List, Optional, Tuple

from similubot.core.interfaces import AudioInfo
from similubot.progress.base import ProgressCallback
from .base import BaseAudioProvider
from .errors import ErrorKind, ProviderError

try:
    import yt_dlp
    from yt_dlp.version import __version__ as YTDLP_VERSION
    YTDLP_AVAILABLE = True
except ImportError:  # pragma: no cover - 依赖缺失时的降级路径
    yt_dlp = None
    YTDLP_VERSION = None
    YTDLP_AVAILABLE = False


DEFAULT_JS_RUNTIME = "node"
SUPPORTED_JS_RUNTIMES = ("node", "deno", "bun", "quickjs")
DEFAULT_MAX_CONCURRENT = 2
DEFAULT_HTTP_CHUNK_SIZE = 8 * 1024 * 1024
DEFAULT_SOCKET_TIMEOUT = 20
AUDIO_FORMAT = "bestaudio[ext=m4a]/bestaudio/best"

# 可作为缓存命中的最终音频扩展名（白名单）；yt-dlp 的 .part / .temp.m4a / .part-FragN 等中间文件不算
_FINAL_AUDIO_EXTENSIONS = {"m4a", "mp4", "webm", "opus", "ogg", "oga", "mp3", "aac", "flac", "mka", "wav"}

# 每个事件循环一个信号量，避免跨事件循环复用导致的绑定错误
_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def _get_semaphore(limit: int) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(max(1, limit))
        _semaphores[loop] = semaphore
    return semaphore


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------

# (关键字列表, 错误类别, 面向用户的说明)；按顺序匹配，内容类优先
_ERROR_RULES: List[Tuple[Tuple[str, ...], str, str]] = [
    (("keyerror('bvid')", "稿件不可见", "啥都木有", "may be deleted"),
     ErrorKind.CONTENT, "该视频不存在、已被删除或有地区限制"),
    (("confirm your age", "age-restricted", "age restricted", "inappropriate for some users"),
     ErrorKind.CONTENT, "该视频有年龄限制，需要登录账号才能播放"),
    (("members-only", "members only", "join this channel"),
     ErrorKind.CONTENT, "该视频仅限频道会员观看"),
    (("geo-restrict", "geo restrict", "not available in your country", "available in your country",
      "not made this video available in your country"),
     ErrorKind.CONTENT, "该视频在服务器所在地区不可用（地区限制）"),
    (("copyright",),
     ErrorKind.CONTENT, "该视频因版权原因不可用"),
    (("private video",),
     ErrorKind.CONTENT, "该视频为私密视频"),
    (("video unavailable", "this video is not available", "has been removed", "no longer available",
      "account associated with this video has been terminated", "this video does not exist"),
     ErrorKind.CONTENT, "视频不可用（可能已被删除或设为私有）"),
    (("premiere", "will begin in", "this live event will begin", "is_upcoming"),
     ErrorKind.CONTENT, "该视频尚未首映或直播尚未开始"),
    (("drm protected", "drm-protected"),
     ErrorKind.CONTENT, "该视频受 DRM 保护，无法播放"),
    (("unsupported url",),
     ErrorKind.CONTENT, "不支持的链接"),
    (("not a bot", "confirm you're not", "confirm you’re not"),
     ErrorKind.ENVIRONMENT, "平台风控拦截了服务器请求，请稍后再试（若持续出现需要更新 yt-dlp 或配置 cookies）"),
    (("javascript runtime", "js runtime", "no supported javascript"),
     ErrorKind.ENVIRONMENT, "服务器缺少可用的 JavaScript 运行时（需要 Node.js 20+）"),
    (("http error 403", "http error 567", "http error 429", "too many requests"),
     ErrorKind.ENVIRONMENT, "平台拒绝了下载请求，请稍后再试"),
    (("unable to extract", "nsig", "signature", "requested format is not available",
      "player response", "an extractor error has occurred"),
     ErrorKind.ENVIRONMENT, "解析失败，yt-dlp 可能需要更新"),
    (("timed out", "timeout", "connection reset", "temporary failure in name resolution",
      "failed to resolve", "name or service not known", "nodename nor servname", "connection refused",
      "network is unreachable", "remote end closed", "incompleteread", "connection aborted"),
     ErrorKind.NETWORK, "网络连接异常，请稍后再试"),
]


def classify_ytdlp_error(message: Optional[str]) -> Tuple[str, str]:
    """
    将 yt-dlp 的英文错误信息归类，并给出面向用户的中文说明

    Args:
        message: 异常文本

    Returns:
        (错误类别, 用户可读说明)
    """
    text = (message or "").lower()
    for keywords, kind, user_message in _ERROR_RULES:
        if any(keyword in text for keyword in keywords):
            return kind, user_message
    return ErrorKind.UNKNOWN, "获取音频失败"


class _YtDlpLogger:
    """将 yt-dlp 的输出转到项目日志（降为 DEBUG，错误由异常统一处理）"""

    def __init__(self, logger):
        self._logger = logger

    def debug(self, msg: str) -> None:
        self._logger.debug(f"[yt-dlp] {msg}")

    def info(self, msg: str) -> None:
        self._logger.debug(f"[yt-dlp] {msg}")

    def warning(self, msg: str) -> None:
        self._logger.warning(f"[yt-dlp] {msg}")

    def error(self, msg: str) -> None:
        self._logger.debug(f"[yt-dlp] {msg}")


class YtDlpAudioProvider(BaseAudioProvider):
    """
    基于 yt-dlp 的音频提供者基类

    子类需要提供：
    - FILE_PREFIX：缓存文件名前缀
    - is_supported_url / normalize_url
    - cache_keys_from_url：从规范化 URL 推导出可能的 yt-dlp 视频 id（用于免解析命中缓存）
    - canonical_url_from_info：从 yt-dlp 结果生成规范化 URL
    """

    FILE_PREFIX = "ytdlp"

    def __init__(self, name: str, temp_dir: str = "./temp", config=None):
        super().__init__(name, temp_dir)
        self.config = config
        os.makedirs(temp_dir, exist_ok=True)

        runtime = self._config_str("ytdlp.js_runtime", DEFAULT_JS_RUNTIME).lower()
        if runtime not in SUPPORTED_JS_RUNTIMES:
            self.logger.warning(f"不支持的 JS 运行时配置 '{runtime}'，改用 {DEFAULT_JS_RUNTIME}")
            runtime = DEFAULT_JS_RUNTIME
        self.js_runtime = runtime
        self.js_runtime_path = self._config_str("ytdlp.js_runtime_path", "") or None
        self.cookies_file = self._config_str("ytdlp.cookies_file", "") or None
        # 按平台配置的代理（例如只让 YouTube 走代理，B站保持直连）
        self.proxy = self._config_str(f"ytdlp.proxies.{self.FILE_PREFIX}", "") or None
        self.max_concurrent = self._safe_int(self._config_get("ytdlp.max_concurrent", DEFAULT_MAX_CONCURRENT), DEFAULT_MAX_CONCURRENT)
        self.http_chunk_size = self._safe_int(self._config_get("ytdlp.http_chunk_size", DEFAULT_HTTP_CHUNK_SIZE), DEFAULT_HTTP_CHUNK_SIZE)

        if not YTDLP_AVAILABLE:
            self.logger.error("yt-dlp 未安装，%s 提供者将无法工作（pip install 'yt-dlp[default]'）", name)
        else:
            self.logger.info(f"{name} 提供者使用 yt-dlp {YTDLP_VERSION}，JS 运行时: {self.js_runtime}")

        if self.cookies_file and not os.path.exists(self.cookies_file):
            self.logger.warning(f"配置的 cookies 文件不存在，将忽略: {self.cookies_file}")
            self.cookies_file = None

        runtime_executable = self.js_runtime_path or shutil.which(self.js_runtime)
        if not runtime_executable or not os.path.exists(runtime_executable):
            self.logger.warning(
                f"未找到 JS 运行时 '{self.js_runtime_path or self.js_runtime}'，"
                f"{name} 解析可能失败（YouTube 需要 Node.js 20+ 或 deno）"
            )

        # 同一视频的并发下载串行化：路径/链接 -> [锁, 使用计数]
        self._download_locks: Dict[str, List[Any]] = {}

    # ------------------------------------------------------------------
    # 配置与选项
    # ------------------------------------------------------------------

    def _config_get(self, key: str, default: Any) -> Any:
        if not self.config:
            return default
        try:
            value = self.config.get(key, default)
        except Exception:
            return default
        return default if value is None else value

    def _config_str(self, key: str, default: str) -> str:
        value = self._config_get(key, default)
        return value.strip() if isinstance(value, str) else default

    @staticmethod
    def _safe_int(value: Any, default: int) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return default
        try:
            parsed = int(value)
            return parsed if parsed > 0 else default
        except (TypeError, ValueError):
            return default

    def build_ydl_options(self, download: bool) -> Dict[str, Any]:
        """构建 yt-dlp 选项"""
        runtime_config: Dict[str, Any] = {"path": self.js_runtime_path} if self.js_runtime_path else {}
        options: Dict[str, Any] = {
            "format": AUDIO_FORMAT,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "socket_timeout": DEFAULT_SOCKET_TIMEOUT,
            "retries": 3,
            "fragment_retries": 3,
            "http_chunk_size": self.http_chunk_size,
            "js_runtimes": {self.js_runtime: runtime_config},
            "outtmpl": os.path.join(self.temp_dir, f"{self.FILE_PREFIX}_%(id)s.%(ext)s"),
            "overwrites": False,
            # 不续传残留的 .part（可能来自被中断的下载或不同格式）
            "continuedl": False,
            # 不用服务器 Last-Modified 改写文件时间：缓存管理器以 mtime 作为 LRU 时间，
            # 若沿用上传时间，新下载的文件会被当成“最旧”而优先淘汰
            "updatetime": False,
            "logger": _YtDlpLogger(self.logger),
        }
        if not download:
            options["skip_download"] = True
        if self.cookies_file:
            options["cookiefile"] = self.cookies_file
        if self.proxy:
            options["proxy"] = self.proxy
        return options

    # ------------------------------------------------------------------
    # 子类钩子
    # ------------------------------------------------------------------

    def cache_keys_from_url(self, url: str) -> List[str]:
        """从规范化 URL 推导可能的 yt-dlp 视频 id；无法推导时返回空列表"""
        return []

    def canonical_url_from_info(self, info: Dict[str, Any], requested_url: str) -> str:
        """从 yt-dlp 结果生成规范化 URL"""
        return info.get("webpage_url") or requested_url

    def cache_file_prefixes(self, url: str) -> List[str]:
        """该链接对应缓存文件名的前缀（outtmpl 为 {FILE_PREFIX}_{id}.{ext}，带点避免 BV 号误匹配分P）"""
        return [f"{self.FILE_PREFIX}_{key}." for key in self.cache_keys_from_url(url)]

    # ------------------------------------------------------------------
    # yt-dlp 调用
    # ------------------------------------------------------------------

    def _ensure_available(self) -> None:
        if not YTDLP_AVAILABLE:
            raise ProviderError("服务器未安装 yt-dlp，暂时无法播放该平台的链接", ErrorKind.ENVIRONMENT)

    def _private_cookie_copy(self) -> Optional[str]:
        """
        为单次 yt-dlp 调用复制一份私有 cookies 文件

        yt-dlp 在关闭时会把 cookies 写回文件：只读文件会导致异常，
        并发调用之间也会互相覆盖。使用私有副本可以同时避免这两个问题。
        """
        if not self.cookies_file:
            return None
        try:
            fd, path = tempfile.mkstemp(prefix="similu-cookies-", suffix=".txt")
            os.close(fd)
            shutil.copyfile(self.cookies_file, path)
            return path
        except OSError as e:
            self.logger.warning(f"复制 cookies 文件失败，本次不使用 cookies: {e}")
            return None

    def _extract_blocking(self, url: str, download: bool) -> Dict[str, Any]:
        options = self.build_ydl_options(download)
        cookie_copy = self._private_cookie_copy()
        if cookie_copy:
            options["cookiefile"] = cookie_copy
        else:
            options.pop("cookiefile", None)

        ydl = yt_dlp.YoutubeDL(options)
        try:
            info = ydl.extract_info(url, download=download)
            if info is None:
                raise ProviderError("获取音频失败", ErrorKind.UNKNOWN, detail="yt-dlp 返回空结果")
            if download and not self._downloaded_path(info):
                # 兜底：根据输出模板推导文件名
                try:
                    info["_similu_filepath"] = ydl.prepare_filename(info)
                except Exception:
                    pass
            return info
        finally:
            # 关闭时的异常（如写回 cookies 失败）不应让已成功的提取作废
            try:
                ydl.close()
            except Exception as e:
                self.logger.debug(f"关闭 yt-dlp 实例时出错（已忽略）: {e}")
            if cookie_copy:
                try:
                    os.remove(cookie_copy)
                except OSError:
                    pass

    async def _run_ydl(self, url: str, download: bool) -> Dict[str, Any]:
        self._ensure_available()
        loop = asyncio.get_running_loop()
        try:
            async with _get_semaphore(self.max_concurrent):
                info = await loop.run_in_executor(None, self._extract_blocking, url, download)
        except ProviderError:
            raise
        except Exception as e:  # yt_dlp.utils.DownloadError / ExtractorError 等
            kind, user_message = classify_ytdlp_error(str(e))
            raise ProviderError(user_message, kind, detail=str(e)) from e

        if info.get("_type") in ("playlist", "multi_video"):
            entries = [entry for entry in (info.get("entries") or []) if entry]
            if not entries:
                raise ProviderError("不支持播放列表链接，请发送单个视频的链接", ErrorKind.CONTENT)
            info = entries[0]
        return info

    @staticmethod
    def _downloaded_path(info: Dict[str, Any]) -> Optional[str]:
        downloads = info.get("requested_downloads") or []
        for item in downloads:
            path = item.get("filepath") or item.get("_filename")
            if path:
                return path
        return info.get("filepath") or info.get("_filename") or info.get("_similu_filepath")

    # ------------------------------------------------------------------
    # 结果转换
    # ------------------------------------------------------------------

    def _check_not_live(self, info: Dict[str, Any]) -> None:
        live_status = info.get("live_status")
        if info.get("is_live") or live_status in ("is_live", "is_upcoming"):
            raise ProviderError("不支持直播或尚未开始的视频", ErrorKind.CONTENT)

    def _info_to_audio_info(self, info: Dict[str, Any], requested_url: str) -> AudioInfo:
        self._check_not_live(info)

        duration_raw = info.get("duration") or 0
        try:
            duration = int(round(float(duration_raw)))
        except (TypeError, ValueError):
            duration = 0

        uploader = info.get("uploader") or info.get("channel") or info.get("uploader_id") or "未知上传者"

        return AudioInfo(
            title=info.get("title") or "Unknown Title",
            duration=duration,
            url=self.canonical_url_from_info(info, requested_url),
            uploader=str(uploader),
            thumbnail_url=info.get("thumbnail"),
        )

    # ------------------------------------------------------------------
    # 缓存
    # ------------------------------------------------------------------

    def find_cached_file(self, keys: Iterable[str]) -> Optional[str]:
        """在临时目录中查找已下载的文件（排除下载中的临时文件）"""
        candidates: List[str] = []
        for key in keys:
            if not key:
                continue
            stem = f"{self.FILE_PREFIX}_{key}."
            pattern = os.path.join(glob.escape(self.temp_dir), f"{glob.escape(stem)}*")
            for path in glob.glob(pattern):
                extension = os.path.basename(path)[len(stem):]
                if extension.lower() not in _FINAL_AUDIO_EXTENSIONS:
                    continue
                try:
                    if os.path.getsize(path) > 0:
                        candidates.append(path)
                except OSError:
                    continue
        if not candidates:
            return None
        return max(candidates, key=lambda p: os.path.getmtime(p))

    # ------------------------------------------------------------------
    # BaseAudioProvider 实现
    # ------------------------------------------------------------------

    async def _extract_audio_info_impl(self, url: str) -> Optional[AudioInfo]:
        info = await self._run_ydl(url, download=False)
        return self._info_to_audio_info(info, url)

    async def _download_audio_impl(
        self, url: str, progress_callback: Optional[ProgressCallback] = None
    ) -> Tuple[bool, Optional[AudioInfo], Optional[str]]:
        # 多个服务器同时播放同一视频时，避免同时写同一个临时文件
        entry = self._download_locks.setdefault(url, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                return await self._download_locked(url)
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._download_locks.get(url) is entry:
                del self._download_locks[url]

    async def _download_locked(self, url: str) -> Tuple[bool, Optional[AudioInfo], Optional[str]]:
        cached = self.find_cached_file(self.cache_keys_from_url(url))
        if cached:
            self.logger.debug(f"使用已缓存的 {self.name} 音频: {os.path.basename(cached)}")
            return True, AudioInfo(
                title=os.path.splitext(os.path.basename(cached))[0],
                duration=0,
                url=url,
                uploader="",
                file_path=cached,
                file_size=os.path.getsize(cached),
                file_format=os.path.splitext(cached)[1].lstrip(".") or None,
            ), None

        info = await self._run_ydl(url, download=True)
        audio_info = self._info_to_audio_info(info, url)

        file_path = self._downloaded_path(info)
        if not file_path or not os.path.exists(file_path):
            # yt-dlp 可能在已存在文件时不返回路径，按 id 再查一次
            file_path = self.find_cached_file([str(info.get("id") or "")])
        if not file_path or not os.path.exists(file_path):
            raise ProviderError("下载完成但未找到音频文件", ErrorKind.UNKNOWN, detail=f"info.id={info.get('id')}")

        audio_info.file_path = file_path
        audio_info.file_size = os.path.getsize(file_path)
        audio_info.file_format = os.path.splitext(file_path)[1].lstrip(".") or None
        return True, audio_info, None


def _first_match(patterns: Iterable[re.Pattern], url: str) -> Optional[re.Match]:
    for pattern in patterns:
        match = pattern.match(url)
        if match:
            return match
    return None
