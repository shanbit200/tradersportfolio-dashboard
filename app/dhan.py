"""Minimal DhanHQ v2 client for historical candles (data APIs only, no order placement).

Check the current DhanHQ v2 docs for endpoint/field changes and rate limits:
https://dhanhq.co/docs/v2/
- Intraday history: POST /charts/intraday, max ~90 days per request.
- Security IDs come from the scrip master CSV.
"""

import asyncio
import base64
import io
import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import polars as pl

from app.config import Settings, get_settings

MAX_DAYS_PER_REQUEST = 90
REQUEST_GAP_SECONDS = 0.3  # stay well under the data API rate limit


TOKEN_HELP = ("Generate a new access token at web.dhan.co -> My Profile -> Access DhanHQ APIs, "
              "then update DHAN_ACCESS_TOKEN (.env locally, `heroku config:set` on Heroku). "
              "From then on scripts.refresh_dhan_token keeps it renewed.")


class DhanError(RuntimeError):
    pass


class DhanAuthError(DhanError):
    """The access token is missing, expired or rejected. Retrying won't help."""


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

    async def quotes(self, instruments: dict[str, list[str]]) -> dict[str, dict[str, dict]]:
        """Live market quotes: {"NSE_EQ": ["3045"], "IDX_I": ["13"]} -> {segment: {id: quote}}.

        Dhan allows about one quote request per second, so callers should cache."""
        body = {seg: [int(i) for i in ids] for seg, ids in instruments.items() if ids}
        resp = await self.http.post("/marketfeed/quote", json=body)
        self._raise_for(resp)
        return resp.json().get("data") or {}

    async def daily(self, security_id: str, segment: str, instrument: str, start: date,
                    end: date) -> pl.DataFrame:
        """Daily candles [start, end) with a naive IST `ts` (date at 00:00)."""
        resp = await self.http.post("/charts/historical", json={
            "securityId": str(security_id), "exchangeSegment": segment,
            "instrument": instrument, "expiryCode": 0, "oi": False,
            "fromDate": start.isoformat(), "toDate": end.isoformat()})
        self._raise_for(resp)
        try:
            return parse_candles(resp.json())
        except (ValueError, KeyError, TypeError, pl.exceptions.PolarsError) as e:
            raise DhanError(f"Unexpected daily candle response from Dhan: {e}") from e

    @staticmethod
    def _raise_for(resp: httpx.Response) -> None:
        if resp.status_code == 401 or "DH-906" in _error_code(resp):
            raise DhanAuthError(f"Dhan rejected the access token ({_error_code(resp)}). {TOKEN_HELP}")
        if resp.status_code >= 400:
            raise DhanError(f"Dhan {resp.status_code} ({_error_code(resp)})")

    async def aclose(self) -> None:
        await self.http.aclose()

    async def security_ids(self, symbols: list[str]) -> dict[str, str]:
        """Map NSE equity trading symbols to Dhan security IDs."""
        ids = {s: sid for s, sid in self.s.security_id_overrides.items() if s in symbols}
        missing = [s for s in symbols if s not in ids]
        if not missing:
            return ids
        async with httpx.AsyncClient(timeout=60) as plain:
            resp = await plain.get(self.s.dhan_scrip_master_url)
            resp.raise_for_status()
        cols = ["SEM_EXM_EXCH_ID", "SEM_INSTRUMENT_NAME", "SEM_TRADING_SYMBOL",
                "SEM_SMST_SECURITY_ID", "SEM_SERIES"]
        master = pl.read_csv(io.BytesIO(resp.content), columns=cols, infer_schema_length=0)
        rows = master.filter(
            (pl.col("SEM_EXM_EXCH_ID") == "NSE")
            & (pl.col("SEM_INSTRUMENT_NAME") == "EQUITY")
            & (pl.col("SEM_SERIES") == "EQ")
            & pl.col("SEM_TRADING_SYMBOL").is_in(missing)
        )
        ids.update(dict(zip(rows["SEM_TRADING_SYMBOL"], rows["SEM_SMST_SECURITY_ID"])))
        return ids

    async def intraday(self, security_id: str, interval: int, start: date, end: date
                       ) -> pl.DataFrame:
        """Fetch intraday candles [start, end], chunked into <=90-day requests."""
        frames: list[pl.DataFrame] = []
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(days=MAX_DAYS_PER_REQUEST - 1), end)
            frames.append(await self._intraday_chunk(security_id, interval, chunk_start, chunk_end))
            chunk_start = chunk_end + timedelta(days=1)
            await asyncio.sleep(REQUEST_GAP_SECONDS)
        frames = [f for f in frames if f.height]
        return pl.concat(frames) if frames else _empty()

    async def _intraday_chunk(self, security_id: str, interval: int, start: date, end: date
                              ) -> pl.DataFrame:
        body = {
            "securityId": str(security_id),
            "exchangeSegment": "NSE_EQ",
            "instrument": "EQUITY",
            "interval": str(interval),
            "oi": False,
            "fromDate": f"{start:%Y-%m-%d} 09:15:00",
            "toDate": f"{end:%Y-%m-%d} 15:30:00",
        }
        resp = await self.http.post("/charts/intraday", json=body)
        if resp.status_code == 401 or "DH-906" in _error_code(resp):
            raise DhanAuthError(f"Dhan rejected the access token ({_error_code(resp)}). {TOKEN_HELP}")
        if resp.status_code >= 400:
            raise DhanError(f"Dhan {resp.status_code} ({_error_code(resp)}): {resp.text[:300]}")
        try:
            return parse_candles(resp.json())
        except (ValueError, KeyError, TypeError, pl.exceptions.PolarsError) as e:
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
