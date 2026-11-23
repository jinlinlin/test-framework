"""
认证基类与异常体系模块 — 跨引擎登录能力的公共契约。

设计模式：策略模式（LoginProvider 抽象 + 项目实现注册）
职责：
    - 定义登录异常体系（框架层基类，各项目可继承扩展）
    - 定义 LoginProvider 抽象接口（perform_login / is_logged_in）
    - 不导入 playwright 具体类型，避免未装浏览器内核的环境 import 期即崩

依赖：
    - 仅标准库（abc / pathlib / typing）

说明：
    本模块从 e:\\uniresearch-test\\uniresearch-ui-automation 的
    framework/auth/base_login_provider.py 收口移植，是"登录态生命周期"
    体系（缓存复用 → API → 浏览器滑块）的框架侧契约面；UI 自动化栈经
    注册 Provider 复用同一套 fixture 机制，agent 行为测试栈经
    provider.login() 便捷入口取 token。两侧都不各自再造登录实现。

作者：framework-team
版本：1.0.0
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Optional

# Page 仅作类型占位（运行时传入 Playwright Page/Context 对象），
# 刻意不在模块级 import playwright：框架包必须在无浏览器内核的
# 收集/离线场景下也能安全 import（import 期依赖陷阱，见迁移教训）
PageType = Any


# ── 登录异常体系（框架层基类，各项目可继承扩展）──


class LoginFailureError(RuntimeError):
    """登录失败基异常。"""


class LoginSliderFailureError(LoginFailureError):
    """滑块验证失败（拖动重试耗尽或滑块组件始终未就绪）。"""


class LoginCredentialError(LoginFailureError):
    """凭证错误（账号/密码缺失或被页面明确判错），与网络/滑块类失败区分。"""


class LoginTimeoutError(LoginFailureError):
    """网络/页面加载超时。"""


class LoginProvider(ABC):
    """登录能力抽象接口（策略模式），各项目实现自己的登录逻辑并注册。

    接口刻意面向"已打开的 Playwright Page"设计而非自持浏览器：
    UI 自动化栈的 authenticated_page 系列 fixture 负责浏览器/Context
    生命周期，Provider 只负责"在这个页面上完成登录并回写登录态"，
    两层职责不混。
    """

    @abstractmethod
    def perform_login(self, page: PageType, storage_path: Path) -> bool:
        """在给定页面上执行登录流程，成功后将 storage_state 写入 storage_path。

        Args:
            page: Playwright Page 对象（已导航或未导航均可，实现自行处理）。
            storage_path: storage_state JSON 缓存落盘路径，登录成功后回写，
                供后续运行零浏览器复用。

        Returns:
            True=登录成功。失败一律以 LoginFailureError 体系抛出，
            不返回 False（防止调用方静默忽略失败分支）。

        Raises:
            LoginFailureError: 登录失败的通用情形。
            LoginCredentialError: 明确判定为账号/密码错误。
            LoginSliderFailureError: 滑块验证无法通过。
        """
        ...

    @abstractmethod
    def is_logged_in(self, page: PageType, *, target_url: Optional[str] = None) -> bool:
        """判断当前页面是否处于已登录状态。

        Args:
            page: Playwright Page 对象。
            target_url: 可选目标 URL；提供时直接导航到目标页验证登录态，
                避免"先到首页再跳转"的额外开销。

        Returns:
            True=已登录，False=未登录/无法确认。
        """
        ...

    def get_storage_state_filename(self) -> str:
        """storage_state 文件名（不含路径），实现可按账号标签覆盖。"""
        return "login_master.json"
