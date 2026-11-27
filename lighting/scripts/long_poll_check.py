#!/usr/bin/env python3
"""对运行中的 Lighting API 做 64 监看屏长轮询实测。

仅使用 Python 标准库，可在 ``docker compose up --build`` 后直接运行：

    python3 scripts/long_poll_check.py http://127.0.0.1:8000

也可用环境变量调整并发数：

    WATCHERS=128 python3 scripts/long_poll_check.py
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from typing import Any

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "LIGHTING_BASE_URL", "http://127.0.0.1:8000"
)
WATCHERS = int(os.environ.get("WATCHERS", "64"))


def request(method: str, path: str, payload: dict[str, Any] | None = None):
    data = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        BASE + path, data=data, headers=headers, method=method
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        raw = response.read()
        body = json.loads(raw) if raw else {}
        return response.status, dict(response.headers), body


def marker_of(headers: dict[str, str]) -> int:
    # urllib headers are case-insensitive via .get; dict(...) preserves EmailMessage?
    for key, value in headers.items():
        if key.lower() == "x-state-marker":
            return int(value)
    raise RuntimeError(f"missing X-State-Marker header: {headers}")


def wait_one(marker: int, results: list[tuple[int, float, dict[str, Any], str | None]]):
    started = time.perf_counter()
    try:
        status, headers, body = request(
            "GET", f"/state?marker={marker}&wait_ms=20000"
        )
        results.append((status, time.perf_counter() - started, body, None))
    except Exception as exc:  # report in main thread
        results.append((0, time.perf_counter() - started, {}, repr(exc)))


def start_waiters(count: int, marker: int):
    results: list[tuple[int, float, dict[str, Any], str | None]] = []
    threads = [
        threading.Thread(target=wait_one, args=(marker, results), daemon=True)
        for _ in range(count)
    ]
    for thread in threads:
        thread.start()
    return threads, results


def join_all(threads) -> None:
    for thread in threads:
        thread.join(timeout=30)
        if thread.is_alive():
            raise AssertionError("a watcher request did not finish")


def main() -> None:
    request("POST", "/reset")
    _, headers, _ = request("GET", "/state")
    marker = marker_of(headers)

    threads, results = start_waiters(WATCHERS, marker)
    # 真实 HTTP 脚本无法直接读取进程内 waiter_count；给连接和注册留出时间。
    time.sleep(1.0)

    started = time.perf_counter()
    post_status, _, _ = request(
        "POST", "/scenes", {"target_level": 73, "duration_ms": 0}
    )
    post_elapsed = time.perf_counter() - started
    join_all(threads)

    assert post_status == 200
    assert len(results) == WATCHERS, results
    assert all(error is None for *_, error in results), results
    assert {status for status, _, _, _ in results} == {200}
    assert all(body.get("updated") is True for _, _, body, _ in results)
    assert {body.get("actual_level") for _, _, body, _ in results} == {73.0}
    print(
        f"[ok] {WATCHERS} waiters woke; POST /scenes took {post_elapsed:.3f}s; "
        f"max response time {max(elapsed for _, elapsed, _, _ in results):.3f}s"
    )

    _, headers, before = request("GET", "/state")
    marker = marker_of(headers)
    request("POST", "/scenes", {"target_level": 81, "duration_ms": 0})
    request("POST", "/scenes", {"target_level": 73, "duration_ms": 0})
    _, _, changed_back = request(
        "GET", f"/state?marker={marker}&wait_ms=1000"
    )
    assert changed_back["updated"] is True
    assert changed_back["revisions_advanced"] == 2
    assert changed_back["state"] == before
    print("[ok] change then change back is an update and skips intermediate state")

    request("POST", "/reset")
    _, headers, same_before = request("GET", "/state")
    marker = marker_of(headers)
    reset_threads, reset_results = start_waiters(16, marker)
    time.sleep(0.5)
    started = time.perf_counter()
    reset_status, _, reset_body = request("POST", "/reset")
    reset_elapsed = time.perf_counter() - started
    join_all(reset_threads)
    assert reset_status == 200
    assert reset_body == same_before
    assert sum(1 for _, _, body, error in reset_results if error is None and body.get("updated")) == 16
    print(f"[ok] reset woke 16/16 with identical snapshot; POST took {reset_elapsed:.3f}s")

    _, headers, _ = request("GET", "/state")
    marker = marker_of(headers)
    started = time.perf_counter()
    status, _, timeout_body = request(
        "GET", f"/state?marker={marker}&wait_ms=250"
    )
    elapsed = time.perf_counter() - started
    assert status == 200 and timeout_body["updated"] is False
    assert 0.20 < elapsed < 1.0
    print(f"[ok] timeout reports no update after {elapsed:.3f}s")

    print("ALL_LONG_POLL_CHECKS_PASSED")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"LONG_POLL_CHECK_FAILED: {exc}", file=sys.stderr)
        raise
