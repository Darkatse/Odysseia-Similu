"""
Catbox 音频提供者 - 处理 Catbox / Litterbox 音频文件的探测、下载与信息提取

实现要点：
- Catbox 的 nginx 对任意路径的 HEAD 请求都返回 200 且 Content-Length 为 0，
  无法据此判断文件是否存在，因此改用带 `Range: bytes=0-0` 的 GET 请求探测真实大小：
  真实文件返回 206 + Content-Range，不存在的文件返回 404，空文件返回 200 + Content-Length 0。
- Litterbox（litter.catbox.moe）的临时链接会在 1~72 小时后过期，直接把 Catbox 链接交给
  ffmpeg 流式播放也不稳定，所以在点歌时就把文件下载到本地，用 mutagen 解析真实时长，
  播放时直接使用本地文件。
- 用户上传的文件可能是空文件、只有 ID3 头的残缺文件或被截断的文件，
  这些情况都会在点歌时直接给出明确的中文原因，而不是"播放"几秒后静默跳过。
"""

import asyncio
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import mutagen

from .base import BaseAudioProvider
from .errors import ErrorKind, ProviderError
from similubot.core.interfaces import AudioInfo
from similubot.progress.base import ProgressCallback


# 小于该大小的文件不可能是完整的音频（通常只有 ID3 头），视为上传不完整
MIN_FILE_SIZE = 16 * 1024
# 单个文件大小上限
MAX_FILE_SIZE = 200 * 1024 * 1024
# 截断检测：只检查声明时长超过该值（秒）的文件
TRUNCATION_MIN_DURATION = 30.0
# 截断检测：实际大小不足 "声明时长 × 码率" 推算大小的该比例时，视为被截断
TRUNCATION_RATIO = 0.5


def detect_truncation(file_size: int, length: float, bitrate: int) -> Optional[float]:
    """
    检测音频文件是否被截断（上传中断）

    音频头部声明的时长乘以码率即为完整文件应有的数据量；
    实际文件大小不到其一半时，认为文件被截断。

    Args:
        file_size: 实际文件大小（字节）
        length: 音频头部声明的时长（秒）
        bitrate: 音频码率（bit/s）

    Returns:
        被截断时返回按实际大小估算的真实时长（秒），否则返回 None
    """
    if not bitrate or bitrate <= 0 or length <= TRUNCATION_MIN_DURATION or file_size < 0:
        return None

    expected_size = length * bitrate / 8
    if file_size < TRUNCATION_RATIO * expected_size:
        return file_size * 8 / bitrate
    return None


def _format_duration(seconds: float) -> str:
    """把秒数格式化为 m:ss"""
    total = max(0, int(round(seconds)))
    return f"{total // 60}:{total % 60:02d}"


def _format_size(size: int) -> str:
    """把字节数格式化为便于阅读的字符串"""
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} 字节"


@dataclass(frozen=True)
class CatboxTarget:
    """解析后的 Catbox 链接"""

    url: str        # 规范化后的公开链接（去掉查询参数和锚点）
    host: str       # 小写主机名
    name: str       # 文件名（不含扩展名）
    ext: str        # 小写扩展名

    @property
    def is_litter(self) -> bool:
        """是否为 Litterbox 临时链接"""
        return self.host == "litter.catbox.moe"

    @property
    def host_tag(self) -> str:
        """本地文件名中使用的主机标记"""
        return "litter" if self.is_litter else "files"


