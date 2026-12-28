"""Rebuild web/timezones.json from the public timezone-boundary-builder release.

Only maintainers rebuilding the map need ijson and shapely. This standalone
utility never reads browser positions, IP addresses or market data.
"""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

RELEASE = "2026f"
SOURCE = f"https://github.com/evansiroky/timezone-boundary-builder/releases/download/{RELEASE}/timezones.geojson.zip"
SHA256 = ("2d160501c844d382233f30b0cd0db253"
          "3fe17f93a118a3d38959fe73e3ac20c3")
SCALE = 1000
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def ring(points):
    """Signed, delta-coded coordinates. Each character stores five data bits."""
    result = []
    x = y = 0
    for lon, lat in points:
        a, b = round(lon * SCALE), round(lat * SCALE)
        if result and (a, b) == (x, y):
            continue
        for d in (a - x, b - y):
            n = d * 2 if d >= 0 else -d * 2 - 1
            while n >= 32:
                result.append(ALPHABET[32 | (n & 31)])
                n >>= 5
            result.append(ALPHABET[n])
        x, y = a, b
    return "".join(result)


def build(path):
    import ijson
    from shapely.geometry import shape
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != SHA256:
            raise ValueError(f"Expected the official {RELEASE} timezones.geojson.zip")
    zones = {}
    with ZipFile(path) as z, z.open("combined.json") as f:
        for feature in ijson.items(f, "features.item", use_float=True):
            name = feature["properties"]["tzid"]
            if name in zones:
                raise ValueError("Duplicate time zone")
            area = shape(feature["geometry"]).simplify(.001, preserve_topology=True)
            polygons = area.geoms if area.geom_type == "MultiPolygon" else [area]
            parts = []
            for p in polygons:
                box = [round(v * SCALE) for v in p.bounds]
                if box[0] == box[2] or box[1] == box[3]:
                    continue
                parts.append([*box, ring(p.exterior.coords), *(ring(h.coords) for h in p.interiors)])
            if not parts:
                raise ValueError(f"Empty time zone {name}")
            zones[name] = parts
    header = dict(format=1, scale=SCALE, release=RELEASE, source=SOURCE,
                  attribution="Timezone Boundary Builder · © OpenStreetMap contributors",
                  copyright="https://www.openstreetmap.org/copyright",
                  license="https://opendatacommons.org/licenses/odbl/1-0/")
    # One line per zone lets maintainers inspect diffs without reformatting the file.
    return (json.dumps(header, ensure_ascii=False)[:-1] + ', "zones":{\n' +
            ",\n".join(json.dumps(name) + ":" + json.dumps(zones[name], separators=(",", ":"))
                        for name in sorted(zones)) + "\n}}\n")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help=SOURCE)
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "web/timezones.json")
    args = parser.parse_args()
    args.out.write_text(build(args.archive), encoding="utf-8", newline="\n")
