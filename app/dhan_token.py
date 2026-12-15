"""Keep a Dhan access token alive without manual daily renewal.

Dhan Web tokens last 24 hours. `GET /v2/RenewToken` swaps an *active* token for a new one with
another 24 hours, but cannot revive an expired one. So:
- DHAN_ACCESS_TOKEN (env / Heroku config var) is the seed token you paste in once;
- each renewed token is saved in the `broker_tokens` table;
- the newest unexpired of the two is used, so pasting a fresh token into the config var
  after a lapse takes over automatically.
Run scripts.refresh_dhan_token hourly (Heroku Scheduler) so renewal always happens in time.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.dhan import TOKEN_HELP, DhanAuthError, DhanError, _error_code, _ist, token_expiry
from app.models import BrokerToken

BROKER = "dhan"
IST = ZoneInfo("Asia/Kolkata")


@dataclass
class TokenInfo:
    token: str
    expires_at: datetime | None  # aware UTC; None if the token isn't a readable JWT
    source: str  # "config" (DHAN_ACCESS_TOKEN) or "database" (renewed)

    def time_left(self, now: datetime | None = None) -> timedelta | None:
        return None if self.expires_at is None else self.expires_at - (now or datetime.now(UTC))


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)  # SQLite drops tzinfo


async def current_token(session: AsyncSession, s: Settings | None = None) -> TokenInfo | None:
    """The newest of the configured and the stored (renewed) token, by expiry."""
    s = s or get_settings()
    candidates: list[TokenInfo] = []
    if s.dhan_access_token:
        candidates.append(TokenInfo(s.dhan_access_token.strip(),
                                    token_expiry(s.dhan_access_token), "config"))
    row = await session.get(BrokerToken, BROKER)
    if row and row.client_id == s.dhan_client_id:
        exp = token_expiry(row.access_token) or _aware(row.expires_at)
        candidates.append(TokenInfo(row.access_token, exp, "database"))
    if not candidates:
        return None
    floor = datetime.min.replace(tzinfo=UTC)
    return max(candidates, key=lambda t: t.expires_at or floor)


def _is_invalid_token(resp: httpx.Response) -> bool:
    return "DH-906" in _error_code(resp) or "DH-901" in _error_code(resp)


def _looks_like_jwt(v: object) -> bool:
    return isinstance(v, str) and token_expiry(v) is not None


def _find_token(resp: httpx.Response) -> tuple[str | None, str | None]:
    """(token, expiryTime) from a renewal response, wherever the token sits."""
    try:
        body = resp.json()
    except ValueError:
        text = resp.text.strip().strip('"')
        return (text, None) if _looks_like_jwt(text) else (None, None)
    if _looks_like_jwt(body):
        return body, None
    stack = [body]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key in ("accessToken", "access_token", "token", "jwtToken"):
                if _looks_like_jwt(node.get(key)):
                    exp = node.get("expiryTime") or node.get("expiry_time")
                    return node[key].strip(), exp if isinstance(exp, str) else None
            for v in node.values():
                if _looks_like_jwt(v):
                    return v.strip(), None
                stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)
    return None, None


def _shape(resp: httpx.Response) -> str:
    """Field names only, never values, for diagnosing an unexpected response."""
    try:
        body = resp.json()
    except ValueError:
        return f"non-JSON body of {len(resp.text)} chars"
    if isinstance(body, dict):
        return ", ".join(f"{k}:{type(v).__name__}" for k, v in body.items()) or "empty object"
    return type(body).__name__


def _parse_expiry(token: str, expiry_time: str | None) -> datetime:
    if exp := token_expiry(token):
        return exp
    if expiry_time:  # e.g. "2025-01-01T09:00:00.000", Dhan's local (IST) time
        try:
            dt = datetime.fromisoformat(expiry_time)
            return (dt if dt.tzinfo else dt.replace(tzinfo=IST)).astimezone(UTC)
        except ValueError:
            pass
    return datetime.now(UTC) + timedelta(hours=24)


async def renew(session: AsyncSession, *, min_remaining: timedelta = timedelta(hours=6),
                force: bool = False, s: Settings | None = None,
                http: httpx.AsyncClient | None = None) -> dict:
    """Renew the token if it expires within `min_remaining` (or always with force).

    Returns {"renewed", "token", "expires_at", "source"}. Raises DhanAuthError when there is no
    usable token (missing, expired, or rejected) and DhanError for other renewal failures.
    """
    s = s or get_settings()
    if not s.dhan_client_id:
        raise DhanAuthError("Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN.")
    info = await current_token(session, s)
    if info is None:
        raise DhanAuthError("Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN.")
    left = info.time_left()
    if left is not None and left <= timedelta(0):
        raise DhanAuthError(f"Dhan access token expired on {_ist(info.expires_at)}; it can no "
                            f"longer be renewed. {TOKEN_HELP}")
    if not force and left is not None and left > min_remaining:
        return {"renewed": False, "token": info.token, "expires_at": info.expires_at,
                "source": info.source}

    client = http or httpx.AsyncClient(base_url=s.dhan_base_url, timeout=30)
    try:
        resp = await client.get("/RenewToken", headers={
            "access-token": info.token, "dhanClientId": s.dhan_client_id,
            "Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise DhanError(f"Token renewal request failed: {type(exc).__name__}") from exc
    finally:
        if http is None:
            await client.aclose()
    if resp.status_code == 401 or _is_invalid_token(resp):
        raise DhanAuthError(f"Dhan refused to renew the token ({_error_code(resp)}). {TOKEN_HELP}")
    if resp.status_code >= 400:
        raise DhanError(f"Token renewal failed: Dhan {resp.status_code} ({_error_code(resp)})")
    # A successful renewal invalidates the old token, so the new one must never be dropped:
    # accept it from any field (or a bare-text body) rather than only the documented one.
    new_token, expiry_time = _find_token(resp)
    if not new_token:
        raise DhanAuthError(
            "Dhan accepted the renewal but the response had no recognisable token "
            f"(fields: {_shape(resp)}). The old token may now be invalid. {TOKEN_HELP}")
    new_exp = _parse_expiry(new_token, expiry_time)

    row = await session.get(BrokerToken, BROKER)
    if row is None:
        row = BrokerToken(broker=BROKER)
        session.add(row)
    row.client_id = s.dhan_client_id
    row.access_token = new_token
    row.expires_at = new_exp
    row.source = "renewed"
    await session.commit()
    return {"renewed": True, "token": new_token, "expires_at": new_exp, "source": "database",
            "previous_expires_at": info.expires_at}


async def token_status(session: AsyncSession, s: Settings | None = None) -> dict:
    """Token health for the API/UI. Never includes the token itself."""
    s = s or get_settings()
    info = await current_token(session, s) if s.dhan_client_id else None
    if info is None:
        return {"configured": False}
    left = info.time_left()
    return {
        "configured": True,
        "source": info.source,
        "expires_at": info.expires_at.isoformat() if info.expires_at else None,
        "expires_at_ist": _ist(info.expires_at) if info.expires_at else None,
        "hours_left": round(left.total_seconds() / 3600, 1) if left is not None else None,
        "expired": left is not None and left <= timedelta(0),
    }
