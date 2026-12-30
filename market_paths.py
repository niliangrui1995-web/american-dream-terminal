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
INSTALL_MARKER = ".installing-dataset.json"


def updates_db(data_dir=None, dbfile=None):
    """An explicit database lets installers pair staged files with target updates."""
    if dbfile is not None:
        return Path(dbfile)
    return DB if data_dir is None else Path(data_dir) / "updates" / "daily.sqlite3"


def require_ready(data_dir):
    if (data_dir / INSTALL_MARKER).exists():
        raise ValueError("基础库切换未完成，请先重新运行原构建或安装命令恢复旧版")
