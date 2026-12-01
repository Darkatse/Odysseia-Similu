"""
机器人所有者运维提醒

当服务出现只有所有者才能修复的问题（网易云会员 Cookie 失效、yt-dlp 被风控或过时、
磁盘空间不足等）时，通过 Discord 私信通知机器人所有者（config.yaml 中的 bot.owner_id）。

设计要点：
- 日志是兜底渠道：每条提醒都会写入 "similubot.alerts" 日志，无论私信是否发出
- 每个提醒键（key）有独立的冷却时间（默认 6 小时，仅保存在内存中，重启后会重新提醒）
- 发送前先占用冷却槽位，保证并发的同键提醒只发送一次；临时性失败会释放槽位以便稍后重试
- 所有者关闭私信（Forbidden）或用户不存在（NotFound）时，在一个冷却周期内暂停全部私信
- notify() 永不抛出异常（取消除外）
"""

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import discord


# 提醒内容统一写入该日志，作为私信之外的兜底渠道
alert_logger = logging.getLogger("similubot.alerts")

# 提醒级别对应的嵌入消息颜色
_LEVEL_COLOURS = {
    "info": discord.Colour.green(),
    "warning": discord.Colour.orange(),
    "error": discord.Colour.red(),
}

# 提醒级别对应的日志级别（日志作为兜底渠道）
_LEVEL_LOG = {
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.WARNING,
}

# Discord 嵌入消息长度限制
_TITLE_LIMIT = 256
_DESCRIPTION_LIMIT = 4096
_FIELD_NAME_LIMIT = 256
_FIELD_VALUE_LIMIT = 1024
_MAX_FIELDS = 25

# 获取用户与发送私信的超时时间（秒），不包含等待机器人就绪的时间
_SEND_TIMEOUT_SECONDS = 30.0


def _truncate(text: str, limit: int) -> str:
    """截断文本到指定长度，超出部分以省略号代替"""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def normalize_owner_id(owner_id: Any) -> Optional[int]:
    """
    规范化所有者 ID

    接受正整数或纯数字字符串；None、0、布尔值、负数以及其他任意对象（例如测试中的 MagicMock）
    一律视为未配置。

    Args:
        owner_id: 原始配置值

    Returns:
        合法的 Discord 用户 ID，或 None
    """
    if isinstance(owner_id, bool):
        return None
    if isinstance(owner_id, int):
        return owner_id if owner_id > 0 else None
    if isinstance(owner_id, str):
        text = owner_id.strip()
        if text.isascii() and text.isdigit():
            value = int(text)
            return value if value > 0 else None
    return None


