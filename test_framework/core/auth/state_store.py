"""
登录态缓存模块 — storage_state 文件生命周期与 token 新鲜度判定。

设计模式：单一事实源（登录态磁盘缓存的读写/判定全部收口本模块）
职责：
    - 缓存路径约定：默认 <仓库根>/artifacts/.auth/（被 .gitignore 的
      artifacts/* 天然排除，含 cookie/token 的登录态永不入库），AUTH_CACHE_DIR 覆盖
    - 按账号标签隔离文件名；xdist 场景每 worker 独立副本并由 master 播种
    - 从 storage_state JSON 中按 origin 提取 accessToken / refreshToken
      （真实形态快照钉死）
    - 新鲜度判定：**本地写入时间 + 签发寿命（expiresIn）**，不信 JWT exp 的
      绝对到期日（本产品 exp 指向 2033 年，见下方"判据取舍"）
    - 强制刷新开关（AUTH_STORAGE_REFRESH）

依赖：
    - 仅标准库（json/base64/os/pathlib/time/dataclasses/typing）

说明：
    机制移植自 e:\\uniresearch-test\\uniresearch-ui-automation 的
    framework/fixtures/auth_fixtures.py（路径/播种/强制刷新）与
    utils/api_client.py::storage_state_login（origin 匹配提取）。
    localStorage 键名形态取自真实缓存快照：键带版本前缀
    （如 uniresearch-5.1.0-prod-core-access），值为含 accessToken/
    refreshToken/accessCodes 的 JSON——因此按"名字包含 core-access"匹配而非
    精确键名。

    判据取舍（2026-11-23 隔天 401 实测后改写）：本产品展示给客户端的 JWT
    载荷形如 {"expiresIn":"3600000","exp":2010391462}——exp 指向 2033 年，
    服务端真实寿命由 expiresIn（1 小时）决定。旧实现单信 exp，导致跨小时的
    缓存照样判"新鲜"并把死 token 交出去。现改以缓存文件写入时间推算年龄，
    过期方向一律取保守侧：宁可多花一次轻量续期，不把失效 token 递到用例手里。

作者：framework-team
版本：1.0.0
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

# 强制刷新开关的环境变量名（对齐源仓 PYTEST_AUTH_STORAGE_REFRESH 语义，
# 更名为框架前缀无关的通用名，值判定沿用 1/true/yes）；键名在调用处
# 以字面量传给 os.getenv——使 test_env_doc_contract 的扫描器能直接命中，
# 保持"读了的键必须文档化"双向守护的真实性（间接常量引用扫不到）

# JWT 过期判定的安全余量（秒）：临期 token 提前视为过期，避免请求半路失效
TOKEN_EXPIRY_SKEW_S = 60.0

# 载荷里既无 expiresIn 也无 exp 时（不透明 token 等），缓存可复用的最大年龄
UNKNOWN_LIFETIME_S = 1800.0

# 真实快照里的字段名（camelCase 为产品形态，snake_case 为 OAuth2 标准形态）
_ACCESS_KEYS = ("accessToken", "access_token")
_REFRESH_KEYS = ("refreshToken", "refresh_token")


@dataclass(frozen=True)
class CachedState:
    """磁盘缓存的读取结果（登录态缓存对外的唯一值对象）。

    Attributes:
        access_token: 缓存里的 accessToken。
        refresh_token: 缓存里的 refreshToken；快照中没有则为 None（不是空串——
            消费方必须能区分"确实没有续期令牌"与"没去取")。
        fresh: 按写入时间与签发寿命推算是否仍在有效期内；为 False 时
            access_token 不可直接复用，但 refresh_token 仍可用于静默续期。
    """

    access_token: str
    refresh_token: Optional[str] = None
    fresh: bool = True


def default_cache_dir() -> Path:
    """登录态缓存根目录：AUTH_CACHE_DIR 覆盖，默认 <仓库根>/artifacts/.auth。

    仓库根由本文件位置回溯三级（test_framework/core/auth/ → 仓库根）；
    artifacts/* 已在 .gitignore 中整体忽略，缓存不会误入库。
    """
    override = os.getenv("AUTH_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / "artifacts" / ".auth"


def storage_path(label: str = "", cache_dir: Optional[Path] = None) -> Path:
    """按账号标签计算 storage_state 文件路径（xdist worker 自动分文件）。

    Args:
        label: 账号标签，"" 为主账号（login_master.json），"B" 为对端账号
            （login_B.json）——跨账号场景两账号缓存物理隔离。
        cache_dir: 缓存目录，None 用 default_cache_dir()。

    Returns:
        缓存 JSON 的目标路径（不保证已存在）。
    """
    base = cache_dir or default_cache_dir()
    name = f"login_{label or 'master'}"
    wid = os.environ.get("PYTEST_XDIST_WORKER", "")
    if wid:
        # 并行时每 worker 独立文件，避免并发写同一 JSON 互相踩踏
        name = f"{name}_{wid}"
    return base / f"{name}.json"


def seed_worker_copy(label: str = "", cache_dir: Optional[Path] = None) -> None:
    """worker 缓存缺失时从主账号标签文件播种一份，避免每 worker 都触发滑块登录。

    复制失败静默容忍（后续登录流程自带回写兜底），与源仓行为一致。
    """
    target = storage_path(label, cache_dir)
    wid = os.environ.get("PYTEST_XDIST_WORKER", "")
    if not wid or target.is_file():
        return
    master = (cache_dir or default_cache_dir()) / f"login_{label or 'master'}.json"
    try:
        if master.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(master, target)
    except OSError:
        pass


def refresh_requested() -> bool:
    """是否请求强制重登（AUTH_STORAGE_REFRESH=1/true/yes，大小写不敏感）。"""
    return os.getenv("AUTH_STORAGE_REFRESH", "").strip().lower() in ("1", "true", "yes")


def clear_cache(label: str = "", cache_dir: Optional[Path] = None) -> None:
    """删除指定账号标签的登录态缓存（强制刷新路径与用例清理共用）。"""
    try:
        storage_path(label, cache_dir).unlink(missing_ok=True)
    except OSError:
        pass


def _normalize_origin(base_url: str) -> str:
    """把 API 形态地址归一化为前端 origin（去 /restapi 后缀与末尾斜杠）。

    storage_state 的 origins 记录的是浏览器地址栏 origin（如
    https://app.uniresearch.cn），而用例栈配置的 base_url 常带 /restapi
    后缀（prod 实测：SPA 与 API 同 host，API 挂在同域 /restapi 下），
    匹配前必须归一，否则缓存永远命中不了。
    """
    url = (base_url or "").rstrip("/")
    if url.endswith("/restapi"):
        url = url[: -len("/restapi")]
    return url.rstrip("/")


def _entry_payload(state: Dict[str, Any], base_url: str) -> Optional[Dict[str, Any]]:
    """定位 origin 匹配且键名含 core-access 的条目，返回其解析后的字段字典。

    accessToken 与 refreshToken 同条同源，因此提取先收口到"定位条目"，
    再由 extract_token / extract_refresh_token 各取一个字段，避免两处匹配
    规则漂移（历史上只取 access 不取 refresh，续期令牌就这么丢了）。

    Returns:
        字段字典；origin 不匹配/无 core-access 键/条目为空时返回 None。
    """
    target = _normalize_origin(base_url)
    for origin_entry in state.get("origins", []):
        if _normalize_origin(origin_entry.get("origin", "")) != target:
            continue
        for item in origin_entry.get("localStorage", []):
            name = str(item.get("name", ""))
            # 键名带产品版本前缀，按"包含 core-access"匹配（真实快照形态）
            if "core-access" not in name:
                continue
            raw = str(item.get("value", ""))
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
            except ValueError:
                # 少数构建直接把 token 存为裸字符串
                return {"accessToken": raw}
            if isinstance(parsed, dict) and parsed:
                return parsed
            return {"accessToken": raw}  # 值为数组/标量等非对象形态：按裸 token 处理
        break  # origin 匹配但无有效键：不再遍历其他 origin
    return None


def _pick_field(payload: Optional[Dict[str, Any]], keys: tuple) -> Optional[str]:
    """按候选键名取非空字段（camelCase 优先，兼容 OAuth2 snake_case）。"""
    if not payload:
        return None
    for key in keys:
        value = payload.get(key)
        if value:
            return str(value)
    return None


def extract_token(state: Dict[str, Any], base_url: str) -> Optional[str]:
    """从 storage_state 结构中按 origin 提取 accessToken；找不到返回 None。

    Args:
        state: Playwright storage_state 反序列化后的字典
            （{"cookies": [...], "origins": [{"origin", "localStorage"}]}）。
        base_url: 配置的 API 地址，内部归一化为 origin 后匹配。

    Returns:
        accessToken 字符串，或 None（origin 不匹配/无 core-access 键/解析失败）。
    """
    return _pick_field(_entry_payload(state, base_url), _ACCESS_KEYS)


def extract_refresh_token(state: Dict[str, Any], base_url: str) -> Optional[str]:
    """提取同一条目里的 refreshToken；确实没有时返回 None（不是空串）。

    静默续期级（provider 解析链第 2 级）只靠这个字段就能活：
    grant_type=refresh_token 是免验证码的纯 API 调用。
    """
    return _pick_field(_entry_payload(state, base_url), _REFRESH_KEYS)


def _jwt_payload(token: str) -> Optional[Dict[str, Any]]:
    """解 JWT 中段（base64url）为字典；非 JWT/解析失败返回 None。"""
    try:
        payload_b64 = token.split(".")[1]
        # base64 需要 4 字节对齐，JWT 段通常省略 padding
        payload_b64 += "=" * (4 - len(payload_b64) % 4)
        parsed = json.loads(base64.b64decode(payload_b64))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def token_expires_at(token: str) -> Optional[float]:
    """解 JWT payload 的 exp（Unix 秒）；非 JWT/无 exp/解析失败返回 None。

    注意：本产品的 exp 不可用作新鲜度判据（指向 2033 年），仅供无 expiresIn
    的产品形态回退使用。
    """
    payload = _jwt_payload(token)
    if not payload:
        return None
    exp = payload.get("exp")
    try:
        return float(exp) if exp is not None else None
    except (TypeError, ValueError):
        return None


def _to_seconds(raw: Any) -> Optional[float]:
    """把 expiresIn 归一为秒：>= 86400 视为毫秒（本产品实测 3600000 = 1 小时）。

    这是量级判据而非精确判据，代价是一处已知误读：寿命若写成 86400 秒
    （正好 1 天）会被当毫秒读成 86.4 秒。误读方向是“提前判过期”→ 多走一次
    续期/重登，宁可白续一次也不把可能已死的 token 交出去，故可接受。
    字符串/数字两种形态都吃。
    """
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value / 1000.0 if value >= 86400 else value


def token_lifetime_s(token: str) -> Optional[float]:
    """从载荷解出令牌寿命（秒）：优先 expiresIn，次选 exp - iat；都无则 None。"""
    payload = _jwt_payload(token)
    if not payload:
        return None
    for key in ("expiresIn", "expires_in"):
        if payload.get(key) is not None:
            seconds = _to_seconds(payload[key])
            if seconds is not None:
                return seconds
    exp, iat = payload.get("exp"), payload.get("iat")
    try:
        span = float(exp) - float(iat)
    except (TypeError, ValueError):
        return None
    return span if span > 0 else None


def is_token_fresh(token: str, issued_at: float, skew_s: float = TOKEN_EXPIRY_SKEW_S,
                   now: Optional[float] = None) -> bool:
    """token 现在是否仍可用：按"写入时间 + 签发寿命"推算，不信绝对到期日。

    判据优先级（命中即返，不再往下）：
        1. expiresIn / exp-iat 相对寿命 → 年龄 < 寿命 - 安全余量 才算新鲜
        2. 只有绝对 exp（其它产品形态）→ exp > now + 安全余量
        3. 完全没有到期信息 → 年龄 < UNKNOWN_LIFETIME_S（保守上限）

    Args:
        token: JWT 或不透明 token 字符串。
        issued_at: 令牌的本地写入时间（缓存文件 mtime，Unix 秒）；
            拿不到时传 0 即自然判为过期（保守方向）。
        skew_s: 安全余量（秒），临期即判不新鲜，防请求半路失效。
        now: 当前时间，仅供契约用例传固定值做确定性断言。
    """
    current = time.time() if now is None else now
    age = current - issued_at
    lifetime = token_lifetime_s(token)
    if lifetime is not None:
        return age < lifetime - skew_s
    exp = token_expires_at(token)
    if exp is not None:
        return exp > current + skew_s
    return age < UNKNOWN_LIFETIME_S


def read_state_file(path: Path) -> Optional[Dict[str, Any]]:
    """读 storage_state JSON；不存在/损坏返回 None（损坏视同无缓存重登）。"""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def write_state_file(path: Path, state: Dict[str, Any]) -> None:
    """落盘 storage_state JSON（自动建目录）；浏览器登录成功后的回写入口。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def load_cached_state(label: str = "", base_url: str = "",
                      cache_dir: Optional[Path] = None) -> Optional[CachedState]:
    """一体化读取：文件 → 结构 → access/refresh → 新鲜度。

    这是 provider 解析链第一级（缓存复用）的判定入口。返回 None 代表
    “根本没有可用缓存”；返回 CachedState(fresh=False) 代表“token 过期但
    续期令牌可能还在”——两者对降级路径的含义不同，故不能压成 Optional[str]。
    """
    seed_worker_copy(label, cache_dir)
    path = storage_path(label, cache_dir)
    state = read_state_file(path)
    if not state:
        return None
    access = extract_token(state, base_url)
    if not access:
        return None
    try:
        issued_at = path.stat().st_mtime
    except OSError:
        issued_at = 0.0  # 拿不到写入时间：按最保守处理（判过期→走续期/重登）
    return CachedState(
        access_token=access,
        refresh_token=extract_refresh_token(state, base_url),
        fresh=is_token_fresh(access, issued_at),
    )


def load_cached_token(label: str = "", base_url: str = "",
                      cache_dir: Optional[Path] = None) -> Optional[str]:
    """仅取 access token 的简便入口（只在判为新鲜时返回值）。"""
    cached = load_cached_state(label, base_url, cache_dir)
    if cached is None or not cached.fresh:
        return None
    return cached.access_token
