"""Candle storage as Parquet: local folder in dev, Cloudflare R2 (S3 API) in production.

Heroku dyno disks are ephemeral and Neon's free plan is ~0.5 GB, so candles live in object
storage (one file per symbol per interval) and only app data goes in Postgres.
Configure R2 with CANDLE_STORE=s3://<bucket>/candles, R2_ACCOUNT_ID (or S3_ENDPOINT_URL),
AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY. Check it with: python -m scripts.check_storage

Schema: ts (naive IST datetime), open, high, low, close, volume.
"""

import io

import fsspec
import polars as pl

from app.config import Settings, get_settings

CANDLE_SCHEMA = {
    "ts": pl.Datetime("us"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
}


def make_s3_filesystem(s: Settings):
    """s3fs filesystem configured for Cloudflare R2 (works with any S3-compatible store)."""
    client_kwargs = {"region_name": s.s3_region or "auto"}
    if s.storage_endpoint:
        client_kwargs["endpoint_url"] = s.storage_endpoint
    return fsspec.filesystem(
        "s3",
        key=s.aws_access_key_id or None,
        secret=s.aws_secret_access_key or None,
        client_kwargs=client_kwargs,
        # Only send/verify checksums when the API requires them (R2-compatible with new botocore).
        config_kwargs={"request_checksum_calculation": "when_required",
                       "response_checksum_validation": "when_required"},
        # The nightly sync runs in a different dyno and rewrites files. Cached listings/sizes
        # in the web dyno would then be stale (missing symbols or truncated reads), so always
        # ask the bucket.
        use_listings_cache=False,
    )


class CandleStore:
    def __init__(self, settings: Settings | None = None):
        s = settings or get_settings()
        self.settings = s
        self.root = s.candle_store.rstrip("/")
        self.remote = self.root.startswith("s3://")
        if self.remote:
            self.fs = make_s3_filesystem(s)
        else:
            self.fs = fsspec.filesystem("file", auto_mkdir=True)

    def describe(self) -> str:
        if not self.remote:
            return f"local folder {self.root}"
        endpoint = self.settings.storage_endpoint or "AWS S3 default endpoint"
        return f"{self.root} via {endpoint}"

    def path(self, symbol: str, interval: int) -> str:
        return f"{self.root}/{interval}m/{symbol.upper()}.parquet"

    def read(self, symbol: str, interval: int = 5) -> pl.DataFrame | None:
        try:
            # One request for the whole (small) file; a file handle would make several.
            return pl.read_parquet(io.BytesIO(self.fs.cat_file(self.path(symbol, interval))))
        except FileNotFoundError:
            return None

    def write(self, symbol: str, interval: int, new: pl.DataFrame) -> int:
        """Merge new candles with existing ones (dedupe on ts). Returns total row count."""
        new = new.select([pl.col(c).cast(t) for c, t in CANDLE_SCHEMA.items()])
        old = self.read(symbol, interval)
        df = new if old is None else pl.concat([old, new])
        df = df.unique(subset="ts", keep="last").sort("ts")
        buf = io.BytesIO()
        df.write_parquet(buf, compression="zstd")
        path = self.path(symbol, interval)
        if not self.remote:
            self.fs.makedirs(path.rsplit("/", 1)[0], exist_ok=True)
        self.fs.pipe_file(path, buf.getvalue())
        return df.height

    def available(self, interval: int = 5) -> list[str]:
        try:
            paths = self.fs.ls(f"{self.root}/{interval}m")
        except FileNotFoundError:
            return []
        return sorted(p.rsplit("/", 1)[-1].removesuffix(".parquet") for p in paths
                      if p.endswith(".parquet"))
