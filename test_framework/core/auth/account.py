"""
登录账号凭证模块 — 多账号（主账号/对端账号）的统一表达。

设计模式：值对象 + 环境变量约定解析
职责：
    - 以 AccountCredential 承载一组手机号/密码与账号标签
    - 环境变量按标签约定解析：label="" → LOGIN_USERNAME/LOGIN_PASSWORD，
      label="B" → LOGIN_USERNAME_B/LOGIN_PASSWORD_B（与既有用例栈键位兼容）
    - 缺失时抛出中文 LoginCredentialError 并给出修复指引

依赖：
    - core.auth.base.LoginCredentialError

说明：
    登录态缓存文件名按 label 区分（见 state_store），保证跨账号越权用例
    中 B 的缓存绝不与主账号混用——这是"两个独立登录态"的机制性保障。

作者：framework-team
版本：1.0.0
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from .base import LoginCredentialError

# 环境变量键位约定：裸键为主账号，带 _{LABEL} 后缀为其他标签账号
ENV_USERNAME_KEY = "LOGIN_USERNAME"
ENV_PASSWORD_KEY = "LOGIN_PASSWORD"


@dataclass(frozen=True)
class AccountCredential:
    """一组登录账号（不可变值对象）。

    Attributes:
        username: 手机号/用户名。
        password: 明文密码（API 登录路径内部做 MD5，不落日志）。
        label: 账号标签，"" 为主账号，"B" 为对端账号；决定缓存文件名与
            环境变量后缀。日志与异常信息只输出 label，不输出密码。
    """

    username: str
    password: str
    label: str = ""

    @classmethod
    def from_env(
        cls,
        label: str = "",
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> "AccountCredential":
        """按标签约定从环境变量解析账号；显式传参优先于环境变量。

        Args:
            label: 账号标签（"" 主账号 / "B" 对端账号……）。
            username: 显式指定的用户名，提供时不再读环境变量。
            password: 显式指定的密码，提供时不再读环境变量。

        Returns:
            解析出的 AccountCredential。

        Raises:
            LoginCredentialError: 环境变量与显式参数均未能凑齐账号时抛出，
                错误信息含应填写的具体键名。
        """
        suffix = f"_{label}" if label else ""
        user = username or os.getenv(f"{ENV_USERNAME_KEY}{suffix}", "").strip()
        pwd = password or os.getenv(f"{ENV_PASSWORD_KEY}{suffix}", "").strip()
        if not user or not pwd:
            raise LoginCredentialError(
                f"未配置账号 {label or '主账号'} 的登录信息：请设置环境变量 "
                f"{ENV_USERNAME_KEY}{suffix} / {ENV_PASSWORD_KEY}{suffix}"
                f"（用例栈请写入 config/.env）"
            )
        return cls(username=user, password=pwd, label=label)
