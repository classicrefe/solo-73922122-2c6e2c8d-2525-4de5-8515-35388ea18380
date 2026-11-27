"""调光演练 API（FastAPI）。

时钟是虚拟毫秒时钟，只随 POST /advance 推进；切场景、移推子、交还等事件
都打在当前时钟时刻上，不自行流逝时间，便于排练时逐步推演和回放。
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from .engine import LightingEngine, StateError

app = FastAPI(
    title="灯光调光演练 API",
    version="1.0.0",
    description=(
        "排练用单路灯具调光演练台：请求驱动的毫秒时钟，支持切场景（匀速淡变）、"
        "推子扫过实亮时接管、交还后以 20 个百分点/秒追赶场景并自动跟随。\n\n"
        "## 推荐演示流程（在本页直接 Try it out）\n"
        "1. `POST /scenes` 切到亮度 80、时长 1000ms，再 `POST /advance` 推进 1000ms，"
        "场景与实亮一起到 80。\n"
        "2. `POST /fader/move` 把推子从 0 移到 50：移动路径没扫到实亮 80，不接管。\n"
        "3. `POST /fader/move` 再移到 100：扫过实亮 80，立即接管，实亮变为 100。\n"
        "4. `POST /advance` 推进 500ms：实亮锁在推子位置，场景继续按自身曲线走。\n"
        "5. `POST /fader/release` 交还：进入 chase，实亮以 20 pp/s 追赶场景。\n"
        "6. 多次 `POST /advance`（可一次给很大的 delta_ms）观察追平后自动回到 scene 跟随，"
        "跨越追平时刻也不会跳亮。\n"
        "7. 追赶中调用 `POST /scenes` 切到新亮度，实亮保持不动、继续追赶新场景。"
    ),
)

engine = LightingEngine()


class AdvanceRequest(BaseModel):
    delta_ms: int = Field(
        ..., ge=0, examples=[500],
        description="向前推进的毫秒数；虚拟时钟只随该接口推进，可为 0。",
    )


class SceneRequest(BaseModel):
    target_level: float = Field(
        ..., ge=0.0, le=100.0, examples=[80.0],
        description="目标场景亮度（0~100 个百分点）。",
    )
    duration_ms: int = Field(
        ..., ge=0, examples=[1000],
        description="淡变时长（毫秒）；从当前场景亮度起匀速淡变，0 表示立即到位。",
    )


class FaderRequest(BaseModel):
    position: float = Field(
        ..., ge=0.0, le=100.0, examples=[60.0],
        description="推子目标位置（0~100 个百分点）。",
    )


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.post("/advance", tags=["时钟"], summary="推进毫秒时钟")
def advance(req: AdvanceRequest) -> dict:
    """推进时钟并按当前控制模式推进实亮，返回推进后的完整状态。"""
    return engine.advance(req.delta_ms)


@app.post("/scenes", tags=["场景"], summary="切换场景（匀速淡变）")
def switch_scene(req: SceneRequest) -> dict:
    """从**当前场景亮度**（不是实亮）起，在 duration_ms 内匀速淡变到目标亮度。

    接管/追赶中切景只改变后台场景曲线，实亮不跳变。
    """
    try:
        return engine.start_scene(req.target_level, req.duration_ms)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/fader/move", tags=["推子"], summary="移动推子（扫过实亮才接管）")
def move_fader(req: FaderRequest) -> dict:
    """把推子移到新位置。

    - 推子发生移动、且当前实亮落在新旧位置之间（含端点）时接管，实亮取推子位置；
    - 推子静止，或移动但没扫到实亮时，灯光照常走场景/追赶，不接管。
    """
    try:
        return engine.move_fader(req.position)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/fader/release", tags=["推子"], summary="交还控制（追赶场景）")
def release_fader() -> dict:
    """交还推子控制权：实亮保持当前值，以 20 个百分点/秒追赶场景，追平即跟随。

    仅在 fader 接管状态下可调用。
    """
    try:
        return engine.release()
    except StateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/state", tags=["查询"], summary="查询当前状态")
def get_state() -> dict:
    """返回场景亮度、实亮、推子位置、控制状态及当前场景淡变参数。"""
    return engine.snapshot()


@app.post("/reset", tags=["调试"], summary="复位演练台")
def reset() -> dict:
    """时钟归零、亮度归零、回到场景跟随状态，便于重新演示。"""
    engine.reset()
    return engine.snapshot()
