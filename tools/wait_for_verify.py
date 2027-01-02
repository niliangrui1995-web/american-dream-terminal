"""本地推送 verify/<sha> 后，匿名等候该提交的 GitHub Actions 检查。"""
from contextlib import closing
import http.client
import json
import re
import ssl
import sys
import time


HOST = "api.github.com"
REPO = "/repos/niliangrui1995-web/american-dream-terminal"
CHECK = "terminal-verify"
INTERVAL = 70
TIMEOUT = 45 * 60
MAX_BODY = 1024 * 1024
PENDING = {"requested", "queued", "pending", "waiting", "in_progress"}
FAILED = {
    "failure": "失败", "cancelled": "已取消", "timed_out": "执行超时",
    "skipped": "已跳过", "neutral": "无通过结论", "stale": "已失效",
    "action_required": "需要人工处理", "startup_failure": "启动失败",
}


class VerifyError(Exception):
    """Only fixed diagnostic text is printed, never server response bodies."""


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise VerifyError("GitHub 响应包含重复字段")
    return obj


def fetch(sha, timeout):
    # Direct HTTPS, with no proxy settings, netrc, cookies or redirect handler.
    path = f"{REPO}/commits/{sha}/check-runs?check_name={CHECK}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "terminal-verify-reader"}
    with closing(http.client.HTTPSConnection(HOST, timeout=timeout)) as connection:
        connection.request("GET", path, headers=headers)
        reply = connection.getresponse()
        if 500 <= reply.status < 600:
            raise OSError("GitHub 暂时不可用")
        if reply.status in (403, 429):
            raise VerifyError("GitHub 拒绝匿名访问或请求额度已用完，请稍后重试")
        if reply.status != 200:
            raise VerifyError(f"GitHub 返回 HTTP {reply.status}，停止检查")
        if reply.getheader("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise VerifyError("GitHub 响应类型异常")
        body = reply.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise VerifyError("GitHub 响应过大")
        try:
            return json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
        except (ValueError, RecursionError) as exc:
            raise VerifyError("GitHub 响应无法解析") from exc


def successful_run(data, sha):
    malformed = VerifyError("GitHub 检查记录不完整或不匹配")
    if not isinstance(data, dict) or not isinstance(data.get("check_runs"), list):
        raise malformed
    runs = data["check_runs"]
    if type(data.get("total_count")) is not int or data["total_count"] != len(runs):
        raise malformed
    ids = set()
    for run in runs:
        if (not isinstance(run, dict) or type(run.get("id")) is not int or
                run["id"] <= 0 or run["id"] in ids or run.get("head_sha") != sha or
                run.get("name") != CHECK or not isinstance(run.get("app"), dict) or
                run["app"].get("slug") != "github-actions" or "conclusion" not in run):
            raise malformed
        ids.add(run["id"])
        status, result = run.get("status"), run["conclusion"]
        if status == "completed":
            if not isinstance(result, str) or (result != "success" and result not in FAILED):
                raise malformed
        elif not isinstance(status, str) or status not in PENDING or result is not None:
            raise malformed
    if not runs:
        return None
    # A previous green run must not hide a newer pending or failed rerun.
    latest = max(runs, key=lambda run: run["id"])
    if latest["status"] != "completed":
        return None
    if latest["conclusion"] != "success":
        raise VerifyError(f"{CHECK} #{latest['id']} " + FAILED[latest["conclusion"]])
    return latest["id"]


def wait_for_verify(sha):
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise VerifyError("请输入完整的 40 位小写提交号")
    deadline = time.monotonic() + TIMEOUT
    failures = 0
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            run = successful_run(fetch(sha, min(15, remaining)), sha)
        except ssl.SSLError as exc:
            raise VerifyError("GitHub TLS 连接验证失败") from exc
        except (OSError, http.client.IncompleteRead) as exc:
            failures += 1
            if failures > 3:
                raise VerifyError("连续四次无法读取 GitHub 检查结果") from exc
            delay = INTERVAL * 2 ** (failures - 1)
        except http.client.HTTPException as exc:
            raise VerifyError("GitHub HTTP 响应异常") from exc
        else:
            if run is not None and time.monotonic() < deadline:
                return run
            failures, delay = 0, INTERVAL
        time.sleep(max(0, min(delay, deadline - time.monotonic())))
    raise VerifyError(f"等待 {CHECK} 超时，未确认通过")


def main(args):
    try:
        run = wait_for_verify(args[0] if len(args) == 1 else "")
    except VerifyError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"{args[0]} 的 {CHECK} #{run} 已通过")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
