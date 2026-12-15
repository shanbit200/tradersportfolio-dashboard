"""Renew the Dhan access token before it expires.

Schedule it hourly on Heroku Scheduler (each run takes a few seconds):
    python -m scripts.refresh_dhan_token
It renews only when the token has less than --min-hours left (default 6), so it calls Dhan about
once a day. If renewal fails while the token is still alive it warns on Telegram (if configured),
because once the token expires it can't be renewed and a new one must be pasted in by hand.
"""

import argparse
import asyncio
import sys
from datetime import timedelta

from sqlalchemy.exc import SQLAlchemyError

from app.alerts import send_telegram, telegram_configured
from app.db import SessionLocal
from app.dhan import DhanError, _ist
from app.dhan_token import renew, token_status


async def run(min_hours: float, force: bool, quiet_notify: bool) -> int:
    async with SessionLocal() as session:
        try:
            r = await renew(session, min_remaining=timedelta(hours=min_hours), force=force)
        except DhanError as e:  # includes DhanAuthError
            status = await token_status(session)
            print(f"[error] {e}", file=sys.stderr)
            if telegram_configured() and not quiet_notify:
                left = status.get("hours_left")
                when = (f"Token expires in {left} h ({status['expires_at_ist']})."
                        if left is not None and left > 0 else "The token has expired.")
                err = await send_telegram(
                    f"Tradefolio: Dhan token renewal failed. {when}\n{e}\n"
                    "Nightly candle sync stops once the token expires.")
                print(f"[notify] {err or 'warning sent to Telegram'}", file=sys.stderr)
            return 1
    if r["renewed"]:
        print(f"[ok] Dhan token renewed; now valid until {_ist(r['expires_at'])}")
    else:
        when = _ist(r["expires_at"]) if r["expires_at"] else "unknown expiry"
        print(f"[ok] Dhan token still valid until {when} ({r['source']}); no renewal needed")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--min-hours", type=float, default=6,
                    help="renew when fewer hours than this remain (default 6)")
    ap.add_argument("--force", action="store_true", help="renew now regardless of time left")
    ap.add_argument("--no-notify", action="store_true", help="don't send a Telegram warning")
    a = ap.parse_args()
    try:
        code = asyncio.run(run(a.min_hours, a.force, a.no_notify))
    except SQLAlchemyError as e:
        msg = str(e.orig if getattr(e, "orig", None) else e).splitlines()[0]
        print(f"[error] Database error: {msg}. Run `alembic upgrade head` if tables are missing.",
              file=sys.stderr)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
