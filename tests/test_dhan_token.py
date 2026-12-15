from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.db import SessionLocal
from app.dhan import DhanAuthError
from app.dhan_token import current_token, renew, token_status
from app.main import app
from app.models import BrokerToken
from tests.test_dhan import fake_jwt

CLIENT = "1000000001"


def settings(token: str) -> Settings:
    return Settings(_env_file=None, dhan_client_id=CLIENT, dhan_access_token=token)


def dhan(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="https://dhan.test/v2", transport=httpx.MockTransport(handler))


def in_hours(h: float) -> datetime:
    return (datetime.now(UTC) + timedelta(hours=h)).replace(microsecond=0)


async def test_no_renewal_when_plenty_of_time_left():
    calls = []
    async with SessionLocal() as session:
        r = await renew(session, s=settings(fake_jwt(in_hours(20))), http=dhan(calls.append))
    assert r["renewed"] is False and r["source"] == "config" and calls == []


async def test_renews_and_stores_new_token_then_prefers_it():
    old, new = fake_jwt(in_hours(3)), fake_jwt(in_hours(27))
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["headers"] = dict(request.headers)
        return httpx.Response(200, json={"dhanClientId": CLIENT, "accessToken": new,
                                         "expiryTime": "2026-12-17T09:00:00.000"})
    s = settings(old)
    async with SessionLocal() as session:
        r = await renew(session, s=s, http=dhan(handler))
        assert r["renewed"] and r["token"] == new and r["expires_at"] == in_hours(27)
        assert seen["path"] == "/v2/RenewToken"
        assert seen["headers"]["access-token"] == old and seen["headers"]["dhanclientid"] == CLIENT
        row = await session.get(BrokerToken, "dhan")
        assert row.access_token == new
        info = await current_token(session, s)
        assert info.token == new and info.source == "database"
        # The next run renews from the stored token, not the stale config one.
        r2 = await renew(session, s=s, force=True, http=dhan(handler))
        assert seen["headers"]["access-token"] == new and r2["renewed"]


async def test_newer_config_token_wins_over_stored_one():
    async with SessionLocal() as session:
        session.add(BrokerToken(broker="dhan", client_id=CLIENT, access_token=fake_jwt(in_hours(-1)),
                                expires_at=in_hours(-1), source="renewed"))
        await session.commit()
        pasted = fake_jwt(in_hours(23))
        info = await current_token(session, settings(pasted))
        assert info.token == pasted and info.source == "config"


async def test_stored_token_for_other_client_is_ignored():
    async with SessionLocal() as session:
        session.add(BrokerToken(broker="dhan", client_id="999", access_token=fake_jwt(in_hours(30)),
                                expires_at=in_hours(30), source="renewed"))
        await session.commit()
        info = await current_token(session, settings(fake_jwt(in_hours(10))))
        assert info.source == "config"


async def test_expired_token_cannot_be_renewed():
    calls = []
    async with SessionLocal() as session:
        with pytest.raises(DhanAuthError, match="can no longer be renewed"):
            await renew(session, s=settings(fake_jwt(in_hours(-2))), http=dhan(calls.append))
    assert calls == []


async def test_rejected_and_failed_renewals():
    async with SessionLocal() as session:
        s = settings(fake_jwt(in_hours(2)))
        with pytest.raises(DhanAuthError, match="DH-901"):
            await renew(session, s=s, http=dhan(lambda r: httpx.Response(
                401, json={"errorCode": "DH-901", "errorMessage": "invalid"})))
        with pytest.raises(DhanAuthError, match="DH-906"):
            await renew(session, s=s, http=dhan(lambda r: httpx.Response(
                400, json={"errorType": "Order_Error", "errorCode": "DH-906",
                           "errorMessage": "Invalid Token"})))
        with pytest.raises(DhanAuthError, match=r"no recognisable token \(fields: status:str\)"):
            await renew(session, s=s, http=dhan(lambda r: httpx.Response(200, json={"status": "x"})))
        assert await session.get(BrokerToken, "dhan") is None


@pytest.mark.parametrize("make_response", [
    lambda t: httpx.Response(200, json={"data": {"token": t, "expiry": "soon"}}),
    lambda t: httpx.Response(200, json={"status": "success", "result": [{"jwt": t}]}),
    lambda t: httpx.Response(200, text=t),
    lambda t: httpx.Response(200, json=t),
], ids=["nested", "unknown-key", "plain-text", "json-string"])
async def test_new_token_is_never_dropped_whatever_the_response_shape(make_response):
    new = fake_jwt(in_hours(24))
    async with SessionLocal() as session:
        r = await renew(session, s=settings(fake_jwt(in_hours(1))),
                        http=dhan(lambda req: make_response(new)))
        assert r["renewed"] and r["token"] == new
        assert (await session.get(BrokerToken, "dhan")).access_token == new


async def test_status_endpoint_never_returns_token(monkeypatch):
    token = fake_jwt(in_hours(5))
    monkeypatch.setattr("app.dhan_token.get_settings", lambda: settings(token))
    async with SessionLocal() as session:
        st = await token_status(session)
    assert st["configured"] and 4.9 < st["hours_left"] <= 5 and not st["expired"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        body = (await c.get("/api/dhan/token")).text
    assert token not in body
