"""Daily OHLCV archives with range transfer and integrity verification."""

import concurrent.futures as cf
from datetime import datetime
import hashlib
import json
from pathlib import Path
import random
import re
import shutil
import threading
import time
import zipfile

import requests

BASE = Path(__file__).resolve().parent
SESSION = threading.local()
MIB = 1 << 20
CHUNK = 16 * MIB
EXTRA = BASE / "data/raw/extra"


def sha256(path):
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def fetch_range(url, file, start, end, total):
    if file.exists() and file.stat().st_size == end - start:
        return
    if not hasattr(SESSION, "http"):
        SESSION.http = requests.Session()
    part = file.with_suffix(".part")
    for n in range(7):
        wait = 0
        try:
            with SESSION.http.get(
                url,
                stream=True,
                headers={"Accept-Encoding": "identity", "Range": f"bytes={start}-{end - 1}"},
                timeout=(12, 70),
            ) as res:
                if res.status_code == 429:
                    wait = max(65, int(res.headers.get("Retry-After", "0")))
                if (
                    res.status_code != 206
                    or res.headers.get("Content-Range") != f"bytes {start}-{end - 1}/{total}"
                ):
                    raise ValueError(f"range HTTP {res.status_code} {res.headers.get('Content-Range')}")
                with part.open("wb") as fp:
                    for block in res.iter_content(256 * 1024):
                        fp.write(block)
                if part.stat().st_size != end - start:
                    raise ValueError("short read")
            part.replace(file)
            return
        except (requests.RequestException, OSError, ValueError) as e:
            err = str(e).split("?")[0][:140]
            log("retry", file.name, start, err)
            if n < 6:
                time.sleep(max(wait, 2**n) + random.random())
    raise RuntimeError(f"{file.name} {err}")


def log(*args):
    print(datetime.now().isoformat(timespec="seconds"), *args, flush=True)


def kaggle(name, file):
    url = "https://api.kaggle.com/v1/datasets/download/" + name
    path = EXTRA / (file + ".zip")
    if (
        path.exists()
        and path.with_suffix(".json").exists()
        and sha256(path) == json.loads(path.with_suffix(".json").read_bytes())["sha256"]
    ):
        log("cached", file)
        return
    with requests.get(url, headers={"Range": "bytes=0-1023"}, stream=True, timeout=45) as r:
        r.raise_for_status()
        size = int(r.headers["Content-Range"].split("/")[-1])
        md5 = r.headers["etag"].strip('"')
        if not re.fullmatch("[0-9a-f]{32}", md5):
            raise ValueError("Check Kaggle checksum")
    chunks = EXTRA / (file + "." + md5)
    chunks.mkdir(exist_ok=True)
    with cf.ThreadPoolExecutor(6) as p:
        parts = [chunks / f"{s:010d}.chunk" for s in range(0, size, CHUNK)]
        futures = [
            p.submit(fetch_range, url, part, i * CHUNK, min(size, (i + 1) * CHUNK), size)
            for i, part in enumerate(parts)
        ]
        for f in futures:
            f.result()
    draft = path.with_suffix(".tmp")
    with draft.open("wb") as out:
        for f in parts:
            with f.open("rb") as src:
                shutil.copyfileobj(src, out, 1 << 20)
    with draft.open("rb") as fp:
        assert hashlib.file_digest(fp, "md5").hexdigest() == md5, "Bad Kaggle checksum"
    with zipfile.ZipFile(draft) as z:
        assert z.testzip() is None
    path.with_suffix(".json").write_text(
        json.dumps(dict(url=url, size=size, sha256=sha256(draft)), indent=2)
    )
    draft.replace(path)
    for f in parts:
        f.unlink()
    chunks.rmdir()
    log("validated", file, size)


if __name__ == "__main__":
    EXTRA.mkdir(parents=True, exist_ok=True)
    kaggle("ayushkhaire/all-stock-market-data-daily-updates", "daily")
    kaggle("benjaminpo/finance-dataset-indices", "indices")
