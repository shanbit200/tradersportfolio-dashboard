import httpx

from app.main import app


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_options_list_implemented_strategies_and_universe():
    async with client() as c:
        o = (await c.get("/api/alerts/options")).json()
    assert {s["key"] for s in o["strategies"]} == {"orb", "ema_crossover", "vwap_pullback"}
    assert o["symbols"] == ["ICICIBANK", "SBIN"]  # UNIVERSE set in conftest
    assert "5m" in o["timeframes"]


async def test_create_toggle_delete_alert():
    async with client() as c:
        r = await c.post("/api/alerts", json={"strategy": "vwap_pullback", "symbol": " sbin ", "timeframe": "15m"})
        assert r.status_code == 201
        a = r.json()
        assert (a["symbol"], a["strategy_name"], a["enabled"]) == ("SBIN", "VWAP Pullback", True)

        assert (await c.post(f"/api/alerts/{a['id']}/toggle")).json()["enabled"] is False
        listed = (await c.get("/api/alerts")).json()
        assert [(x["id"], x["enabled"]) for x in listed] == [(a["id"], False)]

        assert (await c.delete(f"/api/alerts/{a['id']}")).status_code == 204
        assert (await c.get("/api/alerts")).json() == []
        assert (await c.delete(f"/api/alerts/{a['id']}")).status_code == 404
        assert (await c.post(f"/api/alerts/{a['id']}/toggle")).status_code == 404


async def test_alert_validation_and_duplicates():
    async with client() as c:
        bad = await c.post("/api/alerts", json={"strategy": "magic", "symbol": "TCS", "timeframe": "2h"})
        assert bad.status_code == 422
        assert len(bad.json()["detail"]["errors"]) == 3

        body = {"strategy": "orb", "symbol": "ICICIBANK", "timeframe": "5m"}
        assert (await c.post("/api/alerts", json=body)).status_code == 201
        dup = await c.post("/api/alerts", json=body)
        assert dup.status_code == 409 and "already exists" in dup.json()["detail"]
        assert (await c.post("/api/alerts", json=body | {"timeframe": "15m"})).status_code == 201