class OwnerNotifier:
    """
    所有者私信提醒器

    通过 notify() 发送带冷却的运维提醒。所有提醒都会写入日志；
    配置了所有者 ID 时额外以私信嵌入消息的形式发送给所有者。
    """

    FOOTER_TEXT = "Odysseia-Similu 运维提醒"

    def __init__(
        self,
        bot: Any,
        owner_id: Any,
        cooldown_seconds: float = 6 * 3600,
        clock: Callable[[], float] = time.monotonic,
    ):
        """
        初始化提醒器

        Args:
            bot: Discord 机器人实例（需提供 wait_until_ready / get_user / fetch_user）
            owner_id: 所有者用户 ID（int、数字字符串、None 或其他无效值）
            cooldown_seconds: 每个提醒键的冷却时间（秒）
            clock: 单调时钟，测试时可注入
        """
        self.logger = logging.getLogger("similubot.owner_notifier")
        self.bot = bot
        self.owner_id: Optional[int] = normalize_owner_id(owner_id)
        try:
            self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        except (TypeError, ValueError):
            self.cooldown_seconds = 6 * 3600.0
        self._clock = clock

        # 提醒键 -> 占用冷却槽位的时间
        self._reserved: Dict[str, float] = {}
        # 所有者无法接收私信时，暂停全部私信直到该时间
        self._dm_suppressed_until: Optional[float] = None

        if self.owner_id is None:
            self.logger.info("未配置机器人所有者 ID（bot.owner_id），运维提醒仅写入日志")
        else:
            self.logger.debug(f"运维提醒将私信发送给所有者 {self.owner_id}")

    @property
    def enabled(self) -> bool:
        """是否配置了所有者 ID（即是否会尝试发送私信）"""
        return self.owner_id is not None

    async def notify(
        self,
        key: str,
        title: str,
        description: str,
        *,
        level: str = "warning",
        fields: Optional[Sequence[Tuple[str, str]]] = None,
    ) -> bool:
        """
        发送一条运维提醒

        Args:
            key: 提醒键，用于冷却去重（例如 "netease.cookie_invalid"）
            title: 标题
            description: 正文
            level: 级别 "info" / "warning" / "error"
            fields: 额外字段 [(名称, 内容), ...]

        Returns:
            私信成功发送返回 True；仅写入日志（冷却中、未配置所有者、发送失败）返回 False
        """
        try:
            return await self._notify(key, title, description, level, fields)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # 兜底：提醒失败绝不能影响调用方
            self.logger.error(f"发送运维提醒时出现意外错误 ({key}): {e}", exc_info=True)
            return False

    async def _notify(
        self,
        key: str,
        title: str,
        description: str,
        level: str,
        fields: Optional[Sequence[Tuple[str, str]]],
    ) -> bool:
        """notify 的实际实现"""
        key = str(key)
        title = str(title)
        description = str(description)
        if level not in _LEVEL_COLOURS:
            level = "warning"
        field_list = self._normalize_fields(fields)

        # 日志兜底：无论私信是否发出，都完整记录提醒内容
        self._log_alert(key, title, description, level, field_list)

        if self.owner_id is None:
            return False

        now = self._clock()
        reserved_at = self._reserved.get(key)
        if reserved_at is not None and now - reserved_at < self.cooldown_seconds:
            remaining = self.cooldown_seconds - (now - reserved_at)
            self.logger.debug(f"运维提醒 {key} 处于冷却期（剩余 {remaining:.0f} 秒），跳过私信")
            return False

        if self._dm_suppressed_until is not None:
            if now < self._dm_suppressed_until:
                remaining = self._dm_suppressed_until - now
                self.logger.debug(f"所有者私信暂停中（剩余 {remaining:.0f} 秒），提醒 {key} 仅写入日志")
                return False
            self._dm_suppressed_until = None

        # 先占用冷却槽位再发送，保证并发的同键提醒只发送一次
        self._reserved[key] = now
        try:
            await self._send(title, description, level, field_list)
        except (discord.Forbidden, discord.NotFound) as e:
            # 所有者关闭了私信或用户不存在：一个冷却周期内不再尝试任何私信，保留该键的槽位
            self._dm_suppressed_until = self._clock() + self.cooldown_seconds
            self.logger.warning(
                f"无法私信机器人所有者 {self.owner_id}（{type(e).__name__}: {e}），"
                f"{self.cooldown_seconds / 3600:.1f} 小时内运维提醒仅写入日志"
            )
            return False
        except (discord.HTTPException, asyncio.TimeoutError, OSError) as e:
            # 临时性错误：释放槽位，允许稍后的调用重试
            self._release(key, now)
            self.logger.warning(f"运维提醒 {key} 私信发送失败（{type(e).__name__}: {e}），稍后可重试")
            return False
        except asyncio.CancelledError:
            self._release(key, now)
            raise
        except Exception as e:
            # 非预期错误（通常是程序缺陷）：保留槽位，避免在冷却期内反复报错
            self.logger.error(f"运维提醒 {key} 私信发送出现意外错误: {e}", exc_info=True)
            return False

        self.logger.info(f"已私信所有者运维提醒: {key} - {title}")
        return True

    def _release(self, key: str, reserved_at: float) -> None:
        """释放提醒键的冷却槽位（仅当槽位仍由本次调用占用时）"""
        if self._reserved.get(key) == reserved_at:
            del self._reserved[key]

    async def _send(
        self,
        title: str,
        description: str,
        level: str,
        fields: List[Tuple[str, str]],
    ) -> None:
        """构建嵌入消息并私信发送给所有者"""
        await self.bot.wait_until_ready()
        embed = self._build_embed(title, description, level, fields)
        await asyncio.wait_for(self._deliver(embed), timeout=_SEND_TIMEOUT_SECONDS)

    async def _deliver(self, embed: discord.Embed) -> None:
        """获取所有者用户对象并发送私信"""
        user = self.bot.get_user(self.owner_id)
        if user is None:
            user = await self.bot.fetch_user(self.owner_id)
        await user.send(embed=embed)

    def _build_embed(
        self,
        title: str,
        description: str,
        level: str,
        fields: List[Tuple[str, str]],
    ) -> discord.Embed:
        """构建提醒嵌入消息"""
        embed = discord.Embed(
            title=_truncate(title, _TITLE_LIMIT),
            description=_truncate(description, _DESCRIPTION_LIMIT),
            colour=_LEVEL_COLOURS[level],
            timestamp=datetime.now(timezone.utc),
        )
        for name, value in fields[:_MAX_FIELDS]:
            embed.add_field(
                name=_truncate(name or "—", _FIELD_NAME_LIMIT),
                value=_truncate(value or "—", _FIELD_VALUE_LIMIT),
                inline=False,
            )
        embed.set_footer(text=self.FOOTER_TEXT)
        return embed

    @staticmethod
    def _normalize_fields(fields: Optional[Sequence[Tuple[str, str]]]) -> List[Tuple[str, str]]:
        """把字段规范化为 (str, str) 列表，忽略格式不正确的项"""
        result: List[Tuple[str, str]] = []
        if not fields:
            return result
        for item in fields:
            try:
                name, value = item
            except (TypeError, ValueError):
                continue
            result.append((str(name), "" if value is None else str(value)))
        return result

    def _log_alert(
        self,
        key: str,
        title: str,
        description: str,
        level: str,
        fields: List[Tuple[str, str]],
    ) -> None:
        """把提醒完整写入告警日志"""
        message = f"[运维提醒][{level}][{key}] {title}: {description}"
        if fields:
            message += " | " + "; ".join(f"{name}: {value}" for name, value in fields)
        alert_logger.log(_LEVEL_LOG[level], message)
