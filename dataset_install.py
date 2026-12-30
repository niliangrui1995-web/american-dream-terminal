"""Recoverable handoff of a checked base generation under both writer locks."""
import hashlib
from pathlib import Path
import shutil

from market_paths import INSTALL_MARKER, require_ready
from screen_data import read_json, save_json

BASE_FILES = ("美股日线.parquet", "指数日线.parquet", "代码覆盖表.csv")
OUTPUTS = {
    *BASE_FILES, "reports/sha256.txt", "ten_year/installed.json", "normalized/secondary_1d.parquet",
    "quarantine/pre_listing.parquet",
    *(f"reports/{name}.csv" for name in (
        "stocks", "indices", "sessions", "identity_exclusions", "sources", "incomplete", "missing",
        "disjoint", "price_check", "index_audit", "index_crosscheck", "index_gaps", "index_non_xnys",
        "index_disagreements", "index_sources")),
}


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _inside(root, name):
    path = root / name
    if (not name or Path(name).is_absolute() or ".." in Path(name).parts
            or not path.parent.resolve().is_relative_to(root.resolve())):
        raise ValueError("基础库恢复清单路径无效")
    return path


def recover(target):
    """Restore only files actually renamed, including a crash just after replace()."""
    marker = target / INSTALL_MARKER
    if not marker.is_file():
        return
    state = read_json(marker)
    if (not isinstance(state, dict) or not isinstance(state.get("files"), dict)
            or not isinstance(state.get("backup"), str)
            or not set(BASE_FILES).issubset(state["files"]) or not state["files"].keys() <= OUTPUTS):
        raise ValueError("基础库恢复清单无效")
    backup = _inside(target, state["backup"])
    if not backup.resolve().is_relative_to(target.resolve()):
        raise ValueError("基础库恢复目录无效")
    for name, (original, candidate) in reversed(state["files"].items()):
        dst = _inside(target, name)
        current = sha(dst) if dst.is_file() else None
        if current == original:
            continue
        if current != candidate:
            raise ValueError(f"{name} 在切换后另有变动，请保留备份人工核对")
        if original is None:
            dst.unlink()
        else:
            old = _inside(backup, name)
            if old.is_symlink() or not old.is_file() or sha(old) != original:
                raise ValueError(f"基础库恢复备份校验失败 {name}")
            # Rollback consumes the backup without requiring more disk space.
            old.replace(dst)
    marker.unlink()


def replace_checked(stage, target, backup):
    """Publish a complete base, retaining the original files on successful install."""
    require_ready(target)
    location = backup.resolve().relative_to(target.resolve()).as_posix()
    if location == ".":
        raise ValueError("基础库备份目录不能与目标目录相同")
    manifest = stage / "reports/sha256.txt"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    digests = {name: sha(stage / name) for name in BASE_FILES}
    # A previously exported ZIP belongs to the old generation. export_daily
    # adds the new archive's digest when the user next exports it.
    with manifest.open("w", encoding="utf8") as out:
        for name, digest in digests.items():
            print(digest, name, file=out)
    changes = {}
    for src in sorted(stage.rglob("*")):
        if not src.is_file():
            continue
        name = src.relative_to(stage).as_posix()
        if src.is_symlink() or name not in OUTPUTS:
            raise ValueError("基础库安装清单存在额外文件 " + name)
        dst, old = _inside(target, name), _inside(backup, name)
        original = None
        if dst.is_file():
            old.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, old)
            original = sha(old)
            if original != sha(dst):
                raise ValueError("备份校验失败 " + name)
        changes[name] = (original, digests.get(name) or sha(src))
    marker = target / INSTALL_MARKER
    save_json(marker, dict(backup=location, files=changes))
    try:
        for name in changes:
            dst = target / name
            dst.parent.mkdir(exist_ok=True, parents=True)
            (stage / name).replace(dst)
        marker.unlink()
    except BaseException:
        recover(target)
        raise
