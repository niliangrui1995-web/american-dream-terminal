"""Build the optional local Chinese search directory from reviewed issuer labels.

The input is private UTF-8 CSV. Each row has symbol, name, exchange, category,
zh and source. Repeat an identity for additional aliases, preferred name first.
Rebuild with python company_names.py after an issuer review. The price feed,
the browser and the terminal server do not require pypinyin.
"""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import re
import unicodedata


ROOT = Path(__file__).resolve().parent
DIRECTORY = ROOT / "data" / "company_names"
OUTPUT = ROOT / "web" / "company-names.local.json"
HAN = re.compile(r"[\u3400-\u9fff]")
IDENTITY = ("name", "exchange", "category")


def initials(name):
    """Phrase-aware initials. Preserve English share classes and digits."""
    from pypinyin import lazy_pinyin, Style

    value = unicodedata.normalize("NFKC", name)
    parts = lazy_pinyin(value, style=Style.FIRST_LETTER, errors="default")
    letters = "".join(parts)
    if HAN.search(letters):
        return ""
    return re.sub("[^a-zA-Z0-9]", "", letters).upper()


def make_directory(items, rows, romanize=initials):
    entries, counts = {}, Counter()
    for row in rows:
        key = "s:" + row["symbol"].strip()
        current = items.get(key)
        if not current or any(current[field] != row[field] for field in IDENTITY):
            counts["stale"] += 1
            continue
        if not row["source"].strip():
            raise ValueError(f"{key} 缺少名称来源")
        name = row["zh"].strip()
        # A blank name only guards an existing built-in label against ticker reuse.
        if name and (not HAN.search(name) or len(name) > 64 or re.search(r'[\x00-\x1f<>�]', name)):
            raise ValueError(f"{key} 中文名格式异常")
        if key not in entries:
            entries[key] = {field: current[field] for field in IDENTITY}
            entries[key]["labels"] = []
        labels = entries[key]["labels"]
        if name and name not in labels:
            labels.append(name)
            counts["aliases"] += 1
            abbreviation = romanize(name)
            if abbreviation and abbreviation not in labels:
                labels.append(abbreviation)
    counts["named"] = sum(bool(r["labels"]) for r in entries.values())
    return {"format": 1, "entries": entries}, counts


def write_directory(path, directory):
    temp = path.with_suffix(".part")
    temp.write_text(json.dumps(directory, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temp.replace(path)


def main():
    from market_snapshot import Snapshot

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, nargs="?", default=DIRECTORY / "approved.csv")
    args = parser.parse_args()
    with args.file.open(encoding="utf-8-sig", newline="") as stream:
        directory, counts = make_directory(Snapshot().items, csv.DictReader(stream))
    if not counts["named"]:
        raise SystemExit("未匹配到已核对的公司名，保留现有词表")
    write_directory(OUTPUT, directory)
    print(f"已生成 {counts['named']} 个代码的 {counts['aliases']} 个中文名称，跳过 {counts['stale']} 条身份不符的记录")


if __name__ == "__main__":
    main()
