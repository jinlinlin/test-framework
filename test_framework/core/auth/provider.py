"""
登录编排入口模块 — 解析链调度与 Uniresearch 默认 Provider 实现。

设计模式：责任链（缓存 → 静默续期 → API 密码 → 浏览器滑块）+ 注册表单例（Provider）
职责：
    - login()：面向 API 侧用例的统一取 token 入口，按解析链逐级尝试，
      命中即止，全败抛 LoginFailureError 体系
    - UniresearchLoginProvider：实现 base.LoginProvider 契约，供 UI 自动化
      栈在自持浏览器的 fixture 内复用同一套登录实现
    - set/get_login_provider：项目可注册定制 Provider 覆盖默认实现

依赖：
    - state_store（缓存级）/ api_login（续期与密码级）/ browser_login（浏览器级）

说明：
    解析链取舍（产品事实，按成本从低到高）：
        1. storage_state 缓存——零网络，但只在"本地写入时间 + 签发寿命"
           推算的有效期内才交货（本产品的 JWT exp 指向 2033 年，不可当判据）
        2. refresh_token 静默续期——免验证码的纯 API 调用（~0.3s），
           成功本身就是服务端认账的活性证明
        3. API 密码登录——开启验证码的环境必然被拒，仅作策略关闭环境的捷径
        4. 浏览器滑块——兜底的真实登录路径（弹浏览器、耗时 ~30s），成功后
           回写缓存使下一轮直接命中第 1/2 级

    边界划分（2026-11-23 重划）："能不能拿到有效 token"属能力，归框架；
    "要不要把 token 回写进用例栈 .env"属副作用，仍归调用方。旧实现把两者
    绑在一起外包给用例侧（注释原话："REFRESH_TOKEN 续期不在本链内"），
    后果是用例侧谁忘了自己补一级，谁就吃隔天 401——同一个入口而两条路径
    保护级别不同，属抽象泄漏。现框架自己保证交出去的东西在有效期内，
    续期令牌则经 TokenBundle.refresh_token 交给调用方自行决定是否落盘。

作者：framework-team
版本：1.0.0
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from . import api_login, browser_login, state_store
from .account import AccountCredential
from .base import (
    LoginFailureError,
    LoginProvider,
    PageType,
)
from .signals import LoginSignalConfig, set_login_signals

# uniresearch 产品默认登录判定信号：URL 含 #/login 即在登录页（负面），
# 离开登录页且非空白即视为已登录（正面信号留空——首页元素随版本变化快，
# 保守用 URL 判定，与权威实现 _url_indicates_logged_in 规则 3 一致）
UNIRESEARCH_SIGNALS = LoginSignalConfig(
    login_url_patterns=["#/login"],
    login_page_placeholder="请输入手机号",
)


@dataclass(frozen=True)
class TokenBundle:
    """一次取 token 的结果（不可变值对象）。

    Attributes:
        access_token: 登录态 token。
        refresh_token: 续期令牌；None 表示本次没能从任何地方拿到它。
            这里故意不用空串——同一字段有时是真值、有时是占位空串，
            会让调用方把"没去取"误读成"确实没有"（隔天 401 的帮凶之一）。
        source: 命中层级——"cache"（零成本复用）/ "refresh"（静默续期）/
            "api" / "browser"（真实登录）。用例侧据此打印降级提示，
            排障时区分登录链哪级在起作用。
    """

    access_token: str
    refresh_token: Optional[str] = None
    source: str = "cache"

    def to_dict(self) -> dict:
        """兼容旧 dict 消费形态（{"access_token", "refresh_token"}）。"""
        return {"access_token": self.access_token, "refresh_token": self.refresh_token}


def login(account: Optional[AccountCredential] = None, base_url: str = "",
          force: bool = False,
          options: browser_login.BrowserLoginOptions = browser_login.DEFAULT_OPTIONS,
          refresh_token: Optional[str] = None) -> TokenBundle:
    """统一取 token 入口：缓存 → 静默续期 → API 密码 → 浏览器滑块，逐级降级。

    Args:
        account: 账号凭证；None 时按主账号从环境变量解析（LOGIN_USERNAME 等）。
        base_url: API 形态地址（必填，如 https://host/restapi）。
        force: True 时跳过缓存强制重登（等效 AUTH_STORAGE_REFRESH=1）；
            语义是不信任任何己有登录态，因此静默续期级也一并绕过。
        options: 浏览器级参数集（仅第四级用到）。
        refresh_token: 调用方自持的续期令牌（如用例栈 .env 的 REFRESH_TOKEN）；
            传入则优先用它续期，未传则用缓存快照里的 refreshToken。
            位置参末尾是为了不打乱已有调用方的 options 位参。

    Returns:
        TokenBundle（source 标记命中层级）。

    Raises:
        LoginCredentialError: 账号缺失/凭证为空。
        LoginFailureError: 四级全部失败（信息含各级失败原因摘要）。
    """
    account = account or AccountCredential.from_env("")
    if not base_url:
        raise LoginFailureError("login() 缺少 base_url：登录链各级都依赖被测地址")

    bypass_cache = force or state_store.refresh_requested()
    if bypass_cache:
        state_store.clear_cache(account.label)

    reasons: List[str] = []

    # ── 第 1 级：storage_state 缓存复用（零浏览器、零 API 调用）──
    # 只在"写入时间 + 签发寿命"仍覆盖当下时才交货，过期缓存不再短路。
    # force/强制刷新时整级绕过：xdist 下 clear_cache 只删 worker 副本，
    # 紧接着 load_cached_state 的播种又会从主标签文件把它复制回来
    cached = None if bypass_cache else state_store.load_cached_state(
        account.label, base_url)
    if cached is not None and cached.fresh:
        return TokenBundle(cached.access_token, cached.refresh_token, "cache")

    # ── 第 2 级：refresh_token 静默续期（免验证码，约 0.3s）──
    # 缓存过期不代表登录态死透：快照里的 refreshToken 往往仍可用，
    # 而续期成功本身就是服务端认账的活性证明，比盲返旧 token 安全。
    # 强制重登的语义是"不信任任何己有登录态"，因此连同传入的 refresh_token 一并忽略
    bearer = None if bypass_cache else (
        refresh_token or (cached.refresh_token if cached else None))
    if bearer:
        try:
            result = api_login.refresh_login(bearer, base_url)
            return TokenBundle(
                result["access_token"],
                result.get("refresh_token") or bearer,
                "refresh",
            )
        except LoginFailureError as exc:
            reasons.append(f"续期：{exc}")
    else:
        reasons.append("续期：无 refresh_token 可用（未传入且缓存快照里也没有）")

    # ── 第 3 级：API 密码登录（验证码开启时预期失败，静默降级）──
    try:
        result = api_login.password_login(account, base_url)
        return TokenBundle(result["access_token"], result.get("refresh_token") or None, "api")
    except LoginFailureError as exc:
        reasons.append(f"API：{exc}")

    # ── 第 4 级：浏览器滑块登录（真实登录，回写缓存）──
    try:
        result = browser_login.browser_login(account, base_url, options)
        return TokenBundle(
            result["access_token"], result.get("refresh_token") or None, "browser")
    except LoginFailureError as exc:
        reasons.append(f"浏览器：{exc}")

    raise LoginFailureError(
        f"账号 {account.label or '主账号'} 四级解析链全部失败 —— {'；'.join(reasons)}"
    )


class UniresearchLoginProvider(LoginProvider):
    """Uniresearch 产品默认登录 Provider（供 UI 栈 fixture 注入）。

    与 login() 便捷入口的分工：本类面向"调用方已有 Page"的 UI 场景
    （浏览器生命周期归 fixture），login() 面向"只要 token"的 API 场景；
    两者底层同为 browser_login.perform_login 一份实现。
    """

    def __init__(self, base_url: str,
                 account: Optional[AccountCredential] = None,
                 options: browser_login.BrowserLoginOptions = browser_login.DEFAULT_OPTIONS) -> None:
        """绑定被测地址与账号（账号缺省时延迟到登录动作再按环境变量解析）。"""
        self.base_url = base_url
        self.account = account
        self.options = options
        # 信号注册幂等覆盖：UI 栈可在构造后另行 set_login_signals 定制
        set_login_signals(UNIRESEARCH_SIGNALS)

    def perform_login(self, page: PageType, storage_path: Path) -> bool:
        """在既有 page 上执行完整滑块登录并回写 storage_path。失败抛异常体系。"""
        account = self.account or AccountCredential.from_env("")
        login_url = f"{browser_login.web_url_from_api(self.base_url)}/#/login"
        browser_login.perform_login(page, account, login_url, self.options, storage_path)
        return True

    def is_logged_in(self, page: PageType, *, target_url: Optional[str] = None) -> bool:
        """导航到目标页（缺省站点根）后按 URL 信号轮询判定登录态。"""
        import time as _time

        probe = target_url or browser_login.web_url_from_api(self.base_url)
        try:
            page.goto(probe, wait_until="domcontentloaded", timeout=self.options.nav_timeout_ms)
        except Exception:
            return False
        deadline = _time.monotonic() + 8.0
        while _time.monotonic() < deadline:
            url = page.url or ""
            signals = UNIRESEARCH_SIGNALS
            if any(pat in url for pat in signals.login_url_patterns):
                return False
            if signals.login_page_placeholder:
                try:
                    if page.get_by_placeholder(signals.login_page_placeholder).is_visible(timeout=500):
                        return False
                except Exception:
                    pass
            if url and "about:blank" not in url:
                return True
            page.wait_for_timeout(350)
        return False


# ── Provider 注册表（模块级单例，与 signals 注册表平行）──

_provider: Optional[LoginProvider] = None


def set_login_provider(provider: LoginProvider) -> None:
    """注册项目 LoginProvider（通常在用例栈 conftest 中调用一次）。"""
    global _provider
    _provider = provider


def get_login_provider() -> Optional[LoginProvider]:
    """获取已注册 Provider；未注册返回 None（调用方自行回退默认实现）。"""
    return _provider
