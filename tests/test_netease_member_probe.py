"""
网易云会员状态探测（probe_status）测试

覆盖探测结果分类表（valid / no_vip / invalid / error / disabled），
并确认重构后 check_member_status 的返回值、缓存与 auto_disable_on_invalid 行为保持不变，
以及探测结果和日志中不包含 Cookie 值。
"""

import asyncio
import json
import logging
import time
from unittest.mock import MagicMock, Mock, patch

import aiohttp
import pytest

import similubot.utils.netease_member as netease_member
from similubot.utils.config_manager import ConfigManager
from similubot.utils.netease_member import MemberInfo, MemberProbe, NetEaseMemberAuth


MUSIC_U = "SECRET_MUSIC_U_VALUE_0123456789abcdef"
CSRF = "SECRETCSRF0123456789"


# ----------------------------------------------------------------------
# 伪造的 aiohttp 会话（仅支持 post）
# ----------------------------------------------------------------------

class FakeJSONResponse:
    def __init__(self, status=200, payload=None, json_error=None, text=""):
        self.status = status
        self._payload = payload
        self._json_error = json_error
        self._text = text

    async def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSessionFactory:
    """替代 aiohttp.ClientSession：按顺序返回预设响应并记录请求"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.session_kwargs = []

    def __call__(self, *args, **kwargs):
        self.session_kwargs.append(kwargs)
        return _FakeSession(self)


class _FakeSession:
    def __init__(self, factory):
        self._factory = factory

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        self._factory.calls.append((url, kwargs))
        response = self._factory.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def forbid_network():
    """任何 ClientSession 创建都视为测试失败"""
    return patch.object(aiohttp, "ClientSession", MagicMock(side_effect=AssertionError("不应发起网络请求")))


@pytest.fixture(autouse=True)
def fake_weapi_encrypt(monkeypatch):
    """替换 WEAPI 加密，使测试不依赖 cryptography 库"""
    monkeypatch.setattr(netease_member, "weapi_encrypt", lambda params: {"params": "p", "encSecKey": "k"})


def make_config(enabled=True, music_u=MUSIC_U, auto_disable=True):
    config = Mock(spec=ConfigManager)
    config.is_netease_member_enabled.return_value = enabled
    config.get_netease_member_music_u.return_value = music_u
    config.get_netease_member_csrf_token.return_value = CSRF
    config.get_netease_member_additional_cookies.return_value = {}
    config.get_netease_member_cache_expiry_time.return_value = 1800
    config.should_mask_netease_member_sensitive_data.return_value = True
    config.should_log_netease_member_authentication.return_value = True
    config.should_netease_member_auto_disable_on_invalid.return_value = auto_disable
    return config


def ok_payload(vip_type=11):
    return {"code": 200, "account": {"id": 42}, "profile": {"nickname": "测试账号", "vipType": vip_type}}


def cached_member():
    return MemberInfo(user_id=1, nickname="旧缓存", vip_type=11, is_valid=True, last_check=time.time())


# (名称, 响应, 探测状态, check_member_status 是否返回 MemberInfo, 是否走 auto_disable 分支)
CASES = [
    ("valid", FakeJSONResponse(200, ok_payload(11)), "valid", True, False),
    ("no_vip", FakeJSONResponse(200, ok_payload(0)), "no_vip", True, False),
    ("missing_profile", FakeJSONResponse(200, {"code": 200, "account": {"id": 42}, "profile": None}),
     "invalid", False, False),
    ("missing_account", FakeJSONResponse(200, {"code": 200, "profile": {"nickname": "x"}}),
     "invalid", False, False),
    ("code_301", FakeJSONResponse(200, {"code": 301, "message": "需要登录"}), "invalid", False, True),
    ("other_code", FakeJSONResponse(200, {"code": -460, "message": "Cheating"}), "error", False, True),
    ("http_500", FakeJSONResponse(500, text="Internal Server Error"), "error", False, True),
    ("json_error", FakeJSONResponse(200, json_error=json.JSONDecodeError("bad", "<html>", 0)),
     "error", False, True),
    ("client_error", aiohttp.ClientConnectionError("connection reset"), "error", False, True),
    ("timeout", asyncio.TimeoutError(), "error", False, True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response, expected_status",
    [(c[1], c[2]) for c in CASES],
    ids=[c[0] for c in CASES],
)
async def test_probe_classification(response, expected_status):
    auth = NetEaseMemberAuth(make_config())
    factory = FakeSessionFactory([response])

    with patch.object(aiohttp, "ClientSession", factory):
        probe = await auth.probe_status()

    assert isinstance(probe, MemberProbe)
    assert probe.status == expected_status
    assert probe.detail
    assert MUSIC_U not in probe.detail and CSRF not in probe.detail
    assert len(factory.calls) == 1
    assert factory.session_kwargs[0]["cookies"]["MUSIC_U"] == MUSIC_U

    if expected_status in ("valid", "no_vip"):
        assert probe.member_info is not None
        assert probe.member_info.nickname == "测试账号"
        assert auth._member_info is probe.member_info
    else:
        assert probe.member_info is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response, returns_info, failure_branch",
    [(c[1], c[3], c[4]) for c in CASES],
    ids=[c[0] for c in CASES],
)
@pytest.mark.parametrize("auto_disable", [True, False])
async def test_check_member_status_behaviour_unchanged(response, returns_info, failure_branch, auto_disable):
    auth = NetEaseMemberAuth(make_config(auto_disable=auto_disable))
    old = cached_member()
    auth._member_info = old
    factory = FakeSessionFactory([response])

    with patch.object(aiohttp, "ClientSession", factory):
        result = await auth.check_member_status(force_refresh=True)

    if returns_info:
        assert isinstance(result, MemberInfo)
        assert auth._member_info is result
    else:
        assert result is None
        if failure_branch and auto_disable:
            assert auth._member_info is None
        else:
            # 缺少 profile/account 等直接返回的路径不清除缓存（与重构前一致）
            assert auth._member_info is old


@pytest.mark.asyncio
async def test_check_member_status_uses_cache_but_probe_bypasses_it():
    auth = NetEaseMemberAuth(make_config())
    cached = cached_member()
    auth._member_info = cached

    with forbid_network():
        assert await auth.check_member_status() is cached

    factory = FakeSessionFactory([FakeJSONResponse(200, ok_payload(0))])
    with patch.object(aiohttp, "ClientSession", factory):
        probe = await auth.probe_status()

    assert probe.status == "no_vip"
    assert len(factory.calls) == 1
    assert auth._member_info is probe.member_info


@pytest.mark.asyncio
async def test_probe_disabled_makes_no_request():
    auth = NetEaseMemberAuth(make_config(enabled=False))
    with forbid_network():
        probe = await auth.probe_status()
        assert await auth.check_member_status() is None
    assert probe.status == "disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize("music_u", ["", None, "short"], ids=["empty", "none", "bad_format"])
async def test_probe_missing_cookie_is_invalid(music_u):
    auth = NetEaseMemberAuth(make_config(music_u=music_u))
    old = cached_member()
    auth._member_info = old

    with forbid_network():
        probe = await auth.probe_status()
        assert await auth.check_member_status(force_refresh=True) is None

    assert probe.status == "invalid"
    assert probe.member_info is None
    assert auth._member_info is None  # 探测得出 invalid 时丢弃缓存的会员信息


@pytest.mark.asyncio
@pytest.mark.parametrize("music_u", ["", None, "short"], ids=["empty", "none", "bad_format"])
async def test_check_without_cookie_keeps_cache_like_before(music_u):
    auth = NetEaseMemberAuth(make_config(music_u=music_u))
    old = cached_member()
    auth._member_info = old
    with forbid_network():
        assert await auth.check_member_status(force_refresh=True) is None
    assert auth._member_info is old  # check_member_status 的无 Cookie 路径不走 auto_disable 分支（与重构前一致）


@pytest.mark.asyncio
async def test_probe_encryption_failure_is_error():
    auth = NetEaseMemberAuth(make_config())
    old = cached_member()
    auth._member_info = old

    with forbid_network(), \
            patch.object(netease_member, "weapi_encrypt", side_effect=ValueError("bad key")):
        probe = await auth.probe_status()
        assert await auth.check_member_status(force_refresh=True) is None

    assert probe.status == "error"
    assert auth._member_info is old  # 加密失败直接返回，不走 auto_disable 分支


@pytest.mark.asyncio
async def test_probe_never_leaks_cookie_values(caplog):
    caplog.set_level(logging.DEBUG)
    auth = NetEaseMemberAuth(make_config())
    error = aiohttp.ClientConnectionError(
        f"failed: https://music.163.com/weapi/w/nuser/account/get?csrf_token={CSRF} cookie={MUSIC_U}"
    )

    with patch.object(aiohttp, "ClientSession", FakeSessionFactory([error])):
        probe = await auth.probe_status()

    assert probe.status == "error"
    assert "ClientConnectionError" in probe.detail
    assert CSRF not in probe.detail and MUSIC_U not in probe.detail
    assert CSRF not in caplog.text and MUSIC_U not in caplog.text


@pytest.mark.asyncio
async def test_probe_never_raises():
    auth = NetEaseMemberAuth(make_config())
    auth.config.is_netease_member_enabled.side_effect = RuntimeError("config broken")
    probe = await auth.probe_status()
    assert probe.status == "error"


@pytest.mark.asyncio
async def test_invalid_probe_drops_cached_member_info():
    """强制探测发现 Cookie 已失效时，缓存中的“有效会员”不能继续被播放链路使用"""
    auth = NetEaseMemberAuth(make_config())
    auth._member_info = cached_member()

    factory = FakeSessionFactory([FakeJSONResponse(200, {"code": 200, "profile": None, "account": None})])
    with patch.object(aiohttp, "ClientSession", factory):
        probe = await auth.probe_status()

    assert probe.status == "invalid"
    assert auth._member_info is None
