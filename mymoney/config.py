"""設定：一律由環境變數（或 .env）注入，不寫死路徑與憑證。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    db_path: Path
    broker: str


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    if env_file is not None:
        load_dotenv(env_file, override=False)
    return Settings(
        db_path=Path(os.environ.get("MYMONEY_DB_PATH", "data/mymoney.db")),
        broker=os.environ.get("MYMONEY_BROKER", "mock"),
    )
