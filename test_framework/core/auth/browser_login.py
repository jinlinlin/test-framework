"""
浏览器登录模块 — Playwright 自动完成滑块验证登录（唯一真实登录路径）。

设计模式：模板流程（导航 → 表单 → 滑块 → 提交 → 结果判定 → token 提取）
职责：
    - 打开前端登录页，填手机号/密码、勾协议、拖动滑块验证码、提交
    - 轮询"到达非登录页 URL / 出现错误文案"判定成败（拒绝固定长 sleep）
    - 三路提取 token：oauth2/token 响应拦截（最可靠）→ localStorage 兜底
    - 拦截到的 refreshToken 经 token_sink / 缓存回传给调用方（静默续期依赖它）
    - 登录成功后回写 storage_state 缓存，后续运行经 state_store 零浏览器复用

依赖：
    - playwright（函数内延迟 import——收集/离线场景无浏览器内核也安全）
    - core.auth.base 异常体系 / core.auth.account / core.auth.signals / state_store

说明：
    流程与参数对齐 e:\\uniresearch-test\\uniresearch-ui-automation 的
    pages/login_page.py + utils/ui_slider_actions.py（权威实现），而非
    agent-test 的简化摘取版：补齐了滑块文字就绪检查与整页刷新恢复、
    错误残留清理、"请先完成验证"触发的全流程重试、成败轮询。
    产品事实：纯 API 登录被验证码拦截，本模块恒定真实浏览器（headful）
    执行——headless 过不了滑块，不提供该开关；执行时会弹出浏览器窗口。

作者：framework-team
版本：1.0.0
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from . import state_store
from .account import AccountCredential
from .base import (
    LoginCredentialError,
    LoginFailureError,
    LoginSliderFailureError,
    LoginTimeoutError,
)
from .signals import get_login_signals

# ── 页面元素契约（uniresearch 登录页实测定位，覆盖请改参数不改源码）──

PHONE_PLACEHOLDER = "请输入手机号"
PASSWORD_PLACEHOLDER = "请输入密码"
LOGIN_BUTTON_NAME = "登录"
SLIDER_TEXT = "请按住滑块，拖动到最右边"
_AGREEMENT_TEXT = re.compile(r"阅读|同意|协议")

# 滑块选择器回退列表（首选 role 之外按优先级排列，源自权威实现）
SLIDER_SELECTORS_FALLBACK = [
    "#aliyunCaptcha-sliding-slider",
    ".slider-move",
    ".slider-btn",
    ".nc-btn",
    "[class*='slider']",
    "text=请按住滑块",
]

# 登录失败错误文案的可能挂载点（Naive UI toast + 表单校验红字 + 无障碍告警）
FAILURE_FEEDBACK_SELECTOR = (
    "[role='alert'], [role='status'], .n-message__content, .n-form-item-feedback"
)


@dataclass(frozen=True)
class BrowserLoginOptions:
    """浏览器登录可调参数集（默认值对齐源仓 config/test_config.yaml）。

    Attributes:
        timeout_ms: 元素操作默认超时。
        nav_timeout_ms: 页面导航超时。
        max_attempts: 登录全流程重试次数（含"请先完成验证"重试）。
        slider_retry: 单次流程内滑块拖动重试次数。
        slider_text_timeout_ms: 滑块文字就绪等待超时。
        base_drag_px / move_steps: 拖动基准距离与步数（2 段曲线拟人）。
        pre_drag_wait_ms / slider_settle_ms / slider_retry_wait_ms: 拖动前后等待。
        login_outcome_timeout_ms / outcome_poll_ms: 成败轮询上限与步长。
        post_slider_settle_ms: 滑块通过到点登录之间的短等，减少竞态。
        slow_mo_ms: Playwright 放慢注入（调试可视），0 关闭。
        viewport: 浏览器视口尺寸。
    """

    timeout_ms: int = 30_000
    nav_timeout_ms: int = 60_000
    max_attempts: int = 2
    slider_retry: int = 2
    slider_text_timeout_ms: int = 6_000
    base_drag_px: int = 340
    move_steps: int = 25
    pre_drag_wait_ms: int = 300
    slider_settle_ms: int = 2_000
    slider_retry_wait_ms: int = 1_500
    login_outcome_timeout_ms: int = 20_000
    outcome_poll_ms: int = 200
    post_slider_settle_ms: int = 300
    slow_mo_ms: int = 100
    viewport: Any = None  # None → 1920x1080（在 _launch 处展开，避免可变默认）


DEFAULT_OPTIONS = BrowserLoginOptions()


def web_url_from_api(base_url: str) -> str:
    """API 地址转前端地址：登录页挂在站点根，去 /restapi 后缀。"""
    url = (base_url or "").rstrip("/")
    if url.endswith("/restapi"):
        url = url[: -len("/restapi")]
    return url


def _slider_text_visible(page: Any, timeout_ms: int) -> bool:
    """滑块文字是否已就绪（不做刷新——刷新会清空已填表单，由上层决定恢复策略）。"""
    try:
        page.get_by_text(SLIDER_TEXT, exact=False).wait_for(
            state="visible", timeout=timeout_ms
        )
        return True
    except Exception:
        return False


def _find_visible_slider(page: Any) -> Optional[Any]:
    """按回退列表找第一个可见滑块元素；无滑块返回 None（可能本来不需要验证）。"""
    try:
        role_slider = page.get_by_role("slider")
        if role_slider.count() > 0 and role_slider.first.is_visible():
            return role_slider.first
    except Exception:
        pass
    for selector in SLIDER_SELECTORS_FALLBACK:
        try:
            loc = page.locator(selector).first
            if loc.count() > 0 and loc.is_visible():
                return loc
        except Exception:
            continue
    return None


def _drag_slider(page: Any, opts: BrowserLoginOptions) -> bool:
    """拖动滑块验证码（2 段曲线拟人 + 重试）；无滑块视为通过。

    Returns:
        True=验证通过或无需验证；False=重试耗尽仍未通过（不抛错，
        由调用方决定"带警告提交"还是终止——源仓权威行为如此）。
    """
    import random

    for attempt in range(opts.slider_retry):
        slider = _find_visible_slider(page)
        if slider is None:
            return True  # 本次流程未出现滑块（策略性放行），直接通过
        try:
            slider.wait_for(state="visible", timeout=5_000)
            time.sleep(opts.pre_drag_wait_ms / 1000.0)
            bbox = slider.bounding_box()
            if not bbox:
                continue
            start_x = bbox["x"] + bbox["width"] * 0.1
            start_y = bbox["y"] + bbox["height"] / 2
            w = bbox["width"]
            drag = opts.base_drag_px if w < 100 else min(opts.base_drag_px, w * 0.85)
            end_x = start_x + drag

            # 按下 → 中段偏移 → 终点（各段带微抖动），模拟人类轨迹
            page.mouse.move(start_x, start_y, steps=max(1, opts.move_steps // 3))
            page.mouse.down()
            mid_x = start_x + (end_x - start_x) * 0.55 + random.uniform(-2, 2)
            mid_y = start_y + random.uniform(-3, 3)
            page.mouse.move(mid_x, mid_y, steps=max(1, opts.move_steps // 2))
            page.mouse.move(
                end_x + random.uniform(-1.5, 1.5),
                start_y + random.uniform(-2, 2),
                steps=max(1, opts.move_steps),
            )
            page.mouse.up()
            time.sleep(opts.slider_settle_ms / 1000.0)

            # 通过判据：滑块消失
            try:
                if slider.count() == 0 or not slider.is_visible():
                    return True
            except Exception:
                return True  # 元素 detach 同样视为滑块已消失
            if attempt < opts.slider_retry - 1:
                time.sleep(opts.slider_retry_wait_ms / 1000.0)
        except LoginFailureError:
            raise
        except Exception:
            if attempt < opts.slider_retry - 1:
                time.sleep(opts.slider_retry_wait_ms / 1000.0)
    return False


def _fill_form(page: Any, account: AccountCredential, opts: BrowserLoginOptions) -> None:
    """填手机号/密码并勾选用户协议（协议缺失不中断，由提交结果暴露问题）。"""
    phone = page.get_by_placeholder(PHONE_PLACEHOLDER)
    phone.wait_for(state="visible", timeout=opts.timeout_ms)
    phone.click()
    phone.fill(account.username)
    page.keyboard.press("Escape")  # 收起手机号联想层，避免遮挡密码框

    pwd = page.get_by_placeholder(PASSWORD_PLACEHOLDER)
    pwd.wait_for(state="visible", timeout=opts.timeout_ms)
    pwd.click()
    pwd.fill(account.password)

    try:
        row = page.locator(".n-checkbox").filter(has_text=_AGREEMENT_TEXT).first
        if row.count() > 0 and row.is_visible():
            if row.get_attribute("aria-checked") != "true":
                row.locator(".n-checkbox-box").first.click()
        else:
            box = page.get_by_role("checkbox", name=_AGREEMENT_TEXT)
            if box.is_visible(timeout=3_000) and not box.is_checked():
                box.click()
    except Exception:
        pass  # 协议区形态多变：勾选失败交给提交环节的真实成败兜底


def _visible_error_text(page: Any) -> Optional[str]:
    """聚合可见错误文案（toast/告警/表单红字）；空页或异常返回 None。"""
    try:
        chain = page.locator(FAILURE_FEEDBACK_SELECTOR)
        parts = []
        for i in range(min(chain.count(), 12)):  # 限遍历数防异常多匹配拖慢
            loc = chain.nth(i)
            if loc.is_visible():
                text = (loc.inner_text() or "").strip()
                if text:
                    parts.append(text)
        return " ".join(parts) if parts else None
    except Exception:
        return None


def _url_indicates_logged_in(url: str) -> bool:
    """URL 判定已登录：不在登录页特征内且非空白页（signals 负面信号驱动）。"""
    if not url or "about:blank" in url:
        return False
    return not any(pat in url for pat in get_login_signals().login_url_patterns)


def _wait_login_outcome(page: Any, opts: BrowserLoginOptions) -> Optional[str]:
    """提交后轮询成败：到达非登录页 URL 返回 None，出现错误文案返回该文案。"""
    deadline = time.monotonic() + opts.login_outcome_timeout_ms / 1000.0
    while time.monotonic() < deadline:
        if _url_indicates_logged_in(page.url):
            return None
        err = _visible_error_text(page)
        if err:
            return err
        page.wait_for_timeout(opts.outcome_poll_ms)
    return None  # 超时既没跳转也没报错：按未登录处理由上层再判


def _extract_token_fallback(page: Any) -> Optional[str]:
    """localStorage 兜底提取 token（响应拦截未命中时）：精确键 → core-access 模糊键。"""
    try:
        storage = page.evaluate(
            "() => { const r = {}; for (let i = 0; i < localStorage.length; i++)"
            " { const k = localStorage.key(i); r[k] = localStorage.getItem(k); } return r; }"
        )
    except Exception:
        return None
    # 真实形态：值可能是裸 token，也可能是 {"accessToken": ...} 包装 JSON
    import json as _json

    def _unwrap(value: str) -> Optional[str]:
        try:
            parsed = _json.loads(value)
            return parsed.get("accessToken") or parsed.get("access_token") or value
        except (ValueError, TypeError, AttributeError):
            return value

    direct = storage.get("Uniplore-Auth")
    if direct:
        return _unwrap(direct)
    for key, value in storage.items():
        if "core-access" in key and value:
            return _unwrap(value)
    return None


def _classify_failure(err: Optional[str]) -> LoginFailureError:
    """按页面错误文案分类异常：凭证错误与通用失败区分，便于上层给用户指引。"""
    text = err or "未知原因"
    if any(k in text for k in ("密码", "账号")) or "password" in text.lower():
        return LoginCredentialError(f"凭证错误：{text}")
    return LoginFailureError(f"登录失败：{text}。请检查网络/滑块/凭证")


def perform_login(page: Any, account: AccountCredential,
                  login_url: str, opts: BrowserLoginOptions = DEFAULT_OPTIONS,
                  storage_state_path: Optional[Path] = None,
                  token_sink: Optional[Dict[str, Optional[str]]] = None) -> Optional[str]:
    """在既有 Page 上执行完整登录流程（含刷新恢复重试），返回捕获的 token。

    UI fixture 场景（浏览器生命周期归调用方）与 browser_login()（自持浏览器）
    共用本函数——登录动作只此一份实现。

    Args:
        page: Playwright Page（需已 import playwright，由上层保证）。
        account: 账号凭证。
        login_url: 登录页完整 URL（如 https://host/#/login）。
        opts: 可调参数集。
        storage_state_path: 提供时登录成功后回写该路径（供缓存复用）。
        token_sink: 提供时把拦截到的 access/refresh 写入该字典（键名
            "access"/"refresh"）。返回值仍保持 access token 字符串，不改
            既有调用方形态；需要 refreshToken 的调用方走本参数。

    Returns:
        access_token 字符串；流程判成已登录但未捕获 token 时返回 None
        （此时 storage_state 已可复用，token 可后经 state_store 再取）。

    Raises:
        LoginTimeoutError: 登录页导航超时。
        LoginCredentialError / LoginFailureError: 页面明确报错。
        LoginSliderFailureError: 滑块恢复循环耗尽仍未就绪。
    """
    captured: Dict[str, Optional[str]] = {"access": None, "refresh": None}

    def _on_response(response: Any) -> None:
        # 拦截 oauth2/token 响应捕获 access_token——比 localStorage 兜底可靠
        if "oauth2/token" in response.url and response.status == 200:
            try:
                body = response.json()
                data = body.get("data") or {}
                captured["access"] = (
                    body.get("access_token") or data.get("accessToken")
                    or data.get("access_token") or captured["access"]
                )
                captured["refresh"] = (
                    body.get("refresh_token") or data.get("refreshToken")
                    or captured["refresh"]
                )
            except Exception:
                pass

    page.on("response", _on_response)
    last_err: Optional[str] = None

    for attempt in range(opts.max_attempts):
        try:
            page.goto(login_url, wait_until="domcontentloaded", timeout=opts.nav_timeout_ms)
        except Exception as exc:
            raise LoginTimeoutError(f"登录页导航超时：{login_url}（{exc}）")

        _fill_form(page, account, opts)

        # 权威实现的恢复策略：表单填完滑块文字未就绪 → 整页重导航重填再查
        if not _slider_text_visible(page, opts.slider_text_timeout_ms):
            if attempt < opts.max_attempts - 1:
                continue
            raise LoginSliderFailureError(
                f"滑块组件文字在 {opts.slider_text_timeout_ms}ms 内未就绪（重试 "
                f"{opts.max_attempts} 次），无法完成拖动验证"
            )

        slider_ok = _drag_slider(page, opts)
        page.wait_for_timeout(opts.post_slider_settle_ms)

        page.get_by_role("button", name=LOGIN_BUTTON_NAME).click()
        last_err = _wait_login_outcome(page, opts)

        if last_err:
            # "请先完成验证"=滑块竞态未过 → 值得整流程重试；其余错误直接定性抛出
            if "请先完成验证" in last_err and not slider_ok and attempt < opts.max_attempts - 1:
                continue
            raise _classify_failure(last_err)

        if _url_indicates_logged_in(page.url):
            if storage_state_path is not None:
                page.context.storage_state(path=str(storage_state_path))
            if token_sink is not None:
                # 拦截到的 access/refresh 就地交出：浏览器级登录是唯一能拿到
                # 新鲜 refreshToken 的场合，握在函数内部不外传等于掐断后续续期路
                token_sink["access"] = captured["access"]
                token_sink["refresh"] = captured["refresh"]
            return captured["access"] or _extract_token_fallback(page)

    raise _classify_failure(last_err)


def browser_login(account: AccountCredential, base_url: str,
                  options: BrowserLoginOptions = DEFAULT_OPTIONS,
                  use_cache: bool = True) -> Dict[str, str]:
    """自持浏览器完成滑块登录，返回 token 信息并回写登录态缓存。

    恒定 headful（headless 过不了滑块，不提供开关）——真实运行会弹浏览器。

    Args:
        account: 账号凭证（label 决定缓存文件名，账号间物理隔离）。
        base_url: API 形态地址（内部转前端登录页地址）。
        options: 可调参数集。
        use_cache: 成功后是否回写 storage_state 缓存（默认 True；label 参与
            缓存路径，主账号与对端账号互不覆盖）。

    Returns:
        {"access_token": str, "refresh_token": str, "source": "browser"}；
        refresh_token 为空串代表"拦截与缓存两处都找过、确实没有"（不是没取）。

    Raises:
        LoginFailureError 体系（含 playwright 未安装的指引性报错）。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise LoginFailureError(
            f"playwright 未安装，无法浏览器登录：pip install playwright "
            f"&& playwright install chromium（{exc}）"
        )

    login_url = f"{web_url_from_api(base_url)}/#/login"
    path = state_store.storage_path(account.label) if use_cache else None
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)

    viewport = options.viewport or {"width": 1920, "height": 1080}
    captured: Dict[str, Optional[str]] = {}
    with sync_playwright() as p:
        # slow_mo 注入微量节奏降低滑块反检测敏感度；headful 为硬约束
        browser = p.chromium.launch(headless=False, slow_mo=options.slow_mo_ms)
        try:
            context = browser.new_context(
                viewport=viewport, ignore_https_errors=True,
            )
            page = context.new_page()
            page.set_default_timeout(options.timeout_ms)
            token = perform_login(page, account, login_url, options, path,
                                  token_sink=captured)
        finally:
            browser.close()

    # 缓存刚被登录流程回写过，兼作 token/refresh 的二次取值来源
    state = state_store.read_state_file(path) if path else None
    if not token:
        # 登录已达成（缓存已回写）但没截到 token：从刚写的缓存再取一次
        token = state_store.extract_token(state or {}, base_url)
    if not token:
        raise LoginFailureError(
            "登录疑似成功但未能捕获 token：缓存已回写，请手动从浏览器"
            "开发者工具复制，或删除 artifacts/.auth/ 后重试"
        )
    refresh = captured.get("refresh") or state_store.extract_refresh_token(
        state or {}, base_url)
    return {"access_token": token, "refresh_token": refresh or "", "source": "browser"}
