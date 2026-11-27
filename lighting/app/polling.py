"""长轮询参数解析与兼容响应构造。

对外推荐的最小契约是：

* ``GET /state``：原快照 JSON，响应头带 ``X-State-Marker`` / ``ETag``；
* ``GET /state?marker=<标记>&wait_ms=<毫秒>``：
  - 有更新：200，兼容信封中同时给出顶层快照字段、``state``/``snapshot``
    嵌套快照以及 ``marker``/``version``/``cursor`` 等标记别名；
  - 超时：200，仅包含 ``updated: false`` 和当前标记。

同时兼容常见的 ``since``/``cursor``/``version``、秒级等待参数和
``If-None-Match``，方便不同监看屏端接入。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

MARKER_HEADER_NAMES = (
    "x-state-marker",
    "x-marker",
    "x-state-token",
    "x-token",
    "x-cursor",
    "x-state-cursor",
    "x-state-version",
    "x-version",
    "x-revision",
    "last-event-id",
)
MARKER_QUERY_NAMES = (
    "marker",
    "state_marker",
    "stateMarker",
    "marker_token",
    "markerToken",
    "token",
    "state_token",
    "stateToken",
    "cursor",
    "version",
    "revision",
    "rev",
    "since",
    "since_version",
    "sinceVersion",
    "after",
    "after_version",
    "afterVersion",
    "last_marker",
    "lastMarker",
    "last_version",
    "lastVersion",
    "last_event_id",
    "lastEventId",
    "etag",
)
WAIT_MS_QUERY_NAMES = (
    "wait_ms",
    "waitMs",
    "timeout_ms",
    "timeoutMs",
    "max_wait_ms",
    "maxWaitMs",
    "wait_timeout_ms",
    "poll_timeout_ms",
    "wait_millis",
    "timeout_millis",
    "long_poll_ms",
)
WAIT_SECONDS_QUERY_NAMES = (
    "wait_seconds",
    "waitSeconds",
    "timeout_seconds",
    "timeoutSeconds",
    "max_wait_seconds",
    "maxWaitSeconds",
    "wait_timeout_seconds",
    "poll_timeout_seconds",
    "wait_s",
    "timeout_s",
)
BARE_WAIT_QUERY_NAMES = (
    "wait",
    "timeout",
    "max_wait",
    "wait_timeout",
    "poll_timeout",
    "long_poll",
)
MAX_WAIT_SECONDS = 600.0


@dataclass(frozen=True)
class Marker:
    revision: int
    supplied: bool
    source: str


def marker_headers(revision: int) -> dict[str, str]:
    marker = str(revision)
    return {
        "Cache-Control": "no-store",
        "ETag": f'"state-{marker}"',
        "X-State-Marker": marker,
        "X-State-Token": marker,
        "X-State-Version": marker,
        "X-Version": marker,
        "X-State-Cursor": marker,
        "Last-Event-ID": marker,
    }


def parse_marker(request: Request, current_revision: int) -> Marker:
    """从 query 或条件请求头解析标记。

    无法识别/未提供时不阻断监看屏：未提供表示从当前版本开始等下一次变化；
    无法识别或来自旧进程的更大版本号则收敛到当前版本。
    """
    for name in MARKER_QUERY_NAMES:
        raw = request.query_params.get(name)
        if raw is not None and raw.strip() != "":
            revision = _parse_revision_token(raw)
            if revision is not None:
                return Marker(min(revision, current_revision), True, f"query:{name}")

    for name in MARKER_HEADER_NAMES:
        raw = request.headers.get(name)
        if raw:
            revision = _parse_revision_token(raw)
            if revision is not None:
                return Marker(min(revision, current_revision), True, f"header:{name}")

    if_none_match = request.headers.get("if-none-match")
    if if_none_match:
        # 允许 If-None-Match: "state-3", W/"state-3", "3" 或多值头。
        for token in if_none_match.split(","):
            revision = _parse_revision_token(token)
            if revision is not None:
                return Marker(min(revision, current_revision), True, "header:if-none-match")

    return Marker(current_revision, False, "current")


def _parse_revision_token(raw: str) -> int | None:
    text = raw.strip()
    if not text or text == "*":
        return None

    # 去掉 ETag 弱标记和引号：W/"state-3"
    text = text.removeprefix("W/").strip().strip('"').strip()
    if text.isdigit():
        return int(text)

    match = re.search(r"(?:state|rev|version|cursor)?[-_:]?(\d+)$", text, flags=re.IGNORECASE)
    if match:
        return int(match.group(1))

    match = re.search(r"\d+", text)
    return int(match.group(0)) if match else None


def parse_wait_seconds(request: Request) -> float | None:
    for name in WAIT_MS_QUERY_NAMES:
        raw = request.query_params.get(name)
        if raw is not None and raw.strip():
            return max(0.0, min(MAX_WAIT_SECONDS, float(raw) / 1000.0))

    for name in WAIT_SECONDS_QUERY_NAMES:
        raw = request.query_params.get(name)
        if raw is not None and raw.strip():
            return max(0.0, min(MAX_WAIT_SECONDS, float(raw)))

    unit = (request.query_params.get("wait_unit") or "").strip().lower()

    # 先在 wait/timeout 等裸参数中寻找数字时长；timeout=1 按秒、wait=250
    # 按毫秒的启发式规则解释。
    for name in BARE_WAIT_QUERY_NAMES:
        raw = request.query_params.get(name)
        if raw is None or not raw.strip():
            continue
        try:
            seconds = _parse_bare_duration(raw, unit)
        except ValueError:
            continue
        return max(0.0, min(MAX_WAIT_SECONDS, seconds))

    # 兼容 ?wait=true 这类布尔写法；若没有同时给 timeout，则使用较短的
    # 默认等待，避免监看请求无限挂住。
    for name in ("wait", "long_poll", "poll"):
        raw = request.query_params.get(name)
        if raw is not None and raw.strip().lower() in {"1", "true", "yes", "on"}:
            return 25.0

    return None


def _parse_bare_duration(raw: str, unit: str) -> float:
    text = raw.strip().lower()
    if unit in {"ms", "millisecond", "milliseconds"} or text.endswith("ms"):
        return float(text.removesuffix("ms")) / 1000.0
    if unit in {"s", "sec", "second", "seconds"} or text.endswith("s"):
        return float(text.removesuffix("s"))

    value = float(text)
    if unit:
        if unit.startswith("m"):
            return value / 1000.0
        return value

    # 裸 wait/timeout 的常见用法是秒；但与本项目 *_ms 风格一致的较大整数
    # （>=100）按毫秒解释，避免 wait=250 被当成 250 秒。
    if "." in text or value < 100:
        return value
    return value / 1000.0


def wants_raw_response(request: Request) -> bool:
    style = (
        request.query_params.get("response")
        or request.query_params.get("format")
        or request.query_params.get("view")
        or ""
    ).strip().lower()
    envelope_flag = request.query_params.get("envelope")
    if envelope_flag is not None and envelope_flag.lower() in {"0", "false", "no"}:
        return True
    return style in {"raw", "snapshot", "state", "flat-exact"}


def timeout_response_style(request: Request, marker_source: str) -> str:
    explicit = (
        request.query_params.get("on_timeout")
        or request.query_params.get("timeout_response")
        or request.query_params.get("timeout_status")
        or ""
    ).strip().lower()
    if explicit in {"204", "no_content", "no-content"}:
        return "204"
    if explicit in {"304", "not_modified", "not-modified"}:
        return "304"
    if explicit in {"json", "200", "updated_false"}:
        return "json"
    # 标准 If-None-Match 条件请求：未修改时遵循 HTTP 304 语义。
    if marker_source == "header:if-none-match":
        return "304"
    return "json"


def raw_state_response(snapshot: dict[str, Any], revision: int) -> JSONResponse:
    return JSONResponse(snapshot, headers=marker_headers(revision))


def updated_response(
    request: Request,
    snapshot: dict[str, Any],
    revision: int,
    after_revision: int,
    marker_source: str,
) -> Response:
    headers = marker_headers(revision)
    if wants_raw_response(request) or marker_source == "header:if-none-match":
        return JSONResponse(snapshot, headers=headers)

    marker = revision
    marker_token = str(revision)
    etag = headers["ETag"]
    body: dict[str, Any] = dict(snapshot)
    body.update(
        {
            "updated": True,
            "changed": True,
            "has_update": True,
            "has_changes": True,
            "update": True,
            "status": "updated",
            "marker": marker,
            "state_marker": marker,
            "new_marker": marker,
            "marker_token": marker_token,
            "token": marker_token,
            "state_token": marker_token,
            "marker_etag": etag,
            "cursor": revision,
            "next_cursor": revision,
            "version": revision,
            "revision": revision,
            "etag": etag,
            "after_version": after_revision,
            "revisions_advanced": max(0, revision - after_revision),
            # 中间版本不需要逐个返回；该字段仅说明跳过了多少个中间版本。
            "skipped_revisions": max(0, revision - after_revision - 1),
            "state": snapshot,
            "snapshot": snapshot,
            "data": snapshot,
        }
    )
    return JSONResponse(body, headers=headers)


def no_update_response(
    request: Request,
    revision: int,
    after_revision: int,
    marker_source: str,
) -> Response:
    headers = marker_headers(revision)
    style = timeout_response_style(request, marker_source)
    if style == "204":
        return Response(status_code=204, headers=headers)
    if style == "304":
        return Response(status_code=304, headers=headers)

    marker = revision
    marker_token = str(revision)
    etag = headers["ETag"]
    return JSONResponse(
        {
            "updated": False,
            "changed": False,
            "has_update": False,
            "has_changes": False,
            "update": False,
            "timeout": True,
            "timed_out": True,
            "status": "no_update",
            "message": "等待期内调光台没有可见更新",
            "marker": marker,
            "state_marker": marker,
            "new_marker": marker,
            "marker_token": marker_token,
            "token": marker_token,
            "state_token": marker_token,
            "marker_etag": etag,
            "cursor": revision,
            "next_cursor": revision,
            "version": revision,
            "revision": revision,
            "etag": etag,
            "after_version": after_revision,
            "state": None,
            "snapshot": None,
            "data": None,
        },
        headers=headers,
    )
