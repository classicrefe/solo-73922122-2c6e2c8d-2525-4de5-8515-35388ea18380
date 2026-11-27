"""API 级测试：通过 FastAPI TestClient 验证 HTTP 行为与 /docs 演示页。"""

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as c:
        c.post("/reset")
        yield c
    c.post("/reset")


def test_docs_and_root_redirect(client: TestClient) -> None:
    assert client.get("/docs").status_code == 200
    redir = client.get("/", follow_redirects=False)
    assert redir.status_code in (302, 307)
    assert redir.headers["location"] == "/docs"


def test_full_takeover_and_release_flow(client: TestClient) -> None:
    # 切到 80，淡变 1000ms 并走完
    r = client.post("/scenes", json={"target_level": 80, "duration_ms": 1000})
    assert r.status_code == 200
    r = client.post("/advance", json={"delta_ms": 1000})
    assert r.json()["actual_level"] == 80.0

    # 推子 0->50 没扫到 80，不接管
    r = client.post("/fader/move", json={"position": 50})
    assert r.json()["control_mode"] == "scene"

    # 推子 50->100 扫过 80，接管
    r = client.post("/fader/move", json={"position": 100})
    body = r.json()
    assert body["control_mode"] == "fader"
    assert body["actual_level"] == 100.0

    # 交还后追赶，一次大步进跨过追平
    assert client.post("/fader/release").json()["control_mode"] == "chase"
    body = client.post("/advance", json={"delta_ms": 2000}).json()
    assert body["control_mode"] == "scene"
    assert body["actual_level"] == 80.0


def test_release_conflict_when_not_fader(client: TestClient) -> None:
    assert client.post("/fader/release").status_code == 409


def test_request_validation(client: TestClient) -> None:
    assert client.post("/scenes", json={"target_level": 150, "duration_ms": 100}).status_code == 422
    assert client.post("/advance", json={"delta_ms": -1}).status_code == 422
    assert client.post("/fader/move", json={"position": 101}).status_code == 422


def test_state_endpoint_reflects_engine(client: TestClient) -> None:
    client.post("/scenes", json={"target_level": 30, "duration_ms": 0})
    body = client.get("/state").json()
    assert body["scene_level"] == 30.0
    assert body["actual_level"] == 30.0
    assert body["clock_ms"] == 0
    client.post("/advance", json={"delta_ms": 120})
    assert client.get("/state").json()["clock_ms"] == 120


def test_reset(client: TestClient) -> None:
    client.post("/scenes", json={"target_level": 30, "duration_ms": 0})
    client.post("/advance", json={"delta_ms": 120})
    body = client.post("/reset").json()
    assert body["clock_ms"] == 0
    assert body["actual_level"] == 0.0
    assert body["control_mode"] == "scene"
