"""JWT 登录鉴权、PBKDF2 密码校验、限流防爆破与服务能力声明接口。"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import secrets
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from koerelay.config import AppConfig, UserAccountConfig


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode((segment + pad).encode("ascii"))


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 120_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(plain: str, stored: str) -> bool:
    if stored.startswith("pbkdf2_sha256$"):
        parts = stored.split("$")
        if len(parts) != 3:
            return False
        _, salt, expected_hex = parts
        dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("ascii"), 120_000)
        return hmac.compare_digest(dk.hex(), expected_hex)
    return hmac.compare_digest(plain.encode("utf-8"), stored.encode("utf-8"))


def _password_ver(stored_password: str) -> str:
    return hashlib.sha256((stored_password or "").encode("utf-8")).hexdigest()[:12]


_DUMMY_HASH = hash_password("dummy-constant-time-pad")
_LOGIN_FAILURES: dict[str, list[float]] = {}
_LOGIN_LOCKOUTS: dict[str, float] = {}
_LOGIN_WINDOW_SEC = 120.0
_LOGIN_MAX_FAILS = 10
_LOGIN_LOCK_SEC = 60.0


def _client_ip(request: Request) -> str:
    real_ip = request.headers.get("X-Real-IP", "").strip()
    if real_ip:
        return real_ip
    xff = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
    if xff:
        # Rightmost hop added by our trusted reverse proxy cannot be forged by the origin client.
        return xff[-1]
    return request.client.host if request.client else "unknown"


def _prune_login_rate_state(now: float) -> None:
    if len(_LOGIN_LOCKOUTS) > 512:
        expired_locks = [k for k, until in _LOGIN_LOCKOUTS.items() if until <= now]
        for k in expired_locks:
            _LOGIN_LOCKOUTS.pop(k, None)
    if len(_LOGIN_FAILURES) > 1024:
        stale_keys = [
            k
            for k, ts_list in _LOGIN_FAILURES.items()
            if not ts_list or (now - ts_list[-1]) > _LOGIN_WINDOW_SEC
        ]
        for k in stale_keys:
            _LOGIN_FAILURES.pop(k, None)


def create_jwt(
    username: str,
    group: str,
    secret: str,
    expire_days: int,
    *,
    expire_seconds: Optional[int] = None,
    pw_ver: str = "",
) -> str:
    now = int(time.time())
    ttl = int(expire_seconds) if expire_seconds is not None else int(expire_days) * 86400
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    claims: dict[str, object] = {
        "sub": username,
        "grp": group,
        "iat": now,
        "exp": now + max(60, ttl),
    }
    if pw_ver:
        claims["ver"] = pw_ver
    payload = _b64url_encode(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


def decode_jwt(token: str, secret: str) -> Optional[dict]:
    parts = token.split(".")
    if len(parts) != 3:
        return None
    header_b64, payload_b64, sig_b64 = parts
    try:
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


@dataclass(slots=True)
class AuthenticatedUser:
    username: str
    group: str


_PLACEHOLDER_PASSWORDS = {"", "CHANGE_ME_PASSWORD"}


def validate_security_config(cfg: AppConfig) -> list[str]:
    """Return startup security errors when auth is enabled with placeholder credentials."""
    if not cfg.server.auth_required:
        return []
    issues: list[str] = []
    secret = (cfg.server.jwt_secret or "").strip()
    if not secret or secret.startswith("CHANGE_ME") or len(secret) < 16 or len(set(secret)) < 6:
        issues.append("server.jwt_secret 未配置或强度不足（请替换为至少 16 位的高随机字符串）")
    for u in cfg.users:
        if (u.password or "").strip() in _PLACEHOLDER_PASSWORDS:
            issues.append(f"users 中账号 '{u.username}' 的密码仍为默认占位值 CHANGE_ME_PASSWORD 或为空")
    return issues


def _find_user(cfg: AppConfig, username: str) -> Optional[UserAccountConfig]:
    for u in cfg.users:
        if u.username == username:
            return u
    return None


def get_current_user(request: Request) -> AuthenticatedUser:
    cfg: AppConfig = request.app.state.container.config
    if not cfg.server.auth_required:
        # Anonymous mode stays least-privilege ("user"); never grant administrator implicitly.
        return AuthenticatedUser(username="guest", group="user")

    auth_header = request.headers.get("Authorization", "").strip()
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No authorization token was found",
        )
    token = auth_header[7:].strip()
    payload = decode_jwt(token, cfg.server.jwt_secret)
    if not payload or not payload.get("sub"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="jwt expired or invalid",
        )
    username = str(payload["sub"])
    user_cfg = _find_user(cfg, username)
    if user_cfg is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User no longer exists",
        )
    if payload.get("ver") != _password_ver(user_cfg.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credentials changed, please login again",
        )
    return AuthenticatedUser(username=user_cfg.username, group=user_cfg.group)


class LoginPayload(BaseModel):
    name: str
    password: str


router = APIRouter()


@router.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def _capabilities_payload(cfg: AppConfig) -> dict:
    label = (cfg.server.directories_label or "").strip() or "目录"
    return {
        "directories": bool(cfg.server.directories_enabled),
        "directoryLabel": label,
    }


@router.post("/api/auth/me")
async def login(body: LoginPayload, request: Request) -> dict:
    cfg: AppConfig = request.app.state.container.config
    uname = body.name.strip()
    rate_key = f"{_client_ip(request)}:{uname.lower()}"
    now = time.monotonic()
    locked_until = _LOGIN_LOCKOUTS.get(rate_key, 0.0)
    if locked_until > now:
        retry_sec = max(1, int(locked_until - now))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts, try again later",
            headers={"Retry-After": str(retry_sec)},
        )

    user_cfg = _find_user(cfg, uname)
    if user_cfg is not None and (user_cfg.password or "").strip() in _PLACEHOLDER_PASSWORDS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Default placeholder password must be changed in config.yaml",
        )
    if user_cfg is None:
        # Run dummy PBKDF2 to avoid timing differences between unknown and wrong passwords.
        verify_password(body.password, _DUMMY_HASH)
        ok = False
    else:
        ok = verify_password(body.password, user_cfg.password)

    if not ok or user_cfg is None:
        _prune_login_rate_state(now)
        fails = [t for t in _LOGIN_FAILURES.get(rate_key, []) if now - t <= _LOGIN_WINDOW_SEC]
        fails.append(now)
        _LOGIN_FAILURES[rate_key] = fails
        if len(fails) >= _LOGIN_MAX_FAILS:
            _LOGIN_LOCKOUTS[rate_key] = now + _LOGIN_LOCK_SEC
            _LOGIN_FAILURES.pop(rate_key, None)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    _LOGIN_FAILURES.pop(rate_key, None)
    _LOGIN_LOCKOUTS.pop(rate_key, None)
    token = create_jwt(
        username=user_cfg.username,
        group=user_cfg.group,
        secret=cfg.server.jwt_secret,
        expire_days=cfg.server.jwt_expire_days,
        pw_ver=_password_ver(user_cfg.password),
    )
    return {
        "token": token,
        "user": {
            "loggedIn": True,
            "name": user_cfg.username,
            "email": None,
            "group": user_cfg.group,
        },
        "capabilities": _capabilities_payload(cfg),
    }


@router.get("/api/auth/me")
async def auth_me(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    cfg: AppConfig = request.app.state.container.config
    return {
        "auth": cfg.server.auth_required,
        "user": {
            "loggedIn": True,
            "name": user.username,
            "email": None,
            "group": user.group,
        },
        "capabilities": _capabilities_payload(cfg),
    }
