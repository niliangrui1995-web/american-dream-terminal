"""Windows entry point used by the 美国梦 desktop shortcut."""

import ctypes
from logging.handlers import RotatingFileHandler
import logging
from pathlib import Path
import sys


def main():
    folder = Path(__file__).resolve().parent / "data/updates"
    folder.mkdir(parents=True, exist_ok=True)
    output = RotatingFileHandler(
        folder / "terminal.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    logging.basicConfig(
        handlers=[output], level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    try:
        import terminal

        code = terminal.main(desktop=True)
        if not code:
            return 0
    except Exception:
        logging.exception("终端启动失败")
    if "--no-browser" not in sys.argv:
        ctypes.windll.user32.MessageBoxW(
            None, f"无法启动美股终端。请检查日志\n{folder / 'terminal.log'}", "美国梦", 0x10
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
