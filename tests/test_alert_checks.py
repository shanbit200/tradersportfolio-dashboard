import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.alerts import check_alerts, find_signals, resample
from app.config import get_settings
from app.db import SessionLocal
from app.main import app
from app.models import AlertEvent, AlertRule
from app.storage import CandleStore
from scripts.seed_sample_candles import synthetic

SYMBOL = "ALERTTEST"  # own candle file, so other tests' data can't interfere


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.fixture
def candles():
    df = synthetic(SYMBOL, 30, seed=7)
    CandleStore().write(SYMBOL, 5, df)
    return df


async def add_rule(strategy="orb", timeframe="5m", created=None, enabled=True) -> int:
    async with SessionLocal() as s:
        rule = AlertRule(strategy=strategy, symbol=SYMBOL, timeframe=timeframe, enabled=enabled,
                         created_at=created or datetime.now(UTC) - timedelta(days=90))
        s.add(rule)
        await s.commit()
        return rule.id


def test_resample_5m_to_15m_aligns_to_market_open():
    df = synthetic(SYMBOL, 1, seed=1)
    out = resample(df, 15)
    first = df.head(3)
    assert out["ts"][0].strftime("%H:%M") == "09:15"
    assert out.row(0, named=True) | {"ts": None} == {
        "ts": None, "open": first["open"][0], "high": first["high"].max(),
        "low": first["low"].min(), "close": first["close"][2], "volume": first["volume"].sum()}
    assert out.height == df.height // 3


def test_find_signals_ignores_candles_before_since(candles):
    all_signals = find_signals(candles, "orb", datetime(2000, 1, 1))
    assert all_signals, "synthetic data should produce some ORB signals"
    cutoff = all_signals[len(all_signals) // 2].ts
    later = find_signals(candles, "orb", cutoff)
    assert later and all(s.ts >= cutoff for s in later)
    assert len(later) < len(all_signals)


async def test_check_records_new_signals_once(candles):
    rule_id = await add_rule()
    async with client() as c:
        first = (await c.post("/api/alerts/check")).json()
        assert first["rules_checked"] == 1 and first["new_events"] > 0
        assert (first["notified"], first["notify_error"]) == (0, None)  # Telegram not configured

        again = (await c.post("/api/alerts/check")).json()
        assert again["new_events"] == 0  # deduplicated

        ev = (await c.get("/api/alerts/events")).json()
        assert ev["unread"] == first["new_events"] == len(ev["events"])
        assert ev["events"][0]["strategy_name"] == "Opening Range Breakout"
        times = [e["signal_time_ist"] for e in ev["events"]]
        assert times == sorted(times, reverse=True)

        rule = next(r for r in (await c.get("/api/alerts")).json() if r["id"] == rule_id)
        assert rule["events"] == first["new_events"] and rule["last_note"] == "No new signals"

        assert (await c.post("/api/alerts/events/read")).json() == {"unread": 0}
        assert (await c.get("/api/alerts/events")).json()["unread"] == 0

        assert (await c.delete(f"/api/alerts/{rule_id}")).status_code == 204
        assert (await c.get("/api/alerts/events")).json()["events"] == []


async def test_new_rules_only_see_future_candles_and_disabled_rules_are_skipped(candles):
    await add_rule(created=datetime.now(UTC))  # created now: synthetic candles are all older
    await add_rule(strategy="ema_crossover", enabled=False)
    async with client() as c:
        r = (await c.post("/api/alerts/check")).json()
    assert (r["rules_checked"], r["new_events"]) == (1, 0)


async def test_15m_is_built_from_5m_and_missing_1m_is_reported(candles):
    r15 = await add_rule(timeframe="15m")
    r1 = await add_rule(timeframe="1m")
    async with client() as c:
        await c.post("/api/alerts/check")
        rules = {r["id"]: r for r in (await c.get("/api/alerts")).json()}
    assert rules[r15]["last_candle_ist"] is not None
    assert "No 1m candles stored" in rules[r1]["last_note"]


async def test_telegram_notification(candles, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "telegram_bot_token", "TEST-TOKEN")
    monkeypatch.setattr(settings, "telegram_chat_id", "42")
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    await add_rule()
    async with SessionLocal() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        r = await check_alerts(s, http=http)
        assert r["new_events"] > 0 and r["notified"] == r["new_events"] and r["notify_error"] is None
        notified = (await s.scalars(select(AlertEvent.notified))).all()
        assert all(notified)
    path, body = sent[0]
    assert path == "/botTEST-TOKEN/sendMessage" and body["chat_id"] == "42"
    assert "Opening Range Breakout" in body["text"] and SYMBOL in body["text"]


async def test_telegram_failure_is_reported_without_leaking_token(candles, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "telegram_bot_token", "SECRET-TOKEN")
    monkeypatch.setattr(settings, "telegram_chat_id", "42")
    transport = httpx.MockTransport(lambda req: httpx.Response(401, json={"ok": False}))
    await add_rule()
    async with SessionLocal() as s, httpx.AsyncClient(transport=transport) as http:
        r = await check_alerts(s, http=http)
    assert r["notified"] == 0 and r["notify_error"] == "Telegram returned 401"
    assert "SECRET" not in r["notify_error"]
