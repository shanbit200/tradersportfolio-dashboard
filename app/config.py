from functools import lru_cache
from urllib.parse import urlsplit

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./tradefolio.db"

    dhan_client_id: str = ""
    dhan_access_token: str = ""
    dhan_base_url: str = "https://api.dhan.co/v2"
    dhan_scrip_master_url: str = "https://images.dhan.co/api-data/api-scrip-master.csv"
    dhan_security_ids: str = ""  # "SYMBOL:ID,SYMBOL:ID" manual overrides

    # Candle storage: a local folder, or s3://bucket/prefix for Cloudflare R2 (or any S3 API).
    candle_store: str = "./data/candles"
    r2_account_id: str = ""  # sets the R2 endpoint when S3_ENDPOINT_URL is empty
    s3_endpoint_url: str = ""  # e.g. https://<account_id>.r2.cloudflarestorage.com
    s3_region: str = "auto"  # R2 uses "auto"
    aws_access_key_id: str = ""  # R2 API token: Access Key ID
    aws_secret_access_key: str = ""  # R2 API token: Secret Access Key

    universe: str = "ICICIBANK,RELIANCE,INFY,SBIN,TATASTEEL,HCLTECH,MARUTI"
    sync_lookback_days: int = 365

    starting_capital: float = 100_000
    risk_per_trade_pct: float = 0.5
    max_trade_risk: float = 500
    max_open_orders: int = 3
    paper_cost_per_trade: float = 40  # brokerage + taxes estimate per round trip (₹)

    # Optional alert notifications via a Telegram bot (create one with @BotFather)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @property
    def storage_endpoint(self) -> str:
        """S3 API endpoint: scheme + host only. R2's dashboard shows the S3 API URL with the
        bucket appended (…cloudflarestorage.com/<bucket>); that path is dropped here because the
        bucket comes from CANDLE_STORE."""
        if self.s3_endpoint_url:
            parts = urlsplit(self.s3_endpoint_url.strip())
            return f"{parts.scheme}://{parts.netloc}" if parts.netloc else ""
        if self.r2_account_id:
            return f"https://{self.r2_account_id}.r2.cloudflarestorage.com"
        return ""

    @property
    def symbols(self) -> list[str]:
        return [s.strip().upper() for s in self.universe.split(",") if s.strip()]

    @property
    def security_id_overrides(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for pair in self.dhan_security_ids.split(","):
            if ":" in pair:
                sym, sid = pair.split(":", 1)
                out[sym.strip().upper()] = sid.strip()
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()
