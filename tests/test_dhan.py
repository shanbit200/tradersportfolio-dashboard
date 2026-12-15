import base64
import json
from datetime import UTC, date, datetime, timedelta

import httpx
import polars as pl
import pytest

from app.config import Settings
from app.dhan import DhanAuthError, DhanClient, DhanError, parse_candles, token_expiry


def fake_jwt(exp: datetime) -> str:
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{part({'alg': 'HS512'})}.{part({'dhanClientId': '1000000001', 'exp': int(exp.timestamp())})}.sig"


def settings(token: str) -> Settings:
    return Settings(_env_file=None, dhan_client_id="1000000001", dhan_access_token=token)


def client_with(token: str, handler) -> DhanClient:
    http = httpx.AsyncClient(base_url="https://dhan.test", transport=httpx.MockTransport(handler))
    return DhanClient(settings(token), http=http)


def test_token_expiry_reads_jwt_payload():
    exp = datetime(2026, 12, 2, 3, 0, tzinfo=UTC)
    assert token_expiry(fake_jwt(exp)) == exp
    assert token_expiry("not-a-jwt") is None
    assert token_expiry("a.%%%.c") is None


def test_expired_token_fails_before_any_request():
    calls = []
    with pytest.raises(DhanAuthError, match="expired on 02 Dec 2026 08:30 IST"):
        client_with(fake_jwt(datetime(2026, 12, 2, 3, 0, tzinfo=UTC)), calls.append)
    assert calls == []


def test_missing_credentials():
    with pytest.raises(DhanAuthError, match="Set DHAN_CLIENT_ID"):
        DhanClient(settings(""))


async def test_401_becomes_auth_error_with_dhan_code():
    def handler(request):
        return httpx.Response(401, json={"errorType": "Invalid_Authentication", "errorCode": "DH-901",
                                         "errorMessage": "Client ID or user generated access token is invalid or expired."})
    c = client_with(fake_jwt(datetime.now(UTC) + timedelta(days=5)), handler)
    with pytest.raises(DhanAuthError, match="DH-901"):
        await c.intraday("1333", 5, date(2026, 12, 1), date(2026, 12, 1))


async def test_other_errors_are_plain_dhan_errors_and_headers_are_sent():
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(400, json={"errorCode": "DH-905", "errorMessage": "Input exception"})
    token = fake_jwt(datetime.now(UTC) + timedelta(days=5))
    c = client_with(token, handler)
    c.http.headers.update({"access-token": token, "client-id": "1000000001"})
    with pytest.raises(DhanError) as info:
        await c.intraday("1333", 5, date(2026, 12, 1), date(2026, 12, 1))
    assert not isinstance(info.value, DhanAuthError) and "DH-905" in str(info.value)
    assert seen["client-id"] == "1000000001"


async def test_intraday_parses_candles_to_ist():
    def handler(request):
        body = json.loads(request.content)
        assert body["exchangeSegment"] == "NSE_EQ" and body["interval"] == "5"
        ts = int(datetime(2026, 12, 1, 3, 45, tzinfo=UTC).timestamp())  # 09:15 IST
        return httpx.Response(200, json={"open": [100], "high": [101], "low": [99], "close": [100.5],
                                         "volume": [1000], "timestamp": [ts]})
    c = client_with(fake_jwt(datetime.now(UTC) + timedelta(days=5)), handler)
    df = await c.intraday("1333", 5, date(2026, 12, 1), date(2026, 12, 1))
    assert df["ts"][0] == datetime(2026, 12, 1, 9, 15) and df["close"][0] == 100.5


def test_parse_candles_accepts_float_timestamps_like_dhan_sends():
    ts = datetime(2026, 12, 15, 3, 45, tzinfo=UTC).timestamp()  # 09:15 IST
    df = parse_candles({"timestamp": [ts, ts + 300.0], "open": [100, 101.5], "high": [102, 102],
                        "low": [99, 101], "close": [101.5, 101.8], "volume": [1200.0, 800]})
    assert df["ts"].to_list() == [datetime(2026, 12, 15, 9, 15), datetime(2026, 12, 15, 9, 20)]
    assert df["open"].dtype == df["volume"].dtype == pl.Float64


async def test_malformed_response_is_a_dhan_error_not_a_crash():
    def handler(request):
        return httpx.Response(200, json={"timestamp": [1.7658e9, 1.7658e9 + 300], "open": [1],
                                         "high": [1], "low": [1], "close": [1], "volume": [1]})
    c = client_with(fake_jwt(datetime.now(UTC) + timedelta(days=5)), handler)
    with pytest.raises(DhanError, match="Unexpected candle response") as info:
        await c.intraday("1333", 5, date(2026, 12, 1), date(2026, 12, 1))
    assert not isinstance(info.value, DhanAuthError)