class CatboxProvider(BaseAudioProvider):
    """
    Catbox 音频提供者

    支持 catbox.moe、files.catbox.moe 以及 litter.catbox.moe（Litterbox 临时上传）的音频直链。
    点歌时探测并下载文件到临时目录，解析真实时长后再加入队列；播放时直接使用本地文件。
    """

    # Catbox URL 正则表达式（整串匹配）
    CATBOX_URL_PATTERN = re.compile(
        r"https?://(?P<host>(?:www\.|files\.|litter\.)?catbox\.moe)"
        r"/(?P<name>[A-Za-z0-9_-]+)\.(?P<ext>[A-Za-z0-9]+)"
        r"(?:[?#]\S*)?",
        re.IGNORECASE,
    )

    # 支持的音频格式
    SUPPORTED_AUDIO_FORMATS = {
        'mp3', 'wav', 'ogg', 'oga', 'flac', 'm4a', 'aac', 'wma', 'opus', 'webm', 'mp4'
    }

    USER_AGENT = (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
    )

    CHUNK_SIZE = 64 * 1024
    MIN_FILE_SIZE = MIN_FILE_SIZE
    MAX_FILE_SIZE = MAX_FILE_SIZE

    def __init__(self, temp_dir: str = "./temp"):
        """
        初始化 Catbox 提供者

        Args:
            temp_dir: 临时文件目录（下载的音频文件保存在这里）
        """
        super().__init__("Catbox", temp_dir)
        os.makedirs(temp_dir, exist_ok=True)

        self.headers = {
            'User-Agent': self.USER_AGENT,
            'Accept': '*/*',
            # 禁止压缩传输，保证下载字节数与探测到的文件大小一致
            'Accept-Encoding': 'identity',
        }
        # 探测请求：只需要响应头，整体限时
        self.probe_timeout = aiohttp.ClientTimeout(total=30, connect=15, sock_connect=15, sock_read=15)
        # 下载请求：大文件可能需要较长时间，只限制连接时间和单次读取的等待时间
        self.download_timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_connect=15, sock_read=30)

        # 按本地文件路径加锁，避免同一文件被并发重复下载：路径 -> [锁, 使用计数]
        self._file_locks: Dict[str, List] = {}

    # ------------------------------------------------------------------
    # URL 处理
    # ------------------------------------------------------------------

    def _parse_url(self, url: str) -> Optional[CatboxTarget]:
        """解析 Catbox 链接，不是受支持的 Catbox 音频链接时返回 None"""
        if not url or not isinstance(url, str):
            return None

        candidate = url.strip()
        match = self.CATBOX_URL_PATTERN.fullmatch(candidate)
        if not match:
            return None

        ext = match.group("ext").lower()
        if ext not in self.SUPPORTED_AUDIO_FORMATS:
            return None

        return CatboxTarget(
            url=self.normalize_url(candidate),
            host=match.group("host").lower(),
            name=match.group("name"),
            ext=ext,
        )

    def is_supported_url(self, url: str) -> bool:
        """
        检查URL是否为Catbox音频链接

        Args:
            url: 要检查的URL

        Returns:
            如果是Catbox音频链接则返回True
        """
        return self._parse_url(url) is not None

    def normalize_url(self, url: str) -> str:
        """去掉查询参数和锚点，其余部分保持不变"""
        parts = urlsplit(url.strip())
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))

    def _request_url(self, url: str) -> str:
        """
        把公开链接转换为实际请求的地址

        默认原样返回；测试中可覆盖此方法，把请求指向本地服务器。
        """
        return url

    def _local_path(self, target: CatboxTarget) -> str:
        """下载文件在本地的保存路径"""
        return os.path.join(self.temp_dir, f"catbox_{target.host_tag}_{target.name}.{target.ext}")

    def cache_file_prefixes(self, url: str) -> List[str]:
        """队列中的 Catbox 歌曲对应的本地文件名（入队时已下载，临时链接过期后无法重下）"""
        target = self._parse_url(url)
        return [os.path.basename(self._local_path(target))] if target else []

    # ------------------------------------------------------------------
    # 错误构造
    # ------------------------------------------------------------------

    def _not_found_error(self, target: CatboxTarget, status: int) -> ProviderError:
        """文件不存在或已过期"""
        if target.is_litter:
            message = "Catbox 文件不存在或已过期（Litterbox 临时链接已过期），请重新上传"
        else:
            message = "Catbox 文件不存在或已过期，请检查链接是否正确"
        return ProviderError(message, ErrorKind.CONTENT, detail=f"HTTP {status}: {target.url}")

    def _status_error(self, target: CatboxTarget, status: int) -> ProviderError:
        """意外的 HTTP 状态码"""
        return ProviderError(
            f"Catbox 服务器返回异常状态（HTTP {status}），请稍后再试",
            ErrorKind.ENVIRONMENT,
            detail=f"HTTP {status}: {target.url}",
        )

    def _check_size(self, target: CatboxTarget, size: int) -> None:
        """检查文件大小是否合理，不合理时抛出 ProviderError"""
        if size <= 0:
            raise ProviderError(
                "Catbox 文件为空（0 字节），上传可能失败了，请重新上传",
                ErrorKind.CONTENT,
                detail=f"文件大小 0: {target.url}",
            )
        if size < self.MIN_FILE_SIZE:
            raise ProviderError(
                f"Catbox 文件过小（{size} 字节），可能上传不完整，请重新上传",
                ErrorKind.CONTENT,
                detail=f"文件大小 {size}: {target.url}",
            )
        if size > self.MAX_FILE_SIZE:
            raise ProviderError(
                f"Catbox 文件过大（{_format_size(size)}），超过 {self.MAX_FILE_SIZE // (1024 * 1024)} MB 的上限",
                ErrorKind.CONTENT,
                detail=f"文件大小 {size}: {target.url}",
            )

    # ------------------------------------------------------------------
    # 网络操作
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_total_from_content_range(value: Optional[str]) -> Optional[int]:
        """从 Content-Range（如 `bytes 0-0/8973996`、`bytes */0`）中取出文件总大小"""
        if not value:
            return None
        match = re.search(r"/\s*(\d+)\s*$", value)
        return int(match.group(1)) if match else None

    @staticmethod
    def _parse_int(value: Optional[str]) -> Optional[int]:
        """解析整数响应头"""
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    async def _probe(self, session: aiohttp.ClientSession, target: CatboxTarget) -> Optional[int]:
        """
        用 `Range: bytes=0-0` 的 GET 请求探测文件是否存在及其真实大小

        Returns:
            文件总大小（字节），服务器未给出时返回 None
        """
        request_url = self._request_url(target.url)
        try:
            async with session.get(
                request_url,
                headers={'Range': 'bytes=0-0'},
                timeout=self.probe_timeout,
                allow_redirects=True,
            ) as response:
                status = response.status

                if status in (404, 410):
                    raise self._not_found_error(target, status)

                if status == 206:
                    total = self._parse_total_from_content_range(response.headers.get('Content-Range'))
                elif status == 200:
                    # 服务器忽略了 Range（Catbox 对空文件就是这样），以 Content-Length 为准
                    total = self._parse_int(response.headers.get('Content-Length'))
                    if total:
                        # 不读取完整内容，直接断开连接
                        response.close()
                elif status == 416:
                    # 标准服务器对空文件的 Range 请求返回 416 + `Content-Range: bytes */0`
                    total = self._parse_total_from_content_range(response.headers.get('Content-Range'))
                    if total is None:
                        raise self._status_error(target, status)
                else:
                    raise self._status_error(target, status)

        except asyncio.TimeoutError as e:
            raise ProviderError("连接 Catbox 超时，请稍后再试", ErrorKind.NETWORK, detail=f"探测超时: {e!r}")
        except aiohttp.ClientError as e:
            raise ProviderError("无法连接 Catbox 服务器，请稍后再试", ErrorKind.NETWORK, detail=f"探测失败: {e!r}")

        self.logger.debug(f"Catbox 文件探测完成 - {target.url}: HTTP {status}, 文件大小 {total}")
        return total

    async def _download(
        self,
        session: aiohttp.ClientSession,
        target: CatboxTarget,
        path: str,
        expected_size: Optional[int],
    ) -> int:
        """
        流式下载文件到 `<path>.part`，校验大小后再原子替换为最终文件

        Returns:
            下载的字节数
        """
        part_path = f"{path}.part"
        request_url = self._request_url(target.url)
        downloaded = 0
        started = time.monotonic()

        self.logger.debug(f"开始下载 Catbox 文件: {target.url} -> {path}")

        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

            async with session.get(request_url, timeout=self.download_timeout, allow_redirects=True) as response:
                if response.status in (404, 410):
                    raise self._not_found_error(target, response.status)
                if response.status != 200:
                    raise self._status_error(target, response.status)

                with open(part_path, 'wb') as f:
                    async for chunk in response.content.iter_chunked(self.CHUNK_SIZE):
                        downloaded += len(chunk)
                        if downloaded > self.MAX_FILE_SIZE:
                            self._check_size(target, downloaded)
                        if expected_size is not None and downloaded > expected_size:
                            break
                        f.write(chunk)

            if expected_size is not None and downloaded != expected_size:
                raise ProviderError(
                    "Catbox 文件下载不完整，请稍后再试",
                    ErrorKind.NETWORK,
                    detail=f"期望 {expected_size} 字节，实际收到 {downloaded} 字节: {target.url}",
                )
            if expected_size is None:
                self._check_size(target, downloaded)

            os.replace(part_path, path)

        except asyncio.TimeoutError as e:
            raise ProviderError("下载 Catbox 文件超时，请稍后再试", ErrorKind.NETWORK, detail=f"下载超时: {e!r}")
        except aiohttp.ClientError as e:
            raise ProviderError("下载 Catbox 文件时网络中断，请稍后再试", ErrorKind.NETWORK, detail=f"下载失败: {e!r}")
        except OSError as e:
            raise ProviderError("保存 Catbox 文件失败", ErrorKind.ENVIRONMENT, detail=f"写入文件失败: {e!r}")
        finally:
            self._remove_file(part_path)

        elapsed = time.monotonic() - started
        self.logger.info(f"Catbox 文件下载完成: {target.url} ({_format_size(downloaded)}, 耗时 {elapsed:.1f}s)")
        return downloaded

    # ------------------------------------------------------------------
    # 本地文件处理
    # ------------------------------------------------------------------

    def _remove_file(self, path: str) -> None:
        """删除文件（不存在时忽略）"""
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError as e:
            self.logger.warning(f"删除 Catbox 临时文件失败 - {path}: {e}")

    @staticmethod
    def _first_tag_value(tags, keys: Tuple[str, ...]) -> Optional[str]:
        """从标签中依次查找第一个非空值"""
        if not tags:
            return None
        for key in keys:
            try:
                value = tags.get(key)
            except Exception:
                value = None
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                value = value[0] if value else None
            elif hasattr(value, 'text') and isinstance(value.text, list):
                # ID3 帧
                value = value.text[0] if value.text else None
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
        return None

    def _read_metadata(self, path: str) -> Tuple[float, int, Optional[str], Optional[str]]:
        """
        用 mutagen 解析本地音频文件

        Returns:
            (时长秒数, 码率 bit/s, 标题, 艺术家)
        """
        try:
            audio = mutagen.File(path)
        except Exception as e:
            self.logger.debug(f"mutagen 解析失败 - {path}: {e!r}")
            audio = None

        info = getattr(audio, 'info', None) if audio is not None else None
        length = float(getattr(info, 'length', 0) or 0) if info is not None else 0.0
        if audio is None or info is None or length <= 0:
            raise ProviderError(
                "无法解析音频文件，可能已损坏，请检查文件或重新上传",
                ErrorKind.CONTENT,
                detail=f"mutagen 无法解析或时长为 0: {path}",
            )

        bitrate = int(getattr(info, 'bitrate', 0) or 0)

        title = None
        artist = None
        try:
            easy = mutagen.File(path, easy=True)
            easy_tags = getattr(easy, 'tags', None) if easy is not None else None
            title = self._first_tag_value(easy_tags, ('title',))
            artist = self._first_tag_value(easy_tags, ('artist',))
        except Exception as e:
            self.logger.debug(f"读取音频标签失败 - {path}: {e!r}")

        # 部分格式（如 WAV 内嵌 ID3）不支持 easy 标签，回退到原始标签键
        raw_tags = getattr(audio, 'tags', None)
        if not title:
            title = self._first_tag_value(raw_tags, ('TIT2', 'title', 'TITLE', '\xa9nam', 'Title'))
        if not artist:
            artist = self._first_tag_value(raw_tags, ('TPE1', 'artist', 'ARTIST', '\xa9ART', 'Author'))

        return length, bitrate, title, artist

    async def _build_audio_info(self, target: CatboxTarget, path: str) -> AudioInfo:
        """解析本地文件并生成音频信息；文件无效时删除文件并抛出 ProviderError"""
        try:
            file_size = os.path.getsize(path)
            length, bitrate, title, artist = await asyncio.to_thread(self._read_metadata, path)

            actual_duration = detect_truncation(file_size, length, bitrate)
            if actual_duration is not None:
                raise ProviderError(
                    f"Catbox 文件不完整：音频声明时长 {_format_duration(length)}，"
                    f"但文件只包含约 {_format_duration(actual_duration)} 的数据，"
                    f"可能是上传中断，请重新上传",
                    ErrorKind.CONTENT,
                    detail=(
                        f"疑似截断: 声明 {length:.1f}s, 码率 {bitrate}bps, "
                        f"文件 {file_size} 字节, 估算 {actual_duration:.1f}s: {target.url}"
                    ),
                )
        except ProviderError:
            self._remove_file(path)
            raise

        self.logger.debug(
            f"Catbox 音频解析完成 - {target.url}: 时长 {length:.1f}s, 码率 {bitrate}bps, 大小 {file_size} 字节"
        )

        return AudioInfo(
            title=title or target.name,
            duration=int(round(length)),
            url=target.url,
            uploader=artist or "Catbox",
            file_path=path,
            file_size=file_size,
            file_format=target.ext,
        )

    @asynccontextmanager
    async def _file_lock(self, path: str) -> AsyncIterator[None]:
        """同一本地文件的操作串行执行，避免并发重复下载"""
        entry = self._file_locks.get(path)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._file_locks[path] = entry
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._file_locks.get(path) is entry:
                del self._file_locks[path]

    async def _fetch(self, target: CatboxTarget, prefer_local: bool) -> AudioInfo:
        """
        探测 → 下载 → 解析 的完整流程

        Args:
            target: 解析后的 Catbox 链接
            prefer_local: 本地文件已存在时直接使用（不再访问网络）
        """
        path = self._local_path(target)

        async with self._file_lock(path):
            if prefer_local and os.path.isfile(path):
                self.logger.debug(f"使用已下载的 Catbox 文件: {path}")
                return await self._build_audio_info(target, path)

            async with aiohttp.ClientSession(headers=self.headers) as session:
                total = await self._probe(session, target)
                if total is not None:
                    self._check_size(target, total)

                if total is not None and os.path.isfile(path) and os.path.getsize(path) == total:
                    self.logger.debug(f"Catbox 文件已存在且大小一致，跳过下载: {path}")
                else:
                    await self._download(session, target, path, total)

            return await self._build_audio_info(target, path)

    def _require_target(self, url: str) -> CatboxTarget:
        """解析链接，不支持时抛出 ProviderError"""
        target = self._parse_url(url)
        if target is None:
            raise ProviderError("不是有效的 Catbox 音频链接", ErrorKind.CONTENT, detail=f"不支持的链接: {url}")
        return target

    # ------------------------------------------------------------------
    # 提供者接口
    # ------------------------------------------------------------------

    async def _extract_audio_info_impl(self, url: str) -> Optional[AudioInfo]:
        """
        提取Catbox音频文件的信息

        点歌时即下载文件并解析真实时长（Litterbox 链接可能在排队期间过期）。

        Args:
            url: Catbox音频文件URL

        Returns:
            音频信息（file_path 为本地文件路径）
        """
        target = self._require_target(url)
        return await self._fetch(target, prefer_local=False)

    async def _download_audio_impl(self, url: str, progress_callback: Optional[ProgressCallback] = None) -> Tuple[bool, Optional[AudioInfo], Optional[str]]:
        """
        获取Catbox音频的本地文件

        本地文件已存在（点歌时已下载）时直接使用，否则重新执行探测和下载。
        进度回调目前不使用。

        Args:
            url: Catbox音频文件URL
            progress_callback: 进度回调（未使用）

        Returns:
            (成功标志, 音频信息, 错误消息)
        """
        target = self._require_target(url)
        audio_info = await self._fetch(target, prefer_local=True)
        return True, audio_info, None

    async def validate_audio_file(self, url: str, progress_callback: Optional[ProgressCallback] = None) -> Tuple[bool, Optional[AudioInfo], Optional[str]]:
        """
        验证音频文件（兼容性方法）

        这是为了保持与原有代码的兼容性。
        """
        return await self.download_audio(url, progress_callback)

    def cleanup_temp_files(self, max_age_hours: int = 24) -> int:
        """
        清理过期的 Catbox 下载文件

        Args:
            max_age_hours: 文件最大保留时间（小时）

        Returns:
            清理的文件数量
        """
        try:
            current_time = time.time()
            max_age_seconds = max_age_hours * 3600
            cleaned_count = 0

            for filename in os.listdir(self.temp_dir):
                if not filename.startswith("catbox_"):
                    continue
                file_path = os.path.join(self.temp_dir, filename)
                final_path = file_path[:-len(".part")] if file_path.endswith(".part") else file_path
                if final_path in self._file_locks:
                    # 正在下载或解析中
                    continue
                try:
                    if current_time - os.path.getmtime(file_path) > max_age_seconds:
                        os.remove(file_path)
                        cleaned_count += 1
                        self.logger.debug(f"清理过期文件: {filename}")
                except OSError as e:
                    self.logger.warning(f"清理文件失败 - {filename}: {e}")

            if cleaned_count > 0:
                self.logger.info(f"清理了 {cleaned_count} 个过期的Catbox音频文件")

            return cleaned_count

        except Exception as e:
            self.logger.error(f"清理临时文件时发生错误: {e}")
            return 0
