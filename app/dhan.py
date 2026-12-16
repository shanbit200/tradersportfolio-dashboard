"""Minimal DhanHQ v2 client for prices and candles (data APIs only, no order placement).

Docs: https://docs.dhanhq.co/api/v2/
- Data APIs: 5 requests/s, 100,000/day. Intraday history: max 90 days per request.
  Not in the docs, but seen on 16 Dec 2026: 429s after about 10,000 requests in an hour.
- Market quotes: 1 request/s, 1,000 instruments per request. Dhan warns that repeatedly
  exceeding this can get a user blocked, so every request goes through a limiter.
- Security IDs come from the scrip master CSV (see app/instruments.py).
"""

import asyncio
import base64
import json
import time
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import polars as pl

from app.config import Settings, get_settings

MAX_DAYS_PER_REQUEST = 90
QUOTES_PER_REQUEST = 1000
MAX_ATTEMPTS = 3


class RateLimiter:
    """Spaces requests at least `interval` seconds apart across all tasks in this process.

    When Dhan says "too many requests", every task pauses: 5 s, then 10, 20, 40, 60. After
    `max_pauses` in a row without a success, requests fail with DhanThrottled."""

    def __init__(self, interval: float, max_pauses: int):
        self.interval = interval
        self.max_pauses = max_pauses
        self._next = 0.0
        self._pause_began = 0.0
        self._paused_until = 0.0
        self._pauses = 0

    async def wait(self) -> None:
        while True:
            now = time.monotonic()
            slot = max(now, self._next, self._paused_until)
            self._next = slot + self.interval  # reserved before sleeping, so no lock is needed
            if slot > now:
                await asyncio.sleep(slot - now)
            if time.monotonic() >= self._paused_until:
                return  # otherwise a pause began while we slept: queue again

    def succeeded(self) -> None:
        self._pauses = 0

    def throttled(self, sent_at: float) -> None:
        """Pause everyone, or raise if pausing hasn't helped."""
        if sent_at <= self._pause_began:
            return  # sent before the current pause, so it says nothing new
        if self._pauses >= self.max_pauses:
            self._pauses = 0
            raise DhanThrottled("Dhan is refusing requests because its usage limit was reached. "
                                "Progress is saved; try again in about an hour.")
        self._pause_began = time.monotonic()
        self._paused_until = self._pause_began + PAUSES[min(self._pauses, len(PAUSES) - 1)]
        self._pauses += 1


PAUSES = (5, 10, 20, 40, 60)


TOKEN_HELP = ("Generate a new access token at web.dhan.co -> My Profile -> Access DhanHQ APIs, "
              "then update DHAN_ACCESS_TOKEN (.env locally, `heroku config:set` on Heroku). "
              "From then on scripts.refresh_dhan_token keeps it renewed.")


class DhanError(RuntimeError):
    pass


class DhanAuthError(DhanError):
    """The access token is missing, expired or rejected. Retrying won't help."""


class DhanThrottled(DhanError):
    """Dhan's usage limit is exhausted. Stop: more requests risk getting the account blocked."""


# About 4/s of the 5/s allowed. Quotes serve web requests, so they give up sooner.
DATA_LIMIT = RateLimiter(0.25, max_pauses=5)
QUOTE_LIMIT = RateLimiter(1.2, max_pauses=1)


def token_expiry(token: str) -> datetime | None:
    """Expiry from the token's own JWT payload (no network call), or None if unreadable."""
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        return datetime.fromtimestamp(int(payload["exp"]), UTC)
    except (ValueError, KeyError, TypeError):
        return None


def _ist(dt: datetime) -> str:
    return dt.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y %H:%M IST")


