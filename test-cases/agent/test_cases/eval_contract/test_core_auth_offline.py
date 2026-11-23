"""框架通用认证层（test_framework.core.auth）离线契约用例。

动机：该包是跨账号越权用例与后续 UI 自动化栈的共同登录底座，四级解析链
（storage_state 缓存 → refresh_token 静默续期 → API 密码 → 浏览器滑块）
一旦语义漂移，表现为"该弹浏览器的没弹 / 该复用缓存的没复用 / 该续期的
直接拿旧 token 去撞 401"，且只能在真实运行期暴露。本文件把各级契约钉死
在**真实形态快照**上（localStorage 键名/JWT/响应体均取自源仓真实缓存与
网关实测结构），防"离线全绿真实半截失效"复发。

真实形态优先：假 JWT 一律采用本产品展示给客户端的载荷形状——
{"expiresIn":"3600000","exp":<2033 年>}。旧用例用过 exp=now+3600 的"干净"
JWT，形态不真导致隔天 401 那个真缺陷离线全部绿灯放行。

覆盖：
    1. AccountCredential：label 后缀键位解析、显式参数优先、缺失中文报错
    2. state_store：真实快照的 access/refresh 双提取、origin 归一化、
       写入时间+expiresIn 新鲜度（含隔天回归钉）、label 文件隔离、
       xdist worker 播种、强制刷新开关
    3. api_login：MD5 透传规则、两种真实响应形态、业务码拒绝（HTTP 200 陷阱）、
       refresh_token 续期请求形态
    4. provider.login：四级短路序/降级序/force 清缓存/全败聚合错误
    5. 分层守护：框架包不得反向 import 用例栈；playwright 仅延迟 import

运行：
    python -m pytest test_cases/eval_contract/test_core_auth_offline.py -q
"""
import base64
import json
import os
import time
from pathlib import Path

import httpx
import pytest

from test_framework.core.auth import account as account_mod
from test_framework.core.auth import api_login, browser_login, provider, state_store
from test_framework.core.auth.account import AccountCredential
from test_framework.core.auth.base import LoginCredentialError, LoginFailureError
from test_framework.core.auth.provider import login as chain_login

pytestmark = pytest.mark.offline

# 被测地址对：API 形态（带 /restapi）与前端 origin 形态——origin 归一化契约的锚点
# 两者同 host 的结构由 2026-11-23 prod 实测确定（app.uniresearch.cn 既是 SPA 入口
# 也在其 /restapi 下提供网关路由）；离线用例只取这一“形态”，不依赖域名可达
API_BASE = "https://app.uniresearch.cn/restapi"
WEB_ORIGIN = "https://app.uniresearch.cn"

# JWT 三段形态的假 token：payload 可带自定义 exp（秒级），签名段为占位。
# 不用真密钥——本文件只验证框架对 JWT *结构* 的解析，不验证签名
FAKE_HEADER = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode()
FAKE_SIG = "fake-signature-segment"


# 真实网关 token 的 exp 量级：指向 2033 年，等于永不失效（本次隔天 401 的根因）
FAKE_FAR_EXP = 2_010_391_462


def _build_jwt(payload: dict) -> str:
    """拼三段式假 JWT（签名段占位）：只验框架对 JWT *结构* 的解析，不验签名。"""
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{FAKE_HEADER}.{body}.{FAKE_SIG}"


def make_jwt(expires_in_ms: int = 3_600_000, exp: int = FAKE_FAR_EXP) -> str:
    """真实形态假 JWT：寿命由 expiresIn（毫秒）决定，exp 指向 2033 年。

    默认参即生产实测载荷：{"sub":..,"expiresIn":"3600000","exp":2010391462}。
    expiresIn 传 0 可造出"无可解析寿命"的形态。
    """
    payload = {"sub": "contract-test", "exp": exp}
    if expires_in_ms:
        payload["expiresIn"] = str(expires_in_ms)
    return _build_jwt(payload)


def make_legacy_jwt(exp_offset_s: float) -> str:
    """只有绝对 exp、无 expiresIn 的通用 JWT（新鲜度回退判据与旧产品形态用）。"""
    return _build_jwt({"sub": "contract-test", "exp": int(time.time() + exp_offset_s)})


