"""
core.auth — 跨引擎通用认证层（登录态生命周期单一事实源）。

能力面（对外只暴露这些，内部模块 browser/api/state 可独立演进）：
    - login()：解析链取 token（缓存 → 静默续期 → API 密码 → 浏览器滑块）
    - AccountCredential / TokenBundle：账号与结果值对象
    - LoginProvider 契约 + UniresearchLoginProvider 默认实现 + 注册表：
      UI 自动化栈在自持浏览器的 fixture 内复用同一份登录实现
    - 异常体系：LoginFailureError 及凭证/滑块/超时子类
    - state_store：登录态缓存读写与新鲜度判定（高级定制场景直接使用）

典型用法（API 侧，agent 用例栈 conftest）::

    from test_framework.core.auth import AccountCredential, login
    bundle = login(AccountCredential.from_env("B"), base_url=config.base_url)
    token = bundle.access_token          # bundle.source 标记命中层级

典型用法（UI 侧，将来 test-cases/ui_automation）::

    provider = UniresearchLoginProvider(base_url)
    context = browser.new_context(storage_state=str(state_store.storage_path()))
    # 缓存失效时：provider.perform_login(page, state_store.storage_path())
"""
from .account import AccountCredential
from .api_login import password_login, refresh_login
from .base import (
    LoginCredentialError,
    LoginFailureError,
    LoginProvider,
    LoginSliderFailureError,
    LoginTimeoutError,
)
# 注意：不包级再导出 browser_login 同名函数——from .browser_login import
# browser_login 会在包初始化后把同名子模块属性遮蔽成函数，使 provider 等
# 模块内 `from . import browser_login` 拿到函数而非模块（import 期
# AttributeError 实测）；浏览器级能力经 login() 解析链与模块属性暴露
from .browser_login import BrowserLoginOptions, perform_login
from .provider import (
    TokenBundle,
    UniresearchLoginProvider,
    get_login_provider,
    login,
    set_login_provider,
)
from .signals import LoginSignalConfig, get_login_signals, set_login_signals
from . import api_login, browser_login, state_store

__all__ = [
    "AccountCredential",
    "BrowserLoginOptions",
    "LoginCredentialError",
    "LoginFailureError",
    "LoginProvider",
    "LoginSignalConfig",
    "LoginSliderFailureError",
    "LoginTimeoutError",
    "TokenBundle",
    "UniresearchLoginProvider",
    "api_login",
    "browser_login",
    "get_login_provider",
    "get_login_signals",
    "login",
    "password_login",
    "perform_login",
    "refresh_login",
    "set_login_provider",
    "set_login_signals",
    "state_store",
]
