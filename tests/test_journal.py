import httpx

from app.db import SessionLocal
from app.journal import current_month_ist
from app.main import app
from app.models import PaperOrder


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def add_trades():
    month = current_month_ist()
    rows = [  # (symbol, exit time, pnl, status)
        ("SBIN", f"{month}-01T10:05:00", 160.0, "CLOSED"),
        ("INFY", f"{month}-02T15:15:00", -120.0, "CLOSED"),
        ("RELIANCE", "2020-01-03T11:00:00", 300.0, "CLOSED"),  # old: only in "all"
        ("TCS", None, None, "PENDING"),  # not a closed trade
    ]
    ids = []
    async with SessionLocal() as s:
        for sym, exit_ts, pnl, status in rows:
            o = PaperOrder(symbol=sym, side="BUY", qty=10, entry=100, stop=99, target=102,
                           status=status, fill_price=100 if pnl else None,
                           exit_price=101 if pnl else None, exit_time_ist=exit_ts, pnl=pnl,
                           exit_reason="TARGET" if pnl else None)
            s.add(o)
            await s.flush()
            ids.append(o.id)
        await s.commit()
    return ids


async def test_trades_and_summary_by_period():
    await add_trades()
    async with client() as c:
        month = (await c.get("/api/journal/trades")).json()
        assert [t["symbol"] for t in month] == ["INFY", "SBIN"]  # newest exit first
        everything = (await c.get("/api/journal/trades", params={"period": "all"})).json()
        assert len(everything) == 3

        s = (await c.get("/api/journal/summary")).json()
        assert (s["trades"], s["wins"], s["win_rate_pct"], s["net_pnl"]) == (2, 1, 50.0, 40.0)
        assert s["adherence_pct"] is None and "Followed plan" in s["review_tags"]
        s_all = (await c.get("/api/journal/summary", params={"period": "all"})).json()
        assert s_all["net_pnl"] == 340.0


async def test_reviews_drive_adherence_and_mistakes():
    sbin, infy, old, pending = await add_trades()
    async with client() as c:
        put = lambda i, r: c.put(f"/api/journal/trades/{i}/review", json={"review": r})
        assert (await put(sbin, "Followed plan")).status_code == 200
        assert (await put(infy, "Early entry")).status_code == 200
        assert (await put(old, "Early entry")).status_code == 200
        assert (await put(infy, "Not a real tag")).status_code == 422
        assert (await put(pending, "Early entry")).status_code == 404  # not closed

        s = (await c.get("/api/journal/summary")).json()
        assert (s["reviewed"], s["followed_plan"], s["adherence_pct"]) == (2, 1, 50.0)
        assert s["mistakes"]["Early entry"] == 1
        assert (await c.get("/api/journal/summary", params={"period": "all"})).json()[
            "mistakes"]["Early entry"] == 2

        assert (await put(infy, None)).json()["review"] is None  # clearing works


async def test_notes_link_to_trades_and_delete():
    sbin, *_ = await add_trades()
    async with client() as c:
        r = await c.post("/api/journal/notes", json={"text": "  Waited for the close  ", "order_id": sbin})
        assert r.status_code == 201 and r.json()["text"] == "Waited for the close"
        assert r.json()["order_id"] == sbin
        assert (await c.post("/api/journal/notes", json={"text": "x", "order_id": 9999})).status_code == 422
        assert (await c.post("/api/journal/notes", json={"text": "   "})).status_code == 422

        notes = (await c.get("/api/journal/notes")).json()
        assert len(notes) == 1
        assert (await c.delete(f"/api/journal/notes/{notes[0]['id']}")).status_code == 204
        assert (await c.get("/api/journal/notes")).json() == []
        assert (await c.delete(f"/api/journal/notes/{notes[0]['id']}")).status_code == 404