def make_state_json(token: str, origin: str = WEB_ORIGIN,
                    storage_key: str = "uniresearch-5.1.0-prod-core-access") -> dict:
    """真实 storage_state 快照形态（脱敏自源仓 reports/.playwright_auth/）：
    localStorage 键带产品版本前缀，值为含 accessToken 的 JSON 字符串。"""
    return {
        "cookies": [{"name": "SESSION", "value": "redacted", "domain": "uniplore.com",
                     "path": "/", "expires": -1, "httpOnly": True, "secure": False,
                     "sameSite": "Lax"}],
        "origins": [{
            "origin": origin,
            "localStorage": [{
                "name": storage_key,
                "value": json.dumps({
                    "accessToken": token,
                    "refreshToken": "fake-refresh-token",
                    "accessCodes": ["R_ADMIN"],
                }),
            }],
        }],
    }


# ── 1. AccountCredential ──────────────────────────────────────────────


class TestAccountCredential:
    """账号解析：label 后缀键位与用例栈 LOGIN_*_B 约定逐字一致。"""

    def test_main_account_keys(self, monkeypatch):
        monkeypatch.delenv("LOGIN_USERNAME", raising=False)
        monkeypatch.delenv("LOGIN_PASSWORD", raising=False)
        monkeypatch.setenv("LOGIN_USERNAME", "17500000000")
        monkeypatch.setenv("LOGIN_PASSWORD", "p-main")
        cred = AccountCredential.from_env("")
        assert (cred.username, cred.password, cred.label) == ("17500000000", "p-main", "")

    def test_label_b_suffix_keys(self, monkeypatch):
        # 主账号与 B 账号键位共存时，label="B" 必须取 _B 后缀那组（跨账号隔离源头）
        monkeypatch.setenv("LOGIN_USERNAME", "17500000000")
        monkeypatch.setenv("LOGIN_PASSWORD", "p-main")
        monkeypatch.setenv("LOGIN_USERNAME_B", "17500000001")
        monkeypatch.setenv("LOGIN_PASSWORD_B", "p-peer")
        cred = AccountCredential.from_env("B")
        assert (cred.username, cred.password, cred.label) == ("17500000001", "p-peer", "B")

    def test_explicit_args_win_over_env(self, monkeypatch):
        monkeypatch.setenv("LOGIN_USERNAME", "env-user")
        cred = AccountCredential.from_env("", username="arg-user", password="arg-pass")
        assert cred.username == "arg-user"

    def test_missing_credential_error_names_keys(self, monkeypatch):
        monkeypatch.delenv("LOGIN_USERNAME_B", raising=False)
        monkeypatch.delenv("LOGIN_PASSWORD_B", raising=False)
        with pytest.raises(LoginCredentialError) as exc:
            AccountCredential.from_env("B")
        # 错误信息必须给出具体键名（新人可照键名直接补 config/.env）
        assert "LOGIN_USERNAME_B" in str(exc.value)
        assert "LOGIN_PASSWORD_B" in str(exc.value)

    def test_frozen_value_object(self):
        cred = AccountCredential("u", "p")
        with pytest.raises(Exception):
            cred.username = "mutated"  # type: ignore[misc]


# ── 2. state_store ────────────────────────────────────────────────────


