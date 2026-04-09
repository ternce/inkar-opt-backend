from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _jwt_exp_unix(token: str) -> int | None:
    """Returns exp from JWT (unix seconds) without verifying signature."""

    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        exp = payload.get("exp")
        return int(exp) if exp is not None else None
    except Exception:
        return None


def _is_expired(exp_unix: int | None, skew_seconds: int = 30) -> bool:
    if exp_unix is None:
        return False
    return time.time() >= (exp_unix - skew_seconds)


@dataclass
class ProvisorTokens:
    access: str
    refresh: str
    access_exp_unix: int | None


_tokens: ProvisorTokens | None = None
_lock = asyncio.Lock()


class ProvisorAuthError(RuntimeError):
    pass


async def _create_tokens(*, client: httpx.AsyncClient, login: str, password: str) -> ProvisorTokens:
    resp = await client.post(
        "/Token/CreateAll",
        json={
            "login": login,
            "password": password,
        },
    )
    if resp.status_code >= 400:
        raise ProvisorAuthError(f"Token/CreateAll failed: HTTP {resp.status_code}: {resp.text}")

    data = resp.json()
    access = (data.get("accessToken") or "").strip()
    refresh = (data.get("refreshToken") or "").strip()
    if not access or not refresh:
        raise ProvisorAuthError("Token/CreateAll returned empty tokens")

    return ProvisorTokens(access=access, refresh=refresh, access_exp_unix=_jwt_exp_unix(access))


async def _update_tokens(*, client: httpx.AsyncClient, access: str, refresh: str) -> ProvisorTokens:
    resp = await client.post(
        "/Token/Update",
        json={
            "Access": access,
            "Refresh": refresh,
        },
    )
    if resp.status_code >= 400:
        raise ProvisorAuthError(f"Token/Update failed: HTTP {resp.status_code}: {resp.text}")

    data = resp.json()
    new_access = (data.get("accessToken") or "").strip()
    new_refresh = (data.get("refreshToken") or "").strip()
    if not new_access or not new_refresh:
        raise ProvisorAuthError("Token/Update returned empty tokens")

    return ProvisorTokens(access=new_access, refresh=new_refresh, access_exp_unix=_jwt_exp_unix(new_access))


async def get_access_token(
    *,
    base_url: str,
    login: str | None,
    password: str | None,
    timeout_seconds: float = 30.0,
) -> str:
    """Returns a valid access token. Caches and refreshes tokens in-memory."""

    global _tokens

    parsed = urlparse(base_url)
    if parsed.path not in ("", "/"):
        raise ProvisorAuthError(
            "PROVISOR_BASE_URL must be the API origin (e.g., https://api.provisor.kz) without a path"
        )

    login_s = (login or "").strip()
    password_s = (password or "").strip()
    if not login_s or not password_s:
        raise ProvisorAuthError("PROVISOR_LOGIN/PROVISOR_PASSWORD is not configured")

    async with _lock:
        if _tokens and _tokens.access and not _is_expired(_tokens.access_exp_unix):
            return _tokens.access

        timeout = httpx.Timeout(connect=10.0, read=timeout_seconds, write=30.0, pool=30.0)
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
            if _tokens and _tokens.access and _tokens.refresh:
                try:
                    _tokens = await _update_tokens(client=client, access=_tokens.access, refresh=_tokens.refresh)
                    return _tokens.access
                except Exception:
                    _tokens = None

            _tokens = await _create_tokens(client=client, login=login_s, password=password_s)
            return _tokens.access


async def get_prices_by_filial_id(
    *,
    base_url: str,
    login: str | None,
    password: str | None,
    filial_id: int,
    timeout_seconds: float = 120.0,
) -> list[dict]:
    """Fetches /Price/GetByFilialId?filialId=... returning JSON list."""

    if filial_id <= 0:
        raise ValueError("filial_id must be positive")

    timeout = httpx.Timeout(connect=10.0, read=timeout_seconds, write=30.0, pool=30.0)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        token = await get_access_token(base_url=base_url, login=login, password=password, timeout_seconds=timeout_seconds)

        async def _call(access_token: str) -> httpx.Response:
            return await client.get(
                "/Price/GetByFilialId",
                params={"filialId": filial_id},
                headers={"Authorization": f"Bearer {access_token}"},
            )

        resp = await _call(token)

        # If token expired/invalid, try refresh/re-login once.
        if resp.status_code in (401, 403):
            global _tokens
            async with _lock:
                _tokens = None
            token2 = await get_access_token(base_url=base_url, login=login, password=password, timeout_seconds=timeout_seconds)
            resp = await _call(token2)

        if resp.status_code >= 400:
            raise ProvisorAuthError(f"Price/GetByFilialId failed: HTTP {resp.status_code}: {resp.text}")

        try:
            data = resp.json()
        except Exception:
            raise ProvisorAuthError(f"Price/GetByFilialId returned invalid JSON: {resp.text}")
        if not isinstance(data, list):
            raise ProvisorAuthError("Price/GetByFilialId returned non-list JSON")
        return data
