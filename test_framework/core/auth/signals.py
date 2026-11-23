"""
登录判定信号配置模块 — 将"已登录"的 UI 语义信号与框架轮询逻辑解耦。

设计模式：注册表单例（模块级全局，set/get 平行于 LoginProvider 注册表）
职责：
    - 以数据类承载登录状态判定的正/负面信号（URL 特征、role/text 元素）
    - 框架层（browser_login / provider）只依赖本接口轮询，不硬编码业务元素
    - 项目侧经 set_login_signals() 注册自己的信号，未注册时回退保守默认

依赖：
    - 仅标准库（dataclasses / typing）

说明：
    从 e:\\uniresearch-test\\uniresearch-ui-automation 的
    framework/auth/login_signals.py 收口移植，语义零改动；
    uniresearch 产品的默认信号见 provider.UNIRESEARCH_SIGNALS。

作者：framework-team
版本：1.0.0
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple


@dataclass(frozen=True)
class LoginSignalConfig:
    """登录判定信号集合（不可变值对象）。

    Attributes:
        login_url_patterns: URL 中包含任一子串即视为"在登录页"（负面信号）。
        positive_role_signals: ``(role, name)`` 元组列表——任一
            ``page.get_by_role(role, name=name)`` 可见即视为已登录（正面信号）。
        positive_text_signals: 文本列表——任一 ``page.get_by_text(text)``
            可见即视为已登录（正面信号）。
        login_page_placeholder: 登录页输入框 placeholder 文本（负面信号辅助
            判定）；为空则跳过该项检测。
    """

    login_url_patterns: List[str] = field(default_factory=lambda: ["#/login"])
    positive_role_signals: List[Tuple[str, str]] = field(default_factory=list)
    positive_text_signals: List[str] = field(default_factory=list)
    login_page_placeholder: str = ""


# ── 全局注册表（与 LoginProvider 注册表平行）──

_registered_signals: Optional[LoginSignalConfig] = None


def get_login_signals() -> LoginSignalConfig:
    """获取已注册的登录信号配置；未注册时返回保守默认值（仅靠 URL 判断）。"""
    if _registered_signals is None:
        return LoginSignalConfig()
    return _registered_signals


def set_login_signals(signals: LoginSignalConfig) -> None:
    """注册项目专属的登录判定信号（通常在用例栈 conftest 或 Provider 构造时调用）。"""
    global _registered_signals
    _registered_signals = signals
