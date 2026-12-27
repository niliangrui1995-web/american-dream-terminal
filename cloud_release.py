"""Run one Dot release from the public main branch. No service or scheduler."""
import argparse
from contextlib import contextmanager
from importlib import metadata
import io
import logging
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile
from zipfile import BadZipFile, ZipFile

REMOTE = "https://github.com/niliangrui1995-web/american-dream-terminal.git"
MAIN = "refs/heads/main"
ACTIVE = "refs/heads/verified"
PREVIOUS = "refs/heads/previous"
SHA = re.compile("[0-9a-f]{40}")
OUTAGE = re.compile(
    r"Could not resolve (?:host|proxy)|Failed to connect|Connection (?:timed out|reset|refused)"
    r"|Network is unreachable|Operation timed out|returned error: 50[0234]", re.I)


class Offline(RuntimeError):
    """Only temporary transport failures permit reuse of a verified commit."""


@contextmanager
def lock(root):
    # Dot is Linux. Closing the descriptor releases the lock even on failure.
    import fcntl
    with (root / ".release.lock").open("a+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("已有发布进程正在运行") from exc
        yield


class Source:
    def __init__(self, root):
        self.path = root / "releases.git"
        # No local repository, credential helpers or tokens are passed to Git.
        self.env = {k: v for k, v in os.environ.items() if k in {
            "PATH", "LANG", "SYSTEMROOT", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
            "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"}}
        self.env.update(LC_ALL="C", HOME=str(self.path), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https")
        if not self.path.exists():
            self.git("init", "--bare", "--template=", str(self.path))

    def git(self, *args, online=False):
        command = ["git", "-c", "credential.helper=", "-c", "http.followRedirects=false",
                   "-c", "fetch.fsckObjects=true", "-c", "core.hooksPath=" + os.devnull]
        if args[0] != "init":
            command.append("--git-dir=" + str(self.path))
        command.extend(args)
        try:
            p = subprocess.run(command, cwd=self.path.parent, env=self.env,
                               capture_output=True, timeout=90)
        except subprocess.TimeoutExpired as exc:
            if online:
                raise Offline("GitHub 连接超时") from exc
            raise
        if p.returncode:
            if online and OUTAGE.search(p.stderr.decode("utf-8", "replace")):
                raise Offline("GitHub 连接暂时不可用")
            raise RuntimeError(f"Git {args[0]} 校验或执行失败，未切换版本")
        return p.stdout

    def selected(self):
        previous = self.git("for-each-ref", "--format=%(objectname)", ACTIVE).decode().strip()
        if previous and not SHA.fullmatch(previous):
            raise ValueError("已验证版本引用无效")
        try:
            headline = self.git("ls-remote", "--exit-code", "--heads", REMOTE, MAIN, online=True)
            sha, ref = headline.decode().strip().split("\t")
            if not SHA.fullmatch(sha) or ref != MAIN:
                raise ValueError("GitHub 主分支响应无效")
            if previous != sha:
                self.git("fetch", "--no-tags", "--no-recurse-submodules", REMOTE, MAIN, online=True)
                actual = self.git("rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
                if actual != sha:
                    raise ValueError("下载期间主分支提交发生变化，请重新运行")
        except Offline as exc:
            if not previous:
                raise
            logging.warning("%s，使用已验证版本 %s", exc, previous)
            sha = previous
        self.git("fsck", "--strict", "--no-dangling", sha)
        if previous and previous != sha:
            self.git("merge-base", "--is-ancestor", previous, sha)
            if self.git("diff", "--name-only", previous, sha, "--", "requirements.txt").strip():
                logging.warning("新版本依赖清单有变动，将核对当前虚拟环境")
        return previous, sha

    def checkout(self, sha, dst):
        # Preserve stable mtimes because screening fingerprints include source timestamps.
        stamp = int(self.git("show", "-s", "--format=%ct", sha))
        data = self.git("archive", "--format=zip", sha)
        with ZipFile(io.BytesIO(data)) as bundle:
            if bundle.comment != sha.encode():
                raise ValueError("源代码归档对应的提交不符")
            for item in bundle.infolist():
                name = PurePosixPath(item.filename)
                if (not name.parts or name.is_absolute() or ".." in name.parts or
                        "\\" in item.filename or ":" in item.filename or
                        stat.S_ISLNK(item.external_attr >> 16) or
                        name.parts[0] in {"data", "publish.key", ".venv", ".git"} or
                        str(name) == "web/company-names.local.json"):
                    raise ValueError("源码包含不安全路径、链接或私有文件")
                if not item.is_dir():
                    file = dst / name
                    file.parent.mkdir(parents=True, exist_ok=True)
                    with file.open("xb") as out:
                        out.write(bundle.read(item))
                    os.utime(file, (stamp, stamp))

    def accept(self, previous, sha):
        if previous:
            self.git("update-ref", PREVIOUS, previous)
        self.git("update-ref", ACTIVE, sha, previous or "0" * 40)


def dependencies(path):
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.partition("#")[0].strip()
        if not line:
            continue
        if not re.fullmatch(r"[\w.-]+==[\w.+-]+", line):
            raise ValueError("仅支持固定版本的 Python 依赖，请先人工核对")
        package, expected = line.split("==")
        try:
            actual = metadata.version(package)
        except metadata.PackageNotFoundError:
            actual = "未安装"
        if actual != expected:
            raise ValueError(f"依赖不匹配，要求 {line}，当前 {actual}，请先更新项目虚拟环境")


def release(root, url, offline=False):
    source = Source(root)
    previous, sha = source.selected()
    logging.info("GitHub main 选用提交 %s", sha)
    with tempfile.TemporaryDirectory(prefix=".candidate-", dir=root) as folder:
        dst = Path(folder)
        source.checkout(sha, dst)
        dependencies(dst / "requirements.txt")
        env = dict(os.environ, DREAM_SOURCE_SHA=sha)

        def run(*args):
            subprocess.run([sys.executable, "-B", "-E", "-s", *args], cwd=dst, env=env, check=True)

        if sha != previous:
            run("-m", "pip", "check")
            run("-m", "unittest", "discover", "-q")
        (dst / "data").symlink_to(root / "data", target_is_directory=True)
        labels = root / "company-names.local.json"
        if labels.is_file():
            (dst / "web" / labels.name).symlink_to(labels)
        run("cloud_once.py", "--url", url, "--key", str(root / "publish.key"),
            "--deploy-site", *(["--offline"] if offline else []))
        if sha != previous:
            source.accept(previous, sha)
    return sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Cloudflare 站点 HTTPS 地址")
    parser.add_argument("--offline", action="store_true", help="不拉取外部行情，仍检查代码并同步网页")
    args = parser.parse_args()
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+/?", args.url):
        parser.error("需要不含凭据、路径和端口的 HTTPS 域名")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    root = Path(__file__).resolve().parent
    try:
        if not (root / "data").is_dir() or not (root / "publish.key").is_file():
            raise ValueError("缺少 Dot 项目根目录的 data/ 或 publish.key")
        with lock(root):
            release(root, args.url, args.offline)
    except (ValueError, OSError, RuntimeError, BadZipFile, subprocess.SubprocessError) as exc:
        logging.error("发布中止。%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
