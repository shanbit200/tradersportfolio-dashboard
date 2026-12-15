"""CandleStore against a local S3-compatible server (moto), standing in for Cloudflare R2."""

import io
import socket

import boto3
import polars as pl
import pytest
from moto.server import ThreadedMotoServer

from app.config import Settings
from app.storage import CandleStore
from scripts.seed_sample_candles import synthetic

BUCKET = "tradefolio-test"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def s3_endpoint():
    port = free_port()
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    server.start()
    endpoint = f"http://127.0.0.1:{port}"
    boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                 aws_access_key_id="test", aws_secret_access_key="test"
                 ).create_bucket(Bucket=BUCKET)
    yield endpoint
    server.stop()


@pytest.fixture
def settings(s3_endpoint, request):
    # A fresh prefix per test keeps tests independent within the one bucket.
    return isolated(candle_store=f"s3://{BUCKET}/{request.node.name}", s3_endpoint_url=s3_endpoint,
                    aws_access_key_id="test", aws_secret_access_key="test")


def other_process_client(endpoint):
    """A separate S3 client, standing in for the scheduler dyno writing to the bucket."""
    return boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                        aws_access_key_id="test", aws_secret_access_key="test")


def isolated(**kw) -> Settings:
    """Settings that ignore .env and real R2 credentials in the environment."""
    base = {"s3_endpoint_url": "", "r2_account_id": "", "aws_access_key_id": "",
            "aws_secret_access_key": ""}
    return Settings(_env_file=None, **(base | kw))


def test_r2_endpoint_derived_from_account_id():
    s = isolated(r2_account_id="abc123")
    assert s.storage_endpoint == "https://abc123.r2.cloudflarestorage.com"
    assert isolated(r2_account_id="abc", s3_endpoint_url="https://x.eu.r2.cloudflarestorage.com/"
                    ).storage_endpoint == "https://x.eu.r2.cloudflarestorage.com"
    # The dashboard's "S3 API" URL includes the bucket; the path must be dropped.
    assert isolated(s3_endpoint_url="https://abc.r2.cloudflarestorage.com/tradersportfolio"
                    ).storage_endpoint == "https://abc.r2.cloudflarestorage.com"


def test_write_read_merge_and_list(settings):
    store = CandleStore(settings)
    assert store.remote and store.read("SBIN", 5) is None and store.available(5) == []

    df = synthetic("SBIN", 3, seed=1)
    assert store.write("SBIN", 5, df.head(100)) == 100
    assert store.write("SBIN", 5, df.slice(50)) == df.height  # overlap merged, not duplicated
    back = store.read("SBIN", 5)
    assert back.height == df.height and back["ts"].is_sorted()
    assert store.available(5) == ["SBIN"]


def test_sees_files_written_by_another_process(settings, s3_endpoint):
    """Regression: s3fs listing/size caches made the web dyno miss nightly-sync updates."""
    store = CandleStore(settings)
    df = synthetic("INFY", 2, seed=2)
    store.write("INFY", 5, df.head(10))
    assert store.read("INFY", 5).height == 10
    assert store.available(5) == ["INFY"]

    # The "scheduler dyno" rewrites INFY with more candles and adds a new symbol.
    client = other_process_client(s3_endpoint)
    prefix = settings.candle_store.removeprefix(f"s3://{BUCKET}/")
    for symbol, frame in (("INFY", df), ("TCS", df.head(5))):
        buf = io.BytesIO()
        frame.write_parquet(buf)
        client.put_object(Bucket=BUCKET, Key=f"{prefix}/5m/{symbol}.parquet", Body=buf.getvalue())

    assert store.read("INFY", 5).height == df.height  # not a stale/truncated read
    assert store.available(5) == ["INFY", "TCS"]


def test_backtest_job_loader_reads_from_s3(settings, monkeypatch):
    from app import jobs

    store = CandleStore(settings)
    store.write("SBIN", 5, synthetic("SBIN", 15, seed=3))
    monkeypatch.setattr(jobs, "CandleStore", lambda: store)
    result = jobs._load_and_run("orb", 5, ["SBIN"], {})
    assert result["metrics"]["trades"] == len(result["trades"]) > 0


def test_upload_script_copies_local_files(settings, tmp_path, monkeypatch, capsys):
    from scripts import upload_candles

    (tmp_path / "5m").mkdir()
    synthetic("MARUTI", 2, seed=4).write_parquet(tmp_path / "5m" / "MARUTI.parquet")
    store = CandleStore(settings)
    monkeypatch.setattr(upload_candles, "CandleStore", lambda: store)
    monkeypatch.setattr("sys.argv", ["upload_candles", "--source", str(tmp_path)])

    assert upload_candles.main() == 0
    assert store.available(5) == ["MARUTI"]
    assert "5m/MARUTI" in capsys.readouterr().out
    # Safe to re-run: merged, not duplicated.
    upload_candles.main()
    assert store.read("MARUTI", 5).height == pl.read_parquet(tmp_path / "5m" / "MARUTI.parquet").height


def test_check_storage_script(settings, monkeypatch, capsys):
    from scripts import check_storage

    store = CandleStore(settings)
    monkeypatch.setattr(check_storage, "CandleStore", lambda: store)
    monkeypatch.setattr(check_storage, "get_settings", lambda: settings)
    assert check_storage.main() == 0
    out = capsys.readouterr().out
    assert "Write / read / delete: OK" in out

    missing = isolated(candle_store=settings.candle_store)  # no endpoint or keys
    monkeypatch.setattr(check_storage, "get_settings", lambda: missing)
    assert check_storage.main() == 1
    assert "Not ready" in capsys.readouterr().out
