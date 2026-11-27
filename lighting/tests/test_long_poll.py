"""长轮询 /state 的契约、版本语义和并发等待测试。"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app, engine, hub


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as c:
        c.post("/reset")
        yield c
    c.post("/reset")


def test_plain_state_keeps_original_body_and_exposes_marker_header(
    client: TestClient,
) -> None:
    response = client.get("/state")

    assert response.status_code == 200
    assert response.json() == engine.snapshot()
    # 原查询的响应体不加入标记字段，避免破坏既有客户端格式。
    assert "marker" not in response.json()
    marker = int(response.headers["X-State-Marker"])
    assert marker == engine.revision
    assert response.headers["ETag"] == f'"state-{marker}"'


def test_marker_long_poll_times_out_with_no_update(client: TestClient) -> None:
    marker = int(client.get("/state").headers["X-State-Marker"])

    started = time.perf_counter()
    response = client.get("/state", params={"marker": marker, "wait_ms": 40})
    elapsed = time.perf_counter() - started

    assert response.status_code == 200
    body = response.json()
    assert body["updated"] is False
    assert body["has_update"] is False
    assert body["marker"] == marker
    assert 0.03 <= elapsed < 1.0
    assert hub.waiter_count == 0


def test_query_aliases_and_seconds_timeout_are_supported(client: TestClient) -> None:
    marker = int(client.get("/state").headers["X-State-Marker"])
    response = client.get("/state", params={"since": marker, "timeout": 0.02})
    assert response.status_code == 200
    assert response.json()["updated"] is False


def test_if_none_match_uses_raw_snapshot_and_304_timeout(client: TestClient) -> None:
    state = client.get("/state")
    etag = state.headers["ETag"]
    marker = int(state.headers["X-State-Marker"])

    timeout = client.get(
        "/state", headers={"If-None-Match": etag}, params={"wait_ms": 20}
    )
    assert timeout.status_code == 304
    assert timeout.content == b""
    assert timeout.headers["ETag"] == etag

    client.post("/scenes", json={"target_level": 17, "duration_ms": 0})
    updated = client.get(
        "/state", headers={"If-None-Match": etag}, params={"wait_ms": 1000}
    )
    assert updated.status_code == 200
    assert "updated" not in updated.json()
    assert updated.json()["actual_level"] == 17.0
    assert int(updated.headers["X-State-Marker"]) > marker


def test_update_returns_latest_snapshot_and_marker(client: TestClient) -> None:
    marker = int(client.get("/state").headers["X-State-Marker"])
    changed = client.post("/scenes", json={"target_level": 42, "duration_ms": 0})
    assert changed.status_code == 200

    response = client.get("/state", params={"version": marker, "wait_ms": 1000})
    assert response.status_code == 200
    body = response.json()

    assert body["updated"] is True
    assert body["actual_level"] == 42.0
    assert body["version"] > marker
    assert body["marker"] == body["version"]
    assert body["state"]["actual_level"] == 42.0
    assert body["snapshot"]["actual_level"] == 42.0
    assert int(response.headers["X-State-Marker"]) == body["version"]


def test_change_then_change_back_is_still_an_update(client: TestClient) -> None:
    marker = int(client.get("/state").headers["X-State-Marker"])
    before = client.get("/state").json()

    client.post("/scenes", json={"target_level": 88, "duration_ms": 0})
    client.post("/scenes", json={"target_level": 0, "duration_ms": 0})

    response = client.get("/state", params={"cursor": marker, "wait_ms": 100})
    body = response.json()

    assert response.status_code == 200
    assert body["updated"] is True
    assert body["revisions_advanced"] == 2
    assert body["skipped_revisions"] == 1
    assert body["state"] == before


def test_no_visible_change_does_not_create_version(client: TestClient) -> None:
    marker = engine.revision
    response = client.post("/advance", json={"delta_ms": 0})
    assert response.status_code == 200
    assert engine.revision == marker

    timed_out = client.get("/state", params={"marker": marker, "wait_ms": 30})
    assert timed_out.json()["updated"] is False


def test_reset_wakes_waiter_even_when_snapshot_is_identical(
    client: TestClient,
) -> None:
    client.post("/reset")
    before = client.get("/state").json()
    marker = int(client.get("/state").headers["X-State-Marker"])

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            wait_task = asyncio.create_task(
                ac.get("/state", params={"marker": marker, "wait_ms": 3000})
            )
            for _ in range(100):
                if hub.waiter_count:
                    break
                await asyncio.sleep(0.01)
            else:  # pragma: no cover - defensive failure path
                raise AssertionError("waiter did not register")

            reset_response = await ac.post("/reset")
            response = await asyncio.wait_for(wait_task, timeout=2.0)

        assert reset_response.status_code == 200
        assert reset_response.json() == before
        body = response.json()
        assert response.status_code == 200
        assert body["updated"] is True
        assert body["version"] > marker
        assert hub.waiter_count == 0

    asyncio.run(scenario())


def test_at_least_64_concurrent_waiters_and_command_completion() -> None:
    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            await ac.post("/reset")
            marker = int((await ac.get("/state")).headers["X-State-Marker"])

            tasks = [
                asyncio.create_task(
                    ac.get("/state", params={"marker": marker, "wait_ms": 5000})
                )
                for _ in range(64)
            ]

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and hub.waiter_count < 64:
                await asyncio.sleep(0.01)
            assert hub.waiter_count == 64

            started = time.perf_counter()
            command = await ac.post(
                "/scenes", json={"target_level": 64, "duration_ms": 0}
            )
            command_elapsed = time.perf_counter() - started
            responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=3.0)

        assert command.status_code == 200
        assert command_elapsed < 1.0
        assert len(responses) == 64
        assert all(r.status_code == 200 for r in responses)
        assert all(r.json()["updated"] is True for r in responses)
        assert {r.json()["actual_level"] for r in responses} == {64.0}
        assert hub.waiter_count == 0

    asyncio.run(scenario())
