"""Fetch the US daily equity Parquet, using the publisher's SHA-256 manifest."""

from get_daily import BASE, EXTRA, CHUNK, fetch_range, sha256
from concurrent.futures import ThreadPoolExecutor
import json, requests, shutil


def secondary():
    dest = EXTRA / "backup.parquet"
    root = "https://huggingface.co/datasets/defeatbeta/yahoo-finance-data/resolve/main/"
    key = "US/stock_prices.parquet"
    spec = BASE / "data/raw/spec.json"
    if not spec.exists():
        r = requests.get(root + "spec.json", timeout=30)
        r.raise_for_status()
        spec.write_bytes(r.content)
    d = json.loads(spec.read_bytes())
    total = d["footer_index"][key]["file_size"]
    digest = d["hashes"][key]
    if dest.exists() and sha256(dest) == digest:
        return
    url = root + "data/" + key
    pieces = [EXTRA / f"backup_{s}_{digest[:10]}.chunk" for s in range(0, total, CHUNK)]
    with ThreadPoolExecutor(5) as pool:
        tasks = [
            pool.submit(fetch_range, url, file, i * CHUNK, min((i + 1) * CHUNK, total), total)
            for i, file in enumerate(pieces)
        ]
        for f in tasks:
            f.result()
    tmp = dest.with_suffix(".joining")
    with tmp.open("wb") as out:
        for f in pieces:
            with f.open("rb") as src:
                shutil.copyfileobj(src, out, 1 << 20)
    if sha256(tmp) != digest:
        raise ValueError("invalid backup SHA256")
    tmp.replace(dest)
    for f in pieces:
        f.unlink()
    print("Verified", total, digest)


if __name__ == "__main__":
    secondary()