class TestStateStoreRealShape:
    """缓存生命周期：全部基于真实快照形态，键名/结构漂移会在此暴露。"""

    @staticmethod
    def _age(path: Path, seconds: float) -> None:
        """把缓存文件写入时间往前推（模拟"隔天再来"，不靠 sleep）。"""
        stamp = time.time() - seconds
        os.utime(path, (stamp, stamp))

    def test_extract_token_real_snapshot(self):
        token = make_jwt()
        state = make_state_json(token)
        assert state_store.extract_token(state, API_BASE) == token

    def test_extract_refresh_token_real_snapshot(self):
        # 隔天 401 的直接成因之一：快照里明明有 refreshToken 却没被取出使用
        state = make_state_json(make_jwt())
        assert state_store.extract_refresh_token(state, API_BASE) == "fake-refresh-token"

    def test_extract_refresh_token_absent_returns_none(self):
        # 没拿到必须返 None而不是空串——调用方要能区分"确实没有"与"没去取"
        state = make_state_json(make_jwt())
        state["origins"][0]["localStorage"][0]["value"] = json.dumps(
            {"accessToken": make_jwt()})
        assert state_store.extract_refresh_token(state, API_BASE) is None

    def test_origin_normalized_strips_restapi(self):
        # 快照里存的是前端 origin，配置是 /restapi 形态——不归一化缓存永不命中
        state = make_state_json(make_jwt())
        assert state_store.extract_token(state, API_BASE) is not None
        # origin 不匹配（换环境/换域名）必须拒提，防跨环境串用登录态
        assert state_store.extract_token(state, "https://other.host/restapi") is None

    def test_fuzzy_core_access_key_match(self):
        # 版本前缀随产品迭代变化，"包含 core-access" 匹配使升级不失效
        for key in ("uniresearch-5.1.0-prod-core-access", "core-access",
                    "uniresearch-9.9.9-test-core-access"):
            state = make_state_json(make_jwt(), storage_key=key)
            assert state_store.extract_token(state, API_BASE) is not None, key

    def test_bare_string_value_fallback(self):
        # 少数构建把 token 存为裸字符串（非 JSON）——回退路径须仍取到值
        state = {"cookies": [], "origins": [{
            "origin": WEB_ORIGIN,
            "localStorage": [{"name": "x-core-access", "value": make_jwt()}],
        }]}
        assert state_store.extract_token(state, API_BASE) is not None

    def test_lifetime_prefers_expires_in_milliseconds(self):
        # 真实口径：expiresIn 是毫秒字符串，1 小时 = "3600000"
        assert state_store.token_lifetime_s(make_jwt(3_600_000)) == 3600.0
        # 小于一天量级的值按秒理解（不会把 3600 秒当成 3.6 天）
        assert state_store.token_lifetime_s(make_jwt(3_600)) == 3600.0

    def test_expires_in_at_day_threshold_reads_as_milliseconds(self):
        """已知取舍：86400 落在判据的毫秒侧，会被读成 86.4 秒寿命。

        钉住这个行为而非修正它：误读方向是“提前判过期”（宁可多续一次）。
        若日后有人调阈值，这条用例会提醒取舍方向不能反转。
        """
        token = make_jwt(86_400)
        assert state_store.token_lifetime_s(token) == pytest.approx(86.4)
        assert state_store.is_token_fresh(token, time.time() - 600) is False

    def test_real_shape_stale_beyond_lifetime_despite_far_future_exp(self):
        """隔天 401 的回归钉：exp 指 2033 年但 expiresIn 只给 1 小时——

        写入 15 小时后必须判不新鲜。旧实现单信 exp，此处会错判为新鲜，
        并把死 token 交给用例，表现为建会话即 401「登录已过期」。
        """
        token = make_jwt()  # exp=2033、expiresIn=1h（生产实测形态）
        assert state_store.token_expires_at(token) > time.time() + 86400 * 365
        assert state_store.is_token_fresh(token, time.time() - 15 * 3600) is False

    def test_real_shape_fresh_within_lifetime(self):
        token = make_jwt()
        assert state_store.is_token_fresh(token, time.time() - 60) is True

    def test_expiry_skew_margin(self):
        # 寿命内但已进入 60s 安全余量→ 判不新鲜（防请求半路失效）
        token = make_jwt(3_600_000)
        assert state_store.is_token_fresh(token, time.time() - (3600 - 30)) is False
        assert state_store.is_token_fresh(token, time.time() - (3600 - 120)) is True

    def test_legacy_exp_only_fallback(self):
        # 无 expiresIn 时退回绝对 exp 判定（其它产品/旧形态）
        assert state_store.is_token_fresh(make_legacy_jwt(3600), time.time()) is True
        assert state_store.is_token_fresh(make_legacy_jwt(-10), time.time()) is False

    def test_opaque_token_bounded_by_unknown_lifetime(self):
        # 没有任何到期信息：不再"恒判可用"，而是给保守年龄上限
        opaque = "not-a-jwt-opaque-token"
        assert state_store.is_token_fresh(opaque, time.time() - 60) is True
        assert state_store.is_token_fresh(opaque, time.time() - 7200) is False

    def test_label_files_physically_isolated(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        main_p = state_store.storage_path("", tmp_path)
        peer_p = state_store.storage_path("B", tmp_path)
        assert main_p.name == "login_master.json"
        assert peer_p.name == "login_B.json"
        assert main_p != peer_p

    def test_load_cached_token_end_to_end(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        state_store.write_state_file(state_store.storage_path("B", tmp_path),
                                     make_state_json(make_jwt()))
        token = state_store.load_cached_token("B", API_BASE, cache_dir=tmp_path)
        assert token is not None

    def test_load_cached_state_carries_refresh_token(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        state_store.write_state_file(state_store.storage_path("B", tmp_path),
                                     make_state_json(make_jwt()))
        cached = state_store.load_cached_state("B", API_BASE, cache_dir=tmp_path)
        assert cached is not None and cached.fresh
        # 缓存级必须把 refreshToken 一并交出，否则第 2 级续期无从谈起
        assert cached.refresh_token == "fake-refresh-token"

    def test_load_cached_state_expired_keeps_refresh_token(self, tmp_path, monkeypatch):
        # 过期缓存不能当 fresh 返回，但续期令牌仍要交给上一级去救（隔天 401 的正解）
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        path = state_store.storage_path("", tmp_path)
        state_store.write_state_file(path, make_state_json(make_jwt()))
        self._age(path, 15 * 3600)
        cached = state_store.load_cached_token("", API_BASE, cache_dir=tmp_path)
        assert cached is None  # 旧入口：过期即不交货
        state = state_store.load_cached_state("", API_BASE, cache_dir=tmp_path)
        assert state is not None and state.fresh is False
        assert state.refresh_token == "fake-refresh-token"

    def test_load_cached_token_missing_file_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        assert state_store.load_cached_token("", API_BASE, cache_dir=tmp_path) is None

    def test_corrupt_file_treated_as_no_cache(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        state_store.storage_path("", tmp_path).write_text("{broken", encoding="utf-8")
        assert state_store.load_cached_token("", API_BASE, cache_dir=tmp_path) is None

    def test_xdist_worker_seeds_from_master(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
        state_store.write_state_file(tmp_path / "login_B.json", make_state_json(make_jwt()))
        token = state_store.load_cached_token("B", API_BASE, cache_dir=tmp_path)
        assert token is not None  # worker 文件缺失时从 master 播种后命中
        assert (tmp_path / "login_B_gw0.json").is_file()

    def test_refresh_switch_values(self, monkeypatch):
        for raw, expected in (("1", True), ("true", True), ("YES", True),
                              ("", False), ("0", False), ("false", False)):
            monkeypatch.setenv("AUTH_STORAGE_REFRESH", raw)
            assert state_store.refresh_requested() is expected, raw

    def test_default_cache_dir_under_artifacts(self, monkeypatch):
        # 默认落点必须在仓库根 artifacts/ 下（.gitignore artifacts/* 天然排除，含 token 不入库）
        monkeypatch.delenv("AUTH_CACHE_DIR", raising=False)
        resolved = state_store.default_cache_dir().resolve()
        repo_root = Path(api_login.__file__).resolve().parents[3]
        assert resolved == (repo_root / "artifacts" / ".auth").resolve()

    def test_auth_cache_dir_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AUTH_CACHE_DIR", str(tmp_path))
        assert state_store.default_cache_dir() == tmp_path


# ── 3. api_login ──────────────────────────────────────────────────────


class TestApiLoginRealResponseShapes:
    """API 级契约：httpx.MockTransport 打桩，响应体为网关实测形态。"""

    CRED = AccountCredential("17500000000", "pass-plain")

    @staticmethod
    def _mock_transport(payload: dict, status: int = 200,
                        sink: list = None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if sink is not None:
                sink.append(request)
            return httpx.Response(status, json=payload)
        return httpx.MockTransport(handler)

    def test_plain_password_md5ed_in_body(self):
        sink: list = []
        transport = self._mock_transport({"access_token": "t", "refresh_token": "r"}, sink=sink)
        api_login.password_login(self.CRED, API_BASE, transport=transport)
        body = json.loads(sink[0].content)
        assert body["grant_type"] == "password"
        assert body["password"] == api_login.md5_password("pass-plain")
        assert body["password"] != "pass-plain"  # 明文永不直发

    def test_pre_hashed_password_passthrough(self):
        hashed = "0" * 32  # 32 位十六进制视为已哈希，直接透传（.env 可能存哈希）
        assert api_login.md5_password(hashed) == hashed
        assert api_login.md5_password("pass-plain") != "pass-plain"

    def test_top_level_token_shape(self):
        transport = self._mock_transport({"access_token": "at-1", "refresh_token": "rt-1"})
        result = api_login.password_login(self.CRED, API_BASE, transport=transport)
        assert result["access_token"] == "at-1"
        assert result["refresh_token"] == "rt-1"

    def test_wrapped_data_token_shape(self):
        # 网关另一实测形态：HTTP 200 + code=200 + data.accessToken（camelCase）
        transport = self._mock_transport(
            {"code": 200, "msg": "success",
             "data": {"accessToken": "at-2", "refreshToken": "rt-2"}})
        result = api_login.password_login(self.CRED, API_BASE, transport=transport)
        assert result["access_token"] == "at-2"
        assert result["refresh_token"] == "rt-2"

    def test_business_code_rejected_despite_http_200(self):
        # HTTP 200 陷阱（本项目网关统一 200+业务码）：业务码拒绝必须判失败
        transport = self._mock_transport(
            {"code": 4001, "msg": "验证码校验失败", "data": None})
        with pytest.raises(LoginFailureError, match="验证码"):
            api_login.password_login(self.CRED, API_BASE, transport=transport)

    def test_no_token_in_response_rejected(self):
        transport = self._mock_transport({"code": 200, "data": {}})
        with pytest.raises(LoginFailureError, match="access_token"):
            api_login.password_login(self.CRED, API_BASE, transport=transport)

    def test_http_error_rejected(self):
        transport = self._mock_transport({"msg": "boom"}, status=502)
        with pytest.raises(LoginFailureError, match="502"):
            api_login.password_login(self.CRED, API_BASE, transport=transport)

    def test_http_404_blames_routing_not_credentials(self):
        """404 必须报成“端点不可达”：排查方向是网关路径，不是账号。

        预发环境改版后 /restapi/** 整体 404，旧写法会把 HTML 错误页
        当成普通登录失败往上抛，看起来像“登录不上”，白查一轮凭证。
        """
        sink: list = []
        transport = self._mock_transport(
            {"message": "Cannot POST /restapi/uniplore-server-auth/oauth2/token"},
            status=404, sink=sink)
        with pytest.raises(LoginFailureError) as exc:
            api_login.refresh_login("rt", API_BASE, transport=transport)
        msg = str(exc.value)
        assert "404" in msg and "凭证" in msg
        assert API_BASE in str(sink[0].url)  # 端点确实拼在 base_url 下

    def test_empty_credential_fails_before_network(self):
        # 空凭据必须在发请求前被拒（不产生任何网络/transport 调用）
        sink: list = []
        transport = self._mock_transport({"access_token": "t"}, sink=sink)
        with pytest.raises(LoginCredentialError):
            api_login.password_login(AccountCredential("", ""), API_BASE, transport=transport)
        assert sink == []

    # ── refresh_token 静默续期（解析链第 2 级） ──

    def test_refresh_body_uses_refresh_grant(self):
        sink: list = []
        transport = self._mock_transport(
            {"access_token": "at", "refresh_token": "rt"}, sink=sink)
        api_login.refresh_login("old-rt", API_BASE, transport=transport)
        body = json.loads(sink[0].content)
        assert body["grant_type"] == "refresh_token"
        assert body["refresh_token"] == "old-rt"
        # 续期不带凭证也不带验证码参数——这正是它能绕过滑块的原因
        assert "username" not in body and "password" not in body

    def test_refresh_wrapped_shape_keeps_existing_token_when_not_rotated(self):
        # 后端不下发新 refreshToken 时原样回传手里那个（令牌滚动可选）
        transport = self._mock_transport({"code": "200", "data": {"accessToken": "at-3"}})
        result = api_login.refresh_login("keep-me", API_BASE, transport=transport)
        assert result["access_token"] == "at-3"
        assert result["refresh_token"] == "keep-me"

    def test_business_code_string_200_accepted(self):
        # 网关部分版本把 code 序列化成字符串："200" 不得被误判为登录被拒
        transport = self._mock_transport(
            {"code": "200", "data": {"accessToken": "at", "refreshToken": "rt"}})
        result = api_login.password_login(self.CRED, API_BASE, transport=transport)
        assert result["access_token"] == "at"

    def test_empty_refresh_token_fails_before_network(self):
        sink: list = []
        transport = self._mock_transport({"access_token": "t"}, sink=sink)
        with pytest.raises(LoginCredentialError):
            api_login.refresh_login("", API_BASE, transport=transport)
        assert sink == []


# ── 4. provider.login 四级解析链 ──────────────────────────────────────


class TestLoginResolutionChain:
    """责任链语义：命中层级、短路序、降级序、force、全败聚合。

    续期/API/浏览器三级以 monkeypatch 装计数器桩——真实网络与浏览器行为不属
    离线范围
    （由跨账号用例真实复验覆盖：首跑弹浏览器、二跑零弹窗）。
    """

    CRED = AccountCredential("17500000000", "p", label="B")
    PEER_API = "https://app.uniresearch.cn/restapi"

    @pytest.fixture(autouse=True)
    def _isolate_cache_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTH_CACHE_DIR", str(tmp_path))
        monkeypatch.delenv("AUTH_STORAGE_REFRESH", raising=False)
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        self.cache_dir = tmp_path
        self.used_refresh_token = None

    def _stub_levels(self, monkeypatch, refresh_result=None, api_result=None,
                     browser_result=None):
        """给后三级装计数器桩：调用次数即"哪级在起作用"的证据。

        桩的返回形态必须对齐被测函数的最终形态——历史上桩缺字段曾让真缺陷
        离线全绿。
        """
        calls = {"refresh": 0, "api": 0, "browser": 0}

        def fake_refresh(refresh_token, base_url, transport=None):
            calls["refresh"] += 1
            self.used_refresh_token = refresh_token
            if isinstance(refresh_result, Exception):
                raise refresh_result
            return refresh_result or {
                "access_token": "refreshed-token", "refresh_token": "refreshed-refresh"}

        def fake_api(account, base_url, captcha="", transport=None):
            calls["api"] += 1
            if isinstance(api_result, Exception):
                raise api_result
            return api_result or {"access_token": "api-token", "refresh_token": "api-refresh"}

        def fake_browser(account, base_url, options=None, use_cache=True):
            calls["browser"] += 1
            if isinstance(browser_result, Exception):
                raise browser_result
            return browser_result or {"access_token": "browser-token"}

        monkeypatch.setattr(provider.api_login, "refresh_login", fake_refresh)
        monkeypatch.setattr(provider.api_login, "password_login", fake_api)
        monkeypatch.setattr(provider.browser_login, "browser_login", fake_browser)
        return calls

    def _prime_cache(self, token: str, age_s: float = 0.0):
        """预置登录态快照；age_s 把写入时间往前推（模拟隔天，不靠 sleep）。"""
        path = state_store.storage_path(self.CRED.label, self.cache_dir)
        state_store.write_state_file(path, make_state_json(token))
        if age_s:
            stamp = time.time() - age_s
            os.utime(path, (stamp, stamp))

    def test_level1_cache_hit_zero_cost(self, monkeypatch):
        fresh = make_jwt()
        self._prime_cache(fresh)
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API)
        assert bundle.source == "cache"
        assert bundle.access_token == fresh
        # 缓存级必须把 refreshToken 一并交出，否则过期时无从静默续期
        assert bundle.refresh_token == "fake-refresh-token"
        # 短路契约：缓存新鲜时后三级一次都不许被调（零弹窗的机制保证）
        assert calls == {"refresh": 0, "api": 0, "browser": 0}

    def test_level2_refresh_rescues_aged_cache(self, monkeypatch):
        """隔天 401 的正解：缓存过期 → 用快照里的 refreshToken 换新，不弹浏览器。"""
        self._prime_cache(make_jwt(), age_s=15 * 3600)
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API)
        assert bundle.source == "refresh"
        assert bundle.access_token == "refreshed-token"
        assert self.used_refresh_token == "fake-refresh-token"
        # 续期能解决的事不许惊动 API/浏览器级（后者弹窗口要 15~30s）
        assert calls == {"refresh": 1, "api": 0, "browser": 0}

    def test_stale_cache_token_never_handed_back(self, monkeypatch):
        # 过期缓存续期又失败 → 继续降级，绝不能把旧 token 当结果返回（即 401 现场）
        stale = make_jwt()
        self._prime_cache(stale, age_s=15 * 3600)
        calls = self._stub_levels(
            monkeypatch, refresh_result=LoginFailureError("refresh_token 已失效"))
        bundle = chain_login(self.CRED, self.PEER_API)
        assert bundle.source == "api"
        assert bundle.access_token != stale
        assert calls == {"refresh": 1, "api": 1, "browser": 0}

    def test_explicit_refresh_token_used_when_no_cache(self, monkeypatch):
        # 用例栈把 REFRESH_TOKEN 存在 .env（不在快照里）：显式传入照样能续期
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API, refresh_token="env-refresh")
        assert bundle.source == "refresh"
        assert self.used_refresh_token == "env-refresh"
        assert calls["api"] == 0

    def test_refresh_not_attempted_without_any_token(self, monkeypatch):
        # 无缓存又未传入：不得拿空串去调续期端点（白挨一次报错）
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API)
        assert bundle.source == "api"
        assert calls == {"refresh": 0, "api": 1, "browser": 0}

    def test_level3_api_after_cache_miss(self, monkeypatch):
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API)
        assert bundle.source == "api"
        assert bundle.refresh_token == "api-refresh"
        assert calls == {"refresh": 0, "api": 1, "browser": 0}

    def test_level4_browser_after_api_refused(self, monkeypatch):
        # 验证码环境的产品事实：API 级必被业务码拒绝 → 静默降级到浏览器级
        calls = self._stub_levels(
            monkeypatch,
            api_result=LoginFailureError("登录被业务码拒绝：验证码校验失败 (code=4001)"))
        bundle = chain_login(self.CRED, self.PEER_API)
        assert bundle.source == "browser"
        assert calls == {"refresh": 0, "api": 1, "browser": 1}

    def test_browser_level_carries_refresh_token(self, monkeypatch):
        # 滑块登录拦到的 refreshToken 必须外传（.env 续期与第 2 级都靠它）
        self._stub_levels(
            monkeypatch,
            api_result=LoginFailureError("验证码校验失败"),
            browser_result={"access_token": "browser-token",
                            "refresh_token": "browser-refresh"})
        bundle = chain_login(self.CRED, self.PEER_API)
        assert bundle.refresh_token == "browser-refresh"

    def test_force_skips_cache(self, monkeypatch):
        self._prime_cache(make_jwt())
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API, force=True)
        assert bundle.source == "api"
        # force 必须物理删除缓存文件（残留会让本轮之后仍误命中），
        # 且连缓存里的 refreshToken 也不再使用（强制重登的语义）
        assert not state_store.storage_path(self.CRED.label, self.cache_dir).exists()
        assert calls == {"refresh": 0, "api": 1, "browser": 0}

    def test_force_also_bypasses_silent_refresh(self, monkeypatch):
        # "强制重登"＝不信任任何己有登录态：显式传入的 refresh_token 也不许用
        self._prime_cache(make_jwt())
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API, force=True,
                             refresh_token="env-refresh")
        assert bundle.source == "api"
        assert calls == {"refresh": 0, "api": 1, "browser": 0}

    def test_force_under_xdist_does_not_resurrect_cache(self, monkeypatch):
        # clear_cache 只删 worker 副本，播种会把主标签文件复制回来——整级绕过才是正解
        monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
        state_store.write_state_file(self.cache_dir / "login_B.json",
                                     make_state_json(make_jwt()))
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API, force=True)
        assert bundle.source == "api"
        assert calls == {"refresh": 0, "api": 1, "browser": 0}

    def test_env_refresh_switch_forces_relogin(self, monkeypatch):
        self._prime_cache(make_jwt())
        monkeypatch.setenv("AUTH_STORAGE_REFRESH", "1")
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API)
        assert bundle.source == "api"
        assert calls["api"] == 1

    def test_label_isolation_peer_cache_misses_main(self, monkeypatch):
        # 主账号缓存就位，B 账号取 token——绝不许串号（越权用例的前提）
        state_store.write_state_file(state_store.storage_path("", self.cache_dir),
                                     make_state_json(make_jwt()))
        calls = self._stub_levels(monkeypatch)
        bundle = chain_login(self.CRED, self.PEER_API)
        assert bundle.source == "api"
        assert calls == {"refresh": 0, "api": 1, "browser": 0}

    def test_all_levels_fail_aggregates_reasons(self, monkeypatch):
        self._stub_levels(
            monkeypatch,
            refresh_result=LoginFailureError("续期原因丙"),
            api_result=LoginFailureError("API 原因甲"),
            browser_result=LoginFailureError("浏览器原因乙"))
        with pytest.raises(LoginFailureError) as exc:
            chain_login(self.CRED, self.PEER_API, refresh_token="r")
        msg = str(exc.value)
        assert "四级解析链全部失败" in msg
        # 排障可直接定位级别：三级原因一个都不能被吞掉
        assert "API 原因甲" in msg and "浏览器原因乙" in msg and "续期原因丙" in msg

    def test_missing_base_url_rejected(self):
        with pytest.raises(LoginFailureError, match="base_url"):
            chain_login(self.CRED, "")

    def test_bundle_dict_compat(self):
        # conftest 旧消费形态：{"access_token", "refresh_token"} 键名不变
        bundle = provider.TokenBundle("at", "rt", "cache")
        assert bundle.to_dict() == {"access_token": "at", "refresh_token": "rt"}

    def test_bundle_refresh_token_defaults_to_none(self):
        # 缺省必须是 None 而不是空串："没信息"与"信息为空"是两回事
        assert provider.TokenBundle("at").refresh_token is None


