"""
服务健康监控

监控只有机器人所有者才能修复的服务降级，并通过 OwnerNotifier 私信提醒：

1. 网易云会员 Cookie：启动时无效、有效→失效、恢复、账号仍登录但已无 VIP
2. yt-dlp 平台（YouTube / Bilibili）：同一平台连续 5 次运行环境类失败时提醒
   （附 yt-dlp 版本与最近一次错误），提醒后的首次成功发送一次"已恢复"
3. 磁盘：临时目录所在磁盘剩余空间过低；缓存清理后仍超出上限（剩余文件全部受保护）

去重由 OwnerNotifier 的按键冷却负责（默认 6 小时）。
"""

import asyncio
import inspect
import logging
import math
import os
import shutil
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, Set

from similubot.core.owner_notifier import OwnerNotifier


# 与 similubot.provider.errors.ErrorKind.ENVIRONMENT 保持一致
# （此处不直接导入，避免 provider 包反向依赖本模块时产生循环导入）
ENVIRONMENT_KIND = "environment"

_GIB = 1024 ** 3


@dataclass
class _PlatformState:
    """单个 yt-dlp 平台的失败统计"""
    streak: int = 0                    # 连续运行环境类失败次数
    alerted: bool = False              # 是否已发出失败提醒（成功后需发送"已恢复"）
    epoch: int = 0                     # 每次成功重置时递增，用于判断提醒发送期间是否已恢复
    last_detail: Optional[str] = None
    last_operation: Optional[str] = None
    last_url: Optional[str] = None


def _get_ytdlp_version() -> Optional[str]:
    """获取已安装的 yt-dlp 版本（延迟导入，失败时返回 None）"""
    try:
        from yt_dlp.version import __version__ as version
    except Exception:
        return None
    return str(version)


def _summarize(text: Optional[str], limit: int = 300) -> str:
    """把错误详情压缩成单行摘要"""
    if not text:
        return "（无详细信息）"
    summary = " ".join(str(text).split())
    if len(summary) > limit:
        summary = summary[: limit - 1] + "…"
    return summary


def _format_bytes(value: Any) -> str:
    """格式化字节数，非法值显示为"未知" """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "未知"
    if value >= _GIB:
        return f"{value / _GIB:.2f} GB"
    return f"{value / 1024 ** 2:.1f} MB"