class DhanClient:
    def __init__(self, settings: Settings | None = None, http: httpx.AsyncClient | None = None,
                 access_token: str | None = None):
        """access_token: the current (possibly renewed) token; defaults to DHAN_ACCESS_TOKEN."""
        self.s = settings or get_settings()
        token = (access_token or self.s.dhan_access_token).strip()
        if not (self.s.dhan_client_id and token):
            raise DhanAuthError("Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN.")
        self.token_expires_at = token_expiry(token)
        if self.token_expires_at and self.token_expires_at <= datetime.now(UTC):
            raise DhanAuthError(
                f"Dhan access token expired on {_ist(self.token_expires_at)}. {TOKEN_HELP}")
        self.http = http or httpx.AsyncClient(
            base_url=self.s.dhan_base_url,
            timeout=30,
            headers={
                "access-token": token,
                "client-id": self.s.dhan_client_id,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )

    async def _post(self, path: str, body: dict, limit: RateLimiter) -> dict:
        """POST within the rate limit. Retries throttling, 5xx and network errors."""
        attempt = 1
        while True:
            await limit.wait()
            sent_at = time.monotonic()
            try:
                resp = await self.http.post(path, json=body)
            except httpx.HTTPError as e:
                error = f"Dhan request failed: {type(e).__name__}"
            else:
                code = _error_code(resp)
                if resp.status_code == 401 or "DH-906" in code:
                    raise DhanAuthError(f"Dhan rejected the access token ({code}). {TOKEN_HELP}")
                if resp.status_code < 400:
                    limit.succeeded()
                    try:
                        return resp.json()
                    except ValueError as e:
                        raise DhanError(f"Dhan returned a non-JSON reply for {path}") from e
                if resp.status_code == 429:
                    limit.throttled(sent_at)  # raises once pausing stops helping
                    continue
                error = f"Dhan {resp.status_code} ({code})"
                if resp.status_code < 500:
                    raise DhanError(error)
            if attempt >= MAX_ATTEMPTS:
                raise DhanError(error)
            await asyncio.sleep(attempt)
            attempt += 1

    async def quotes(self, instruments: dict[str, list[str]]) -> dict[str, dict[str, dict]]:
        """Live quotes: {"NSE_EQ": ["3045"], "IDX_I": ["13"]} -> {segment: {id: quote}}.

        Split into requests of 1,000 instruments, about one per second."""
        flat = [(seg, int(i)) for seg, ids in instruments.items() for i in ids]
        out: dict[str, dict[str, dict]] = {}
        for k in range(0, len(flat), QUOTES_PER_REQUEST):
            body: dict[str, list[int]] = {}
            for seg, i in flat[k: k + QUOTES_PER_REQUEST]:
                body.setdefault(seg, []).append(i)
            data = (await self._post("/marketfeed/quote", body, QUOTE_LIMIT)).get("data") or {}
            for seg, quotes in data.items():
                out.setdefault(seg, {}).update(quotes)
        return out

    async def daily(self, security_id: str, segment: str, instrument: str, start: date,
                    end: date) -> pl.DataFrame:
        """Daily candles [start, end) with a naive IST `ts` (date at 00:00)."""
        return _candles(await self._post("/charts/historical", {
            "securityId": str(security_id), "exchangeSegment": segment,
            "instrument": instrument, "expiryCode": 0, "oi": False,
            "fromDate": start.isoformat(), "toDate": end.isoformat()}, DATA_LIMIT))

    async def aclose(self) -> None:
        await self.http.aclose()

    async def intraday(self, security_id: str, interval: int, start: date, end: date,
                       segment: str = "NSE_EQ") -> pl.DataFrame:
        """Fetch intraday candles [start, end], chunked into <=90-day requests."""
        frames: list[pl.DataFrame] = []
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(days=MAX_DAYS_PER_REQUEST - 1), end)
            frames.append(await self._intraday_chunk(security_id, interval, chunk_start,
                                                     chunk_end, segment))
            chunk_start = chunk_end + timedelta(days=1)
        frames = [f for f in frames if f.height]
        return pl.concat(frames) if frames else _empty()

    async def _intraday_chunk(self, security_id: str, interval: int, start: date, end: date,
                              segment: str) -> pl.DataFrame:
        return _candles(await self._post("/charts/intraday", {
            "securityId": str(security_id),
            "exchangeSegment": segment,
            "instrument": "EQUITY",
            "interval": str(interval),
            "oi": False,
            "fromDate": f"{start:%Y-%m-%d} 09:15:00",
            "toDate": f"{end:%Y-%m-%d} 15:30:00",
        }, DATA_LIMIT))


def _candles(body: dict) -> pl.DataFrame:
    try:
        return parse_candles(body)
    except (AttributeError, ValueError, KeyError, TypeError, pl.exceptions.PolarsError) as e:
        raise DhanError(f"Unexpected candle response from Dhan: {type(e).__name__}: {e}") from e


def parse_candles(data: dict) -> pl.DataFrame:
    """Dhan's column arrays -> candle frame with naive IST timestamps.

    Dhan sends epoch seconds as floats (e.g. 1765800000.0) and prices/volume as numbers.
    """
    if not data.get("timestamp"):
        return _empty()
    cols = ("open", "high", "low", "close", "volume")
    n = len(data["timestamp"])
    if any(len(data[c]) != n for c in cols):
        raise ValueError("Dhan returned arrays of different lengths")
    return pl.DataFrame({
        "ts": pl.Series(data["timestamp"], dtype=pl.Float64).round(0).cast(pl.Int64),
        **{c: pl.Series(data[c], dtype=pl.Float64) for c in cols},
    }).with_columns(
        pl.from_epoch("ts", time_unit="s").dt.replace_time_zone("UTC")
        .dt.convert_time_zone("Asia/Kolkata").dt.replace_time_zone(None)
        .dt.cast_time_unit("us")
    )


def _error_code(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return f"HTTP {resp.status_code}"
    if not isinstance(body, dict):
        return f"HTTP {resp.status_code}"
    return f"{body.get('errorCode', '?')}: {body.get('errorMessage', '')}".strip()


def _empty() -> pl.DataFrame:
    return pl.DataFrame(schema={"ts": pl.Datetime("us"), "open": pl.Float64, "high": pl.Float64,
                                "low": pl.Float64, "close": pl.Float64, "volume": pl.Float64})
