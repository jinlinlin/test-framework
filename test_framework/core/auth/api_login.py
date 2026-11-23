"""
API 密码登录模块 — OAuth2 password 模式的 token 获取。

设计模式：纯函数客户端（httpx，可注入 transport 供离线契约测试）
职责：
    - POST {base_url}/uniplore-server-auth/oauth2/token，grant_type=password
    - 同端点 grant_type=refresh_token 静默续期（免验证码，解析链第 2 级）
    - 明文密码 MD5 化（已是 32 位十六进制则视为已哈希，直接透传）
    - 兼容两种真实响应形态提取 token：顶层 access_token 与 data.accessToken
    - 业务码拒绝（网关 HTTP 200 + body.code != 200）判定为登录失败

依赖：
    - core.auth.base.LoginFailureError / LoginCredentialError
    - core.auth.account.AccountCredential
    - httpx

说明：
    产品事实（用户确认，2026-11-11）：网关开启验证码校验后，本路径的
    captchaVerifyParam 无法提供，API 密码登录**不可作为依赖路径**——
    保留它的意义在于验证码策略关闭的环境（历史 pre 曾偶然成功）可以
    省一次浏览器启动，以及让 provider 解析链语义完整。失败属预期内，
    provider 会静默降级到浏览器登录。

作者：framework-team
版本：1.0.0
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, Optional

import httpx

from .account import AccountCredential
from .base import LoginCredentialError, LoginFailureError

# OAuth2 客户端 Basic 凭证（Base64 "3:uniplore-server-research"）：
# 公开客户端标识而非用户机密，与用例栈 config.DEFAULT_AUTHORIZATION、
# 仓库 README 示例同源；凭据出库治理属既定 P3 挂账，本处不独自决策
OAUTH_BASIC = "Mzp1bmlwbG9yZS1zZXJ2ZXItcmVzZWFyY2g="

# OAuth2 token 接口路径（相对 API base_url）
TOKEN_PATH = "/uniplore-server-auth/oauth2/token"

LOGIN_TIMEOUT = 30.0  # 登录请求超时（秒）


def md5_password(password: str) -> str:
    """明文密码转 32 位小写 MD5；已是 32 位十六进制则视为已哈希直接返回。"""
    if len(password) == 32 and all(c in "0123456789abcdef" for c in password.lower()):
        return password.lower()
    return hashlib.md5(password.encode("utf-8")).hexdigest()


def _business_code_ok(code: Any) -> bool:
    """业务码是否放行：缺失/空视为无业务码包装（放行），否则取整数比 200/0。

    按字符串形态也放行（"200"）：网关不同版本对 code 的类型口径不一致，
    旧写法 `code not in (200, 0)` 会把字符串 "200" 误判为登录被拒。
    """
    if code is None or code == "":
        return True
    try:
        return int(code) in (200, 0)
    except (TypeError, ValueError):
        return False


def parse_token_response(payload: Dict[str, Any]) -> Dict[str, str]:
    """从真实响应形态解析 token 字段，两种已知结构都收口在这里。

    Args:
        payload: oauth2/token 响应 JSON。

    Returns:
        {"access_token": ..., "refresh_token": ..., "token_type": ...}

    Raises:
        LoginFailureError: 业务码拒绝或响应中无 access_token 时抛出，
            信息含业务码/响应片段便于排障。
    """
    code = payload.get("code")
    if not _business_code_ok(code):
        msg = payload.get("msg", payload.get("message", ""))
        raise LoginFailureError(f"登录被业务码拒绝：{msg} (code={code})")

    data = payload.get("data") or {}
    access_token = (
        payload.get("access_token")
        or data.get("accessToken")
        or data.get("access_token")
    )
    if not access_token:
        snippet = str(payload)[:200]
        raise LoginFailureError(f"响应中无 access_token：{snippet}")

    return {
        "access_token": str(access_token),
        "refresh_token": str(
            payload.get("refresh_token") or data.get("refreshToken") or ""
        ),
        "token_type": str(payload.get("token_type", "bearer")),
    }


def _token_request(
    base_url: str,
    body: Dict[str, Any],
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, str]:
    """oauth2/token 端点的唯一出口：拼 URL、发 POST、校 HTTP 码、解 token。

    password 与 refresh_token 两种 grant_type 同端点同响应形态，
    差异只在请求体，因此只维护一份发送与报错逻辑。
    """
    url = f"{base_url.rstrip('/')}{TOKEN_PATH}"
    headers = {
        "Authorization": f"Basic {OAUTH_BASIC}",
        "Content-Type": "application/json;charset=UTF-8",
        "Accept": "application/json, text/plain, */*",
    }

    try:
        with httpx.Client(timeout=LOGIN_TIMEOUT, verify=False, transport=transport) as client:
            resp = client.post(url, json=body, headers=headers)
    except httpx.RequestError as exc:
        raise LoginFailureError(f"登录请求失败：{exc}")

    if resp.status_code == 404:
        # 404 的排查方向与 401 完全相反：请求根本没打到 auth 服务（环境改版或
        # 网关前缀变更），而不是凭证/令牌失效。混在一起报错会让人白查一轮账号。
        # 实测对照（2026-11-23）：同一拼法在 prod（app.uniresearch.cn/restapi）返
        # 回 401，在已改挂 OnlyOffice 的旧 pre host 返回 Express 风格 404。
        raise LoginFailureError(
            f"登录端点不可达 HTTP 404：{url}（网关路径或环境地址已变更，非凭证问题）"
        )

    if resp.status_code != 200:
        raise LoginFailureError(f"登录失败 HTTP {resp.status_code}：{resp.text[:300]}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise LoginFailureError(f"登录响应非合法 JSON：{exc}，body: {resp.text[:200]}")

    return parse_token_response(payload)


def password_login(
    account: AccountCredential,
    base_url: str,
    captcha: str = "",
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, str]:
    """通过 OAuth2 password 模式登录并返回 token 信息。

    Args:
        account: 账号凭证（label 仅用于错误信息定位，不参与请求）。
        base_url: API 地址（可带 /restapi 后缀，内部按其原样拼接——网关
            登录端点就挂在 API 前缀下，与浏览器登录的前端地址不同）。
        captcha: 验证码校验参数；开启验证码的环境传空必然被拒（见模块说明）。
        transport: httpx 传输层注入点，离线契约测试用 MockTransport 打桩，
            生产路径保持 None 走真实网络。

    Returns:
        parse_token_response 的 token 字典。

    Raises:
        LoginCredentialError: 账号字段为空。
        LoginFailureError: 网络错误、HTTP 非 200、业务码拒绝、无 token。
    """
    if not account.username or not account.password:
        raise LoginCredentialError(f"账号 {account.label or '主账号'} 凭证为空，无法 API 登录")

    return _token_request(base_url, {
        "grant_type": "password",
        "username": account.username,
        "password": md5_password(account.password),
        "captchaVerifyParam": captcha,
    }, transport)


def refresh_login(
    refresh_token: str,
    base_url: str,
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, str]:
    """用 refresh_token 静默换新 access_token（grant_type=refresh_token）。

    为什么它是解析链里最划算的一级：不弹浏览器、不拖滑块、约 0.3s，
    且成功本身就是一个“服务端认账”的活性证明（旧 token 死的对账结果）。

    Args:
        refresh_token: 上次登录/续期拿到的续期令牌。
        base_url: API 地址（与 password_login 同一端点）。
        transport: 离线契约测试的 httpx 传输层注入点。

    Returns:
        parse_token_response 的 token 字典；响应未下发新 refreshToken 时
        原样回传传入的那个（令牌滚动可选，不能因后端不返就弄丢手里的）。

    Raises:
        LoginCredentialError: refresh_token 为空。
        LoginFailureError: 网络错误、HTTP 非 200、业务码拒绝、无 token。
    """
    if not refresh_token:
        raise LoginCredentialError("无 refresh_token，无法静默续期")

    result = _token_request(base_url, {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }, transport)
    if not result.get("refresh_token"):
        result["refresh_token"] = refresh_token
    return result