# ── 5. 分层与依赖守护 ─────────────────────────────────────────────────


class TestLayeringGuards:
    """通用性的机制保证：框架包对用例栈零反向依赖、playwright 仅延迟 import。"""

    AUTH_PKG = Path(account_mod.__file__).resolve().parent

    # 用例栈顶层包名（框架包的任何 import 行出现其一即分层破坏）
    STACK_ROOTS = ("core.", "conftest", "test_cases")

    def test_no_reverse_import_of_test_stack(self):
        offenders = []
        for py in sorted(self.AUTH_PKG.glob("*.py")):
            for lineno, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                # 只查 import 行：框架包内绝对导入用例栈必为 "import X"/"from X ..." 形态；
                # 相对导入（from . / from core.auth.xxx 在包内为 from .）不命中本检查
                if not stripped.startswith(("import ", "from ")):
                    continue
                head = stripped.split()[1] if len(stripped.split()) > 1 else ""
                if head.startswith(self.STACK_ROOTS):
                    offenders.append(f"{py.name}:{lineno}: {stripped}")
        assert offenders == [], "框架包反向依赖用例栈：" + "; ".join(offenders)

    def test_playwright_only_lazy_import(self):
        # playwright 必须全部在函数体内延迟 import——收集期无浏览器内核/无内核
        # 安装时，模块级 import 会让整个离线套件收集即崩（零缩进即模块级）
        offenders = []
        for py in sorted(self.AUTH_PKG.glob("*.py")):
            for lineno, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith(("import playwright", "from playwright")) \
                        and not line[0].isspace():
                    offenders.append(f"{py.name}:{lineno}")
        assert offenders == [], "playwright 出现模块级 import：" + "; ".join(offenders)

    def test_browser_login_headful_constant(self):
        # 产品事实锁定：headless 过不了滑块，浏览器级必须恒定 headful——
        # 若有人加回头开关/改回 headless=True，此断言与真实复验双重拦截
        source = (self.AUTH_PKG / "browser_login.py").read_text(encoding="utf-8")
        assert "headless=False" in source
        assert "headless=True" not in source
        assert "LOGIN_HEADLESS" not in source

    def test_package_exports_capability_surface(self):
        # conftest/UI 栈依赖的公开能力面：缺一个导出就会在真实运行期炸
        for name in ("login", "TokenBundle", "AccountCredential", "LoginProvider",
                     "UniresearchLoginProvider", "set_login_provider",
                     "get_login_provider", "LoginFailureError"):
            assert hasattr(provider, name) or hasattr(browser_login, name), name
        import test_framework.core.auth as auth_pkg
        assert "login" in auth_pkg.__all__