class HealthMonitor:
    """
    服务健康监控器

    - on_provider_result(): 由提供者在每次解析/下载后同步调用，统计 yt-dlp 平台连续失败
    - start(): 启动后台任务（缓存/磁盘维护循环、网易云会员检查循环），可重复调用
    - stop(): 取消并等待后台任务结束
    """

    YTDLP_PLATFORMS = ("YouTube", "Bilibili")
    YTDLP_FAILURE_THRESHOLD = 5
    NETEASE_PROVIDER = "NetEase"
    MEMBER_RECHECK_DEBOUNCE_SECONDS = 600.0

    DEFAULT_MAINTENANCE_INTERVAL_MINUTES = 60
    DEFAULT_MEMBER_CHECK_INTERVAL_SECONDS = 3600
    MIN_MEMBER_CHECK_INTERVAL_SECONDS = 60
    DEFAULT_DISK_MIN_FREE_GB = 5
    DEFAULT_DISK_MIN_FREE_PERCENT = 10

    def __init__(
        self,
        notifier: OwnerNotifier,
        config: Any,
        *,
        member_auth: Any = None,
        cache_maintenance: Optional[Callable[[], Awaitable[Any]]] = None,
        disk_path: str = "./temp",
        clock: Callable[[], float] = time.monotonic,
    ):
        """
        初始化健康监控器

        Args:
            notifier: 所有者提醒器
            config: 配置管理器（测试中可能为 MagicMock 或 None）
            member_auth: 网易云会员认证管理器（NetEaseMemberAuth），None 表示不监控会员
            cache_maintenance: 缓存维护协程函数，返回带 over_limit/total_bytes/max_bytes 属性的报告
            disk_path: 用于检查磁盘空间的路径（临时目录）
            clock: 单调时钟，测试时可注入
        """
        self.logger = logging.getLogger("similubot.health_monitor")
        self.notifier = notifier
        self.config = config
        self.member_auth = member_auth
        self.cache_maintenance = cache_maintenance
        self.disk_path = disk_path
        self._clock = clock

        self._platform_names = {name.lower(): name for name in self.YTDLP_PLATFORMS}
        self._ytdlp_states: Dict[str, _PlatformState] = {}

        # 网易云会员状态机：None 表示未知（尚未成功检查过）
        self._member_state: Optional[str] = None
        # 当前状态对应、尚未成功送达的提醒（下次同状态检查时重试）
        self._member_pending_alert: Optional[Dict[str, Any]] = None
        self._member_lock = asyncio.Lock()
        self._last_member_recheck: Optional[float] = None

        # start() 时记录的事件循环（用于把工作线程中的调用转回事件循环线程）
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # 后台循环任务（名称 -> 任务）与一次性任务（提醒、触发的会员复查）
        self._loop_tasks: Dict[str, asyncio.Task] = {}
        self._pending_tasks: Set[asyncio.Task] = set()

    # ------------------------------------------------------------------ 生命周期

    def start(self) -> None:
        """
        启动后台任务（必须在运行中的事件循环里调用）

        可重复调用：on_ready 在断线重连后会再次触发，已在运行的任务不会重复创建。
        """
        loop = asyncio.get_running_loop()
        self._loop = loop

        if not self._is_loop_alive("maintenance"):
            self._loop_tasks["maintenance"] = loop.create_task(
                self._maintenance_loop(), name="similubot-health-maintenance"
            )
            self.logger.debug("缓存/磁盘维护循环已启动")

        if self._member_monitoring_enabled() and not self._is_loop_alive("member"):
            self._loop_tasks["member"] = loop.create_task(
                self._member_loop(), name="similubot-health-netease-member"
            )
            self.logger.debug("网易云会员状态检查循环已启动")

    async def stop(self) -> None:
        """取消并等待全部后台任务结束"""
        tasks = list(self._loop_tasks.values()) + list(self._pending_tasks)
        self._loop_tasks.clear()
        self._pending_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.logger.debug("健康监控后台任务已停止")

    def _is_loop_alive(self, name: str) -> bool:
        """检查指定后台循环是否仍在运行"""
        task = self._loop_tasks.get(name)
        return task is not None and not task.done()

    def _member_monitoring_enabled(self) -> bool:
        """是否需要监控网易云会员状态"""
        if self.member_auth is None:
            return False
        try:
            return self.member_auth.is_enabled() is True
        except Exception as e:
            self.logger.warning(f"无法判断网易云会员功能是否启用: {e}")
            return False

    def _spawn(self, coro: Awaitable[Any], name: str) -> Optional[asyncio.Task]:
        """创建一次性后台任务并保留引用，防止任务被垃圾回收"""
        try:
            task = asyncio.get_running_loop().create_task(coro, name=name)
        except RuntimeError:
            # 没有运行中的事件循环（不应发生）：关闭协程避免"never awaited"警告
            if inspect.iscoroutine(coro):
                coro.close()
            self.logger.warning(f"没有运行中的事件循环，无法执行后台任务 {name}")
            return None
        self._pending_tasks.add(task)
        task.add_done_callback(self._on_pending_done)
        return task

    def _on_pending_done(self, task: asyncio.Task) -> None:
        """一次性任务结束时移除引用并记录意外异常"""
        self._pending_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self.logger.error(f"健康监控后台任务 {task.get_name()} 出错: {error}", exc_info=error)

    # ------------------------------------------------------------------ 提供者结果

    def on_provider_result(
        self,
        provider_name: str,
        operation: str,
        url: str,
        success: bool,
        kind: Optional[str] = None,
        detail: Optional[str] = None,
    ) -> None:
        """
        记录一次提供者解析/下载结果（同步、廉价、永不抛出）

        Args:
            provider_name: 提供者名称（"YouTube" / "Bilibili" / "NetEase" 等）
            operation: 操作名称（例如 "extract" / "download"）
            url: 请求的链接
            success: 是否成功
            kind: 失败时的错误类别（ErrorKind 常量）
            detail: 失败时的技术细节
        """
        try:
            if not self._on_loop_thread():
                # 在工作线程中被调用（不应发生）：转回事件循环线程处理，保证状态只在一个线程中修改
                loop = self._loop
                if loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(
                        self.on_provider_result, provider_name, operation, url, success, kind, detail
                    )
                    return
            self._handle_provider_result(provider_name, operation, url, success, kind, detail)
        except Exception as e:
            self.logger.error(f"处理提供者结果时出错: {e}", exc_info=True)

    @staticmethod
    def _on_loop_thread() -> bool:
        """当前线程是否有运行中的事件循环"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    def _handle_provider_result(
        self,
        provider_name: str,
        operation: str,
        url: str,
        success: bool,
        kind: Optional[str],
        detail: Optional[str],
    ) -> None:
        """on_provider_result 的实际实现"""
        name = str(provider_name or "")
        kind_value = str(getattr(kind, "value", kind) or "").lower()

        platform = self._platform_names.get(name.lower())
        if platform is not None:
            self._record_ytdlp_result(platform, operation, url, bool(success), kind_value, detail)
            return

        if name.lower() == self.NETEASE_PROVIDER.lower() and not success and kind_value == ENVIRONMENT_KIND:
            self._trigger_member_recheck()

    def _record_ytdlp_result(
        self,
        platform: str,
        operation: str,
        url: str,
        success: bool,
        kind: str,
        detail: Optional[str],
    ) -> None:
        """更新 yt-dlp 平台的连续失败统计，必要时安排提醒"""
        state = self._ytdlp_states.setdefault(platform, _PlatformState())

        if success:
            if state.alerted:
                self._spawn(self._send_ytdlp_recovered(platform), name=f"similubot-alert-{platform}-recovered")
            if state.streak:
                self.logger.debug(f"{platform} 恢复成功，重置连续失败计数（此前 {state.streak} 次）")
            state.streak = 0
            state.alerted = False
            state.epoch += 1
            return

        # 只有运行环境类失败计入连续失败；内容/网络/未知错误既不计数也不重置
        if kind != ENVIRONMENT_KIND:
            return

        state.streak += 1
        state.last_detail = detail
        state.last_operation = operation
        state.last_url = url
        self.logger.debug(f"{platform} 运行环境类失败，连续 {state.streak} 次")

        if state.streak >= self.YTDLP_FAILURE_THRESHOLD:
            self._spawn(
                self._send_ytdlp_alert(platform, state.streak, detail, operation, state.epoch),
                name=f"similubot-alert-{platform}-failing",
            )

    async def _send_ytdlp_alert(
        self,
        platform: str,
        streak: int,
        detail: Optional[str],
        operation: Optional[str],
        epoch: int,
    ) -> None:
        """发送 yt-dlp 平台连续失败提醒"""
        version = _get_ytdlp_version()
        summary = _summarize(detail)
        proxy_key = f"ytdlp.proxies.{platform.lower()}"

        if detail and "not a bot" in detail.lower():
            suggestion = (
                f"服务器 IP 正在被 {platform} 进行机器人验证（风控）。"
                f"请在 config.yaml 中配置 `ytdlp.cookies_file`（已登录账号导出的 Netscape 格式 cookies.txt），"
                f"或为该平台配置代理 `{proxy_key}`，然后重启机器人。"
            )
        else:
            suggestion = (
                "yt-dlp 可能已过时（平台更新后解析器失效），请升级后重启机器人：\n"
                '`pip install -U "yt-dlp[default]"`'
            )

        description = (
            f"{platform} 最近连续 {streak} 次解析/下载都因运行环境问题失败"
            f"（风控、解析器过时、CDN 拒绝等），该平台的点歌目前很可能无法使用。"
        )
        fields = [
            ("yt-dlp 版本", version or "未知（无法导入 yt_dlp）"),
            ("最近一次错误", f"[{operation or '未知操作'}] {summary}"),
            ("建议操作", suggestion),
        ]

        sent = await self.notifier.notify(
            f"ytdlp.{platform.lower()}.failing",
            f"{platform} 连续 {streak} 次运行环境类失败",
            description,
            level="error",
            fields=fields,
        )

        state = self._ytdlp_states.get(platform)
        if state is None or not (sent or not self.notifier.enabled):
            return
        if state.epoch != epoch:
            # 提醒发送期间平台已经恢复成功：补发恢复消息，避免所有者停留在"失败"状态
            await self._send_ytdlp_recovered(platform)
        else:
            state.alerted = True

    async def _send_ytdlp_recovered(self, platform: str) -> None:
        """发送 yt-dlp 平台恢复消息"""
        await self.notifier.notify(
            f"ytdlp.{platform.lower()}.recovered",
            f"{platform} 已恢复",
            f"此前连续失败的 {platform} 点歌已重新成功，无需再处理。",
            level="info",
        )

    # ------------------------------------------------------------------ 网易云会员

    def _trigger_member_recheck(self) -> None:
        """网易云出现运行环境类失败时安排一次会员状态复查（10 分钟内最多一次）"""
        if not self._member_monitoring_enabled():
            return
        now = self._clock()
        if (
            self._last_member_recheck is not None
            and now - self._last_member_recheck < self.MEMBER_RECHECK_DEBOUNCE_SECONDS
        ):
            self.logger.debug("网易云会员复查已在 10 分钟内触发过，跳过")
            return
        self._last_member_recheck = now
        self.logger.info("网易云出现运行环境类失败，立即复查会员 Cookie 状态")
        self._spawn(self.check_member_once(), name="similubot-health-member-recheck")

    async def check_member_once(self) -> Optional[str]:
        """
        执行一次会员状态探测并处理状态转换

        Returns:
            本次探测得到的状态（"valid"/"no_vip"/"invalid"/"error"/"disabled"），未配置会员认证时返回 None
        """
        if self.member_auth is None:
            return None

        async with self._member_lock:
            try:
                probe = await self.member_auth.probe_status()
                status = str(probe.status)
                detail = str(getattr(probe, "detail", "") or "")
                member_info = getattr(probe, "member_info", None)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.warning(f"网易云会员状态探测出错: {e}")
                return "error"

            if status not in ("valid", "no_vip", "invalid"):
                # error / disabled：无法判断 Cookie 状态，保持原状态
                log = self.logger.warning if status == "error" else self.logger.debug
                log(f"网易云会员状态检查未得到结论（{status}: {detail}），保持当前状态 {self._member_state}")
                return status

            previous = self._member_state
            if status == previous:
                self.logger.debug(f"网易云会员状态未变化: {status}")
                if self._member_pending_alert is not None:
                    await self._deliver_member_alert()
                return status

            self._member_state = status
            self.logger.info(f"网易云会员状态变化: {previous} -> {status}（{detail}）")
            self._member_pending_alert = self._build_member_alert(previous, status, detail, member_info)
            if self._member_pending_alert is not None:
                await self._deliver_member_alert()
            return status

    async def _deliver_member_alert(self) -> None:
        """发送当前状态对应的会员提醒；未送达时保留以便下次检查重试"""
        alert = self._member_pending_alert
        if alert is None:
            return
        sent = await self.notifier.notify(**alert)
        if sent or not self.notifier.enabled:
            self._member_pending_alert = None

    def _build_member_alert(
        self,
        previous: Optional[str],
        status: str,
        detail: str,
        member_info: Any,
    ) -> Optional[Dict[str, Any]]:
        """根据状态转换构建提醒参数，无需提醒时返回 None"""
        fields = [("检查结果", detail or "（无详细信息）")]
        nickname = getattr(member_info, "nickname", None) or "未知"
        update_hint = (
            "重新登录网易云音乐网页版（music.163.com）获取新的 MUSIC_U，"
            "更新 config.yaml 中的 `netease_member.cookies.MUSIC_U`，然后重启机器人。"
        )

        if status == "invalid":
            if previous is None:
                title = "网易云会员 Cookie 无效（启动检查）"
                opening = "启动检查发现当前配置的网易云会员 Cookie（MUSIC_U）无法登录。"
            else:
                title = "网易云会员 Cookie 已失效"
                opening = "网易云会员 Cookie（MUSIC_U）此前可用，现在已无法登录（通常是登录过期）。"
            return {
                "key": "netease.cookie_invalid",
                "title": title,
                "description": (
                    f"{opening}\n\n"
                    "**影响**：VIP / 付费歌曲无法以会员身份播放，将回退到免费外链"
                    "（部分歌曲只能播放试听片段或无法播放）。\n"
                    f"**处理**：{update_hint}"
                ),
                "level": "error",
                "fields": fields,
            }

        if status == "no_vip":
            return {
                "key": "netease.no_vip",
                "title": "网易云会员账号已没有 VIP",
                "description": (
                    f"会员 Cookie 仍可正常登录（账号：{nickname}），但该账号当前没有 VIP。\n\n"
                    "**影响**：VIP 歌曲无法以会员身份播放，将回退到免费外链"
                    "（部分歌曲只能播放试听片段或无法播放）。\n"
                    "**处理**：为该账号续费 VIP；或换用有 VIP 的账号，"
                    "更新 config.yaml 中的 `netease_member.cookies.MUSIC_U` 后重启机器人。"
                ),
                "level": "warning",
                "fields": fields,
            }

        if status == "valid" and previous in ("invalid", "no_vip"):
            return {
                "key": "netease.recovered",
                "title": "网易云会员已恢复",
                "description": (
                    f"网易云会员 Cookie 已恢复可用且账号有 VIP（账号：{nickname}），"
                    "VIP 歌曲将恢复以会员身份播放，无需再处理。"
                ),
                "level": "info",
                "fields": fields,
            }

        return None

    async def _member_loop(self) -> None:
        """会员状态检查循环：立即检查一次，之后按配置间隔检查"""
        while True:
            try:
                await self.check_member_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.error(f"网易云会员状态检查出错: {e}", exc_info=True)
            await asyncio.sleep(self._member_check_interval())

    def _member_check_interval(self) -> float:
        """会员检查间隔（秒）：必须为正数，最小 60 秒，非法时使用 3600 秒"""
        value: Any = None
        getter = getattr(self.config, "get_netease_member_validity_check_interval", None)
        if callable(getter):
            try:
                value = getter()
            except Exception:
                value = None
        if not self._is_number(value) or value <= 0:
            return float(self.DEFAULT_MEMBER_CHECK_INTERVAL_SECONDS)
        return float(max(value, self.MIN_MEMBER_CHECK_INTERVAL_SECONDS))

    # ------------------------------------------------------------------ 缓存与磁盘

    async def run_maintenance_once(self) -> None:
        """执行一次缓存维护（如有）并检查磁盘空间"""
        if self.cache_maintenance is not None:
            report = None
            try:
                result = self.cache_maintenance()
                report = await result if inspect.isawaitable(result) else result
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.error(f"缓存维护出错: {e}", exc_info=True)
            else:
                await self._check_cache_report(report)

        try:
            await self._check_disk()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.logger.error(f"磁盘空间检查出错: {e}", exc_info=True)

    async def _check_cache_report(self, report: Any) -> None:
        """缓存清理后仍超出上限时提醒"""
        if report is None:
            return
        over_limit = getattr(report, "over_limit", False)
        if not (isinstance(over_limit, bool) and over_limit):
            return

        total = getattr(report, "total_bytes", None)
        limit = getattr(report, "max_bytes", None)
        await self.notifier.notify(
            "cache.over_limit",
            "缓存清理后仍超出上限",
            (
                f"缓存清理完成后仍占用 {_format_bytes(total)}，上限为 {_format_bytes(limit)}。"
                "剩余文件都处于保护状态（正在播放、在队列中或刚刚使用过），暂时无法删除。\n\n"
                "如果持续出现，请检查队列是否异常堆积，或适当调高 `download.cache.max_size_gb` / 扩容磁盘。"
            ),
            level="warning",
        )

    async def _check_disk(self) -> None:
        """检查临时目录所在磁盘的剩余空间"""
        path = self._existing_path(self.disk_path)
        usage = shutil.disk_usage(path)
        total, free = usage.total, usage.free
        if total <= 0:
            return

        min_free_gb = self._config_number("alerts.disk_min_free_gb", self.DEFAULT_DISK_MIN_FREE_GB)
        min_free_percent = self._config_number(
            "alerts.disk_min_free_percent", self.DEFAULT_DISK_MIN_FREE_PERCENT
        )
        free_percent = free / total * 100

        if free >= min_free_gb * _GIB and free_percent >= min_free_percent:
            self.logger.debug(
                f"磁盘空间正常: 剩余 {free / _GIB:.1f} GB / {total / _GIB:.1f} GB（{free_percent:.1f}%）"
            )
            return

        await self.notifier.notify(
            "disk.low",
            "磁盘空间不足",
            (
                f"临时目录 `{self.disk_path}` 所在磁盘剩余 {free / _GIB:.1f} GB / 共 {total / _GIB:.1f} GB"
                f"（{free_percent:.1f}%），低于告警阈值（{min_free_gb:g} GB 或 {min_free_percent:g}%）。\n\n"
                "空间耗尽后歌曲下载会失败。请清理磁盘，或调小 `download.cache.max_size_gb`。"
            ),
            level="warning",
            fields=[
                ("剩余空间", f"{free / _GIB:.1f} GB"),
                ("磁盘总量", f"{total / _GIB:.1f} GB"),
            ],
        )

    @staticmethod
    def _existing_path(path: str) -> str:
        """返回路径自身或最近的已存在上级目录（临时目录可能尚未创建）"""
        current = os.path.abspath(path or ".")
        while not os.path.exists(current):
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        return current

    async def _maintenance_loop(self) -> None:
        """维护循环：立即执行一次，之后按配置间隔执行"""
        while True:
            try:
                await self.run_maintenance_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.error(f"维护任务出错: {e}", exc_info=True)
            await asyncio.sleep(self._maintenance_interval_seconds())

    def _maintenance_interval_seconds(self) -> float:
        """维护间隔（秒），读取 download.cache.maintenance_interval_minutes"""
        minutes = self._config_number(
            "download.cache.maintenance_interval_minutes", self.DEFAULT_MAINTENANCE_INTERVAL_MINUTES
        )
        if minutes <= 0:
            minutes = self.DEFAULT_MAINTENANCE_INTERVAL_MINUTES
        return float(minutes) * 60

    # ------------------------------------------------------------------ 配置

    @staticmethod
    def _is_number(value: Any) -> bool:
        """是否为有限的 int/float（排除 bool）"""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        return math.isfinite(value)

    def _config_number(self, key: str, default: float) -> float:
        """读取数值配置：只接受非负的 int/float（排除 bool），否则返回默认值"""
        getter = getattr(self.config, "get", None)
        if not callable(getter):
            return default
        try:
            value = getter(key, default)
        except Exception:
            return default
        if not self._is_number(value) or value < 0:
            return default
        return value
