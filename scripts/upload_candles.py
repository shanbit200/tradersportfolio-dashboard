"""Copy candle Parquet files from a local folder into the configured store (e.g. Cloudflare R2).

    python -m scripts.upload_candles                       # from ./data/candles
    python -m scripts.upload_candles --source ./backup --dry-run

Existing remote files are merged, not replaced (duplicate candles are dropped), so it is safe
to run more than once.
"""

import argparse
import sys
from pathlib import Path

import polars as pl

from app.storage import CandleStore


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="./data/candles", help="local folder with <N>m/*.parquet")
    ap.add_argument("--dry-run", action="store_true", help="list what would be uploaded")
    a = ap.parse_args()

    source = Path(a.source)
    store = CandleStore()
    if not store.remote:
        print("CANDLE_STORE is a local folder. Set it to s3://<bucket>/candles to upload to R2.")
        return 1

    files = sorted(source.glob("*m/*.parquet"))
    if not files:
        print(f"No candle files found under {source} (expected {source}/5m/SYMBOL.parquet).")
        return 1

    print(f"{'Would upload' if a.dry_run else 'Uploading'} {len(files)} files to {store.describe()}")
    for f in files:
        interval = int(f.parent.name.removesuffix("m"))
        symbol = f.stem
        df = pl.read_parquet(f)
        if a.dry_run:
            print(f"  {interval}m/{symbol}: {df.height} candles")
            continue
        total = store.write(symbol, interval, df)
        print(f"  {interval}m/{symbol}: {df.height} candles -> {total} stored")
    return 0


if __name__ == "__main__":
    sys.exit(main())
