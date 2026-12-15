import asyncio

import httpx

from app.main import app
from app.storage import CandleStore
from scripts.seed_sample_candles import synthetic


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_health_and_frontend():
    async with client() as c:
        assert (await c.get("/api/health")).json() == {"status": "ok"}
        page = await c.get("/")
        assert page.status_code == 200 and "Tradefolio" in page.text


async def test_backtest_job_end_to_end():
    store = CandleStore()
    for sym in ("ICICIBANK", "SBIN"):
        store.write(sym, 5, synthetic(sym, 20))
    async with client() as c:
        r = await c.post("/api/backtests", json={"strategy": "orb"})
        assert r.status_code == 202
        job_id = r.json()["id"]
        for _ in range(100):
            job = (await c.get(f"/api/backtests/{job_id}")).json()
            if job["status"] in ("done", "failed"):
                break
            await asyncio.sleep(0.05)
        assert job["status"] == "done", job["error"]
        assert job["metrics"]["trades"] == len(job["trades"])
        candles = (await c.get("/api/market/candles", params={"symbol": "SBIN", "limit": 10})).json()
        assert len(candles) == 10 and isinstance(candles[0]["ts"], str)


async def test_paper_orders_enforce_risk_rules():
    async with client() as c:
        good = {"symbol": "sbin", "side": "BUY", "qty": 10, "entry": 805, "stop": 801, "target": 813}
        r = await c.post("/api/paper/orders", json=good)
        assert r.status_code == 201 and r.json()["symbol"] == "SBIN"
        bad = good | {"qty": 1000}
        r = await c.post("/api/paper/orders", json=bad)
        assert r.status_code == 422
        assert len((await c.get("/api/paper/orders")).json()) == 1


async def test_journal_and_alerts():
    async with client() as c:
        assert (await c.post("/api/journal/notes", json={"text": "Followed plan"})).status_code == 201
        assert len((await c.get("/api/journal/notes")).json()) == 1
        a = (await c.post("/api/alerts", json={"strategy": "orb", "symbol": "sbin"})).json()
        toggled = (await c.post(f"/api/alerts/{a['id']}/toggle")).json()
        assert toggled["enabled"] is False


async def test_static_files_are_revalidated():
    async with client() as c:
        r = await c.get("/live.js")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
