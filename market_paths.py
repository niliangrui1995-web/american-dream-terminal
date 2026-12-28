"""Paths and file layouts shared by readers, the identity ledger and the desktop."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
WEB = ROOT / "web"
SERVICE = "us-daily-terminal-v1"
FILES = {
    "s": (DATA / "美股日线.parquet", "zero_volume"),
    "i": (DATA / "指数日线.parquet", "review_close"),
}
UPDATES = DATA / "updates"
DB = UPDATES / "daily.sqlite3"
