"""
音频提供者错误类型

提供者在无法完成提取/下载时抛出 ProviderError，携带面向用户的原因说明
以及错误类别，供上层展示给用户并用于运维告警统计。
"""

from typing import Optional


class ErrorKind:
    """错误类别常量"""

    CONTENT = "content"          # 内容本身的问题：已删除、私有、地区限制、需要会员、文件损坏等
    ENVIRONMENT = "environment"  # 运行环境问题：风控、解析器过时、CDN 拒绝等（通常需要运维介入）
    NETWORK = "network"          # 网络波动：超时、连接重置等
    UNKNOWN = "unknown"

    ALL = (CONTENT, ENVIRONMENT, NETWORK, UNKNOWN)


class ProviderError(Exception):
    """
    提供者错误

    Attributes:
        user_message: 可直接展示给用户的中文原因
        kind: 错误类别（ErrorKind 中的常量）
        detail: 原始技术细节（仅用于日志）
    """

    def __init__(self, user_message: str, kind: str = ErrorKind.UNKNOWN, detail: Optional[str] = None):
        super().__init__(user_message)
        self.user_message = user_message
        self.kind = kind if kind in ErrorKind.ALL else ErrorKind.UNKNOWN
        self.detail = detail

    def __str__(self) -> str:
        return self.user_message


class ProviderMessage(str):
    """
    携带错误类别的面向用户消息

    是 str 的子类：现有代码把它当普通字符串展示/比较都不受影响；
    需要区分错误类别的地方（如播放循环的网络重试与熔断）读取 `.kind`。
    """

    kind: str

    def __new__(cls, message: str, kind: str = ErrorKind.UNKNOWN):
        obj = super().__new__(cls, message)
        obj.kind = kind if kind in ErrorKind.ALL else ErrorKind.UNKNOWN
        return obj


def error_kind_of(message) -> Optional[str]:
    """读取消息的错误类别；普通字符串或 None 返回 None"""
    return getattr(message, "kind", None)
