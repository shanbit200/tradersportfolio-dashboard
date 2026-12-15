"""Check that candle storage (Cloudflare R2 or a local folder) is configured and writable.

    python -m scripts.check_storage            # locally, using .env
    heroku run python -m scripts.check_storage # on Heroku, using config vars

Writes a tiny test file, reads it back, deletes it, then lists the stored symbols.
Exits with status 1 and a hint if anything fails.
"""

import sys
from datetime import datetime

import polars as pl

from app.config import get_settings
from app.storage import CandleStore

HINTS = {
    PermissionError: "Access denied. Check the R2 API token has 'Object Read & Write' on this bucket "
                     "and that AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY are the token's S3 keys.",
    FileNotFoundError: "Bucket not found. Check the bucket name in CANDLE_STORE and that "
                       "R2_ACCOUNT_ID / S3_ENDPOINT_URL point at the account that owns it.",
}


def mask(value: str) -> str:
    return f"{value[:4]}…{value[-2:]} (set)" if len(value) > 8 else ("(set)" if value else "(missing)")


def main() -> int:
    s = get_settings()
    store = CandleStore()
    print(f"Candle store: {store.describe()}")

    if store.remote:
        print(f"  Access key id: {mask(s.aws_access_key_id)}")
        print(f"  Secret key:    {'(set)' if s.aws_secret_access_key else '(missing)'}")
        print(f"  Region:        {s.s3_region}")
        problems = []
        if not s.storage_endpoint:
            problems.append("No endpoint: set R2_ACCOUNT_ID or S3_ENDPOINT_URL.")
        if not (s.aws_access_key_id and s.aws_secret_access_key):
            problems.append("Missing AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (R2 API token).")
        if s.s3_endpoint_url and s.s3_endpoint_url.strip().rstrip("/") != s.storage_endpoint:
            print(f"  Note: S3_ENDPOINT_URL contains a path; using {s.storage_endpoint}. "
                  "Set it to the account endpoint only (or leave it empty and use R2_ACCOUNT_ID).")
        bucket_path = store.root.removeprefix("s3://")
        if "/" not in bucket_path:
            print("  Note: CANDLE_STORE has no prefix; files go to the bucket root. "
                  "s3://<bucket>/candles is recommended.")
        if problems:
            print("\nNot ready:\n  - " + "\n  - ".join(problems))
            return 1
    else:
        print("  (local mode: set CANDLE_STORE=s3://<bucket>/candles to use R2)")

    test_path = f"{store.root}/_healthcheck/check.parquet"
    probe = pl.DataFrame({"checked_at": [datetime.now().isoformat(timespec="seconds")]})
    try:
        with store.fs.open(test_path, "wb") as f:
            probe.write_parquet(f)
        with store.fs.open(test_path, "rb") as f:
            back = pl.read_parquet(f)
        store.fs.rm(test_path)
        assert back.equals(probe), "read-back mismatch"
    except Exception as e:  # noqa: BLE001 - report any storage failure with a hint
        print(f"\nFAILED: {type(e).__name__}: {e}")
        hint = next((h for cls, h in HINTS.items() if isinstance(e, cls)), None)
        if hint:
            print(f"Hint: {hint}")
        return 1
    print("\nWrite / read / delete: OK")

    for interval in (1, 5, 15):
        symbols = store.available(interval)
        if symbols:
            print(f"  {interval}m candles: {len(symbols)} symbols ({', '.join(symbols[:8])}"
                  f"{', …' if len(symbols) > 8 else ''})")
    if not any(store.available(i) for i in (1, 5, 15)):
        print("  No candles stored yet. Run scripts.sync_candles, or scripts.upload_candles "
              "to copy local candles.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
