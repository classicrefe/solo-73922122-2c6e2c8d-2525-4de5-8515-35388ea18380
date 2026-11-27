"""引擎级行为测试：覆盖淡变、接管、交还追赶的关键规则。"""

import pytest

from app.engine import LightingEngine, StateError


@pytest.fixture()
def eng() -> LightingEngine:
    return LightingEngine()


def test_scene_fade_is_linear_and_holds(eng: LightingEngine) -> None:
    eng.start_scene(target_level=100, duration_ms=1000)
    assert eng.advance(250)["actual_level"] == pytest.approx(25.0)
    assert eng.advance(250)["actual_level"] == pytest.approx(50.0)
    assert eng.advance(500)["actual_level"] == pytest.approx(100.0)
    # 淡变结束后保持
    s = eng.advance(1000)
    assert s["scene_level"] == 100.0
    assert s["actual_level"] == 100.0
    assert s["control_mode"] == "scene"


def test_scene_zero_duration_is_instant(eng: LightingEngine) -> None:
    s = eng.start_scene(target_level=70, duration_ms=0)
    assert s["scene_level"] == 70.0
    assert s["actual_level"] == 70.0


def test_re_cut_scene_starts_from_current_scene_level(eng: LightingEngine) -> None:
    eng.start_scene(100, 1000)
    eng.advance(500)  # 场景到 50
    eng.start_scene(0, 500)  # 从场景亮度 50（不是实亮以外的值）起反向淡变
    eng.advance(250)
    assert eng.snapshot()["scene_level"] == pytest.approx(25.0)
    eng.advance(250)
    assert eng.snapshot()["scene_level"] == pytest.approx(0.0)


def test_fader_move_without_sweep_does_not_take_over(eng: LightingEngine) -> None:
    eng.start_scene(80, 0)  # 场景/实亮立即到 80
    s = eng.move_fader(50)  # 0 -> 50，没扫到 80
    assert s["control_mode"] == "scene"
    assert s["actual_level"] == 80.0
    assert s["fader_position"] == 50.0


def test_fader_sweep_takes_over_and_actual_follows_fader(eng: LightingEngine) -> None:
    eng.start_scene(80, 0)
    eng.move_fader(50)  # 不接管
    s = eng.move_fader(100)  # 50 -> 100，扫过实亮 80，接管
    assert s["control_mode"] == "fader"
    assert s["actual_level"] == 100.0
    # 接管后移动推子，实亮取推子位置
    s = eng.move_fader(30)
    assert s["actual_level"] == 30.0


def test_stationary_fader_never_takes_over_as_light_sweeps_past(eng: LightingEngine) -> None:
    eng.start_scene(100, 0)  # 实亮 100
    eng.move_fader(50)       # 推子停在 50（移动路径 0->50 没扫到 100，不接管）
    eng.start_scene(0, 1000)  # 灯光从 100 往下扫，会经过静止推子 50
    s = eng.advance(600)
    assert s["control_mode"] == "scene"          # 静止推子不接管
    assert s["actual_level"] == pytest.approx(40.0)
    s = eng.advance(400)
    assert s["actual_level"] == 0.0


def test_same_position_move_is_not_a_sweep(eng: LightingEngine) -> None:
    eng.start_scene(0, 0)
    s = eng.move_fader(0)  # 推子没动，即使实亮等于推子位置也不触发接管
    assert s["control_mode"] == "scene"


def test_scene_keeps_running_while_fader_in_control(eng: LightingEngine) -> None:
    eng.start_scene(80, 0)
    eng.move_fader(50)
    eng.move_fader(100)  # 接管，实亮 100
    eng.start_scene(20, 1000)  # 接管中切景：场景从 80 淡到 20，实亮不跳
    s = eng.advance(500)
    assert s["control_mode"] == "fader"
    assert s["actual_level"] == 100.0            # 实亮锁在推子
    assert s["scene_level"] == pytest.approx(50.0)  # 场景继续走
    s = eng.advance(500)
    assert s["scene_level"] == 20.0
    assert s["actual_level"] == 100.0


def test_release_chases_static_scene_at_20pp_per_second(eng: LightingEngine) -> None:
    eng.start_scene(80, 0)
    eng.move_fader(50)
    eng.move_fader(100)  # 接管，实亮 100，场景 80
    s = eng.release()
    assert s["control_mode"] == "chase"
    assert s["actual_level"] == 100.0  # 交还瞬间不跳亮
    s = eng.advance(400)               # 20pp/s * 0.4s = 8
    assert s["actual_level"] == pytest.approx(92.0)
    assert s["control_mode"] == "chase"


def test_chase_catches_and_follows_across_single_advance(eng: LightingEngine) -> None:
    eng.start_scene(80, 0)
    eng.move_fader(50)
    eng.move_fader(100)  # gap = 20，追赶需 1000ms
    eng.release()
    # 一次推进跨过追平时刻（共 1500ms）：追平后接着跟随，不跳亮
    s = eng.advance(1500)
    assert s["control_mode"] == "scene"
    assert s["actual_level"] == 80.0


def test_chase_against_moving_scene_uses_exact_catch_time(eng: LightingEngine) -> None:
    # 场景 0->100 匀速 1000ms（0.1pp/ms），实亮 100 向下追（0.02pp/ms）
    # gap(t) = 100 - 0.12t，追平 t = 833.33ms，此时亮度 83.33
    eng.start_scene(100, 0)
    eng.move_fader(100)  # 0->100 扫过实亮 100（端点），接管
    eng.start_scene(0, 0)
    eng.start_scene(100, 1000)  # 重新让场景从 0 淡到 100
    # 此时实亮 100、模式 fader；交还后向下追赶上升中的场景
    eng.release()
    s = eng.advance(500)
    assert s["control_mode"] == "chase"
    assert s["actual_level"] == pytest.approx(90.0)   # 100 - 0.02*500
    assert s["scene_level"] == pytest.approx(50.0)
    s = eng.advance(500)  # 区间跨过追平时刻 833.33ms
    assert s["control_mode"] == "scene"
    assert s["actual_level"] == pytest.approx(100.0)  # 追上后跟随到淡变终点


def test_scene_switch_during_chase_does_not_jump(eng: LightingEngine) -> None:
    eng.start_scene(80, 0)
    eng.move_fader(50)
    eng.move_fader(100)
    eng.release()
    eng.advance(250)  # 实亮 95，仍在 chase
    s = eng.start_scene(40, 0)  # 追赶中切景，场景立即 40
    assert s["actual_level"] == pytest.approx(95.0)  # 实亮不跳
    assert s["scene_level"] == 40.0
    assert s["control_mode"] == "chase"
    # gap 55，以 20pp/s 需 2750ms 追平
    s = eng.advance(2750)
    assert s["control_mode"] == "scene"
    assert s["actual_level"] == 40.0


def test_fader_sweep_during_chase_retakes_control(eng: LightingEngine) -> None:
    eng.start_scene(80, 0)
    eng.move_fader(50)
    eng.move_fader(100)
    eng.release()
    eng.advance(250)  # 实亮 95，chase 中，推子停在 100
    s = eng.move_fader(90)  # 100 -> 90 扫过实亮 95
    assert s["control_mode"] == "fader"
    assert s["actual_level"] == 90.0


def test_release_when_not_in_fader_mode_raises(eng: LightingEngine) -> None:
    with pytest.raises(StateError):
        eng.release()
    eng.start_scene(80, 0)
    eng.move_fader(50)
    eng.move_fader(100)
    eng.release()
    with pytest.raises(StateError):
        eng.release()  # chase 中再次交还


def test_release_at_equal_level_returns_to_scene_directly(eng: LightingEngine) -> None:
    eng.start_scene(60, 0)
    eng.move_fader(100)   # 接管，实亮 100
    eng.move_fader(60)    # 推子移回 60，与场景齐平
    s = eng.release()
    assert s["control_mode"] == "scene"
    assert s["actual_level"] == 60.0


def test_chase_upward_when_actual_below_scene(eng: LightingEngine) -> None:
    eng.start_scene(80, 0)        # 实亮 80
    eng.move_fader(20)            # 0->20 没扫到 80，不接管
    eng.move_fader(100)           # 接管
    eng.move_fader(20)            # 推子拉到 20，实亮 20，场景仍 80
    eng.release()
    s = eng.advance(500)          # 向上追：20 + 20pp/s*0.5 = 30
    assert s["control_mode"] == "chase"
    assert s["actual_level"] == pytest.approx(30.0)
    s = eng.advance(2500)         # 剩余 gap 50，2500ms 恰好追平
    assert s["control_mode"] == "scene"
    assert s["actual_level"] == 80.0


def test_chase_spanning_fade_boundary(eng: LightingEngine) -> None:
    # 场景 100 在 1000ms 内淡到 0；实亮 100 交还后向下追赶，淡变结束后场景保持 0
    eng.start_scene(100, 0)
    eng.move_fader(100)           # 端点扫过，接管
    eng.start_scene(0, 1000)
    eng.release()
    s = eng.advance(1000)         # 跨过淡变结束点切段
    assert s["scene_level"] == 0.0
    # 段1[0,1000]：gap(t)=100-0.1t-0.02t，t=833.33 追平 -> 之后跟随场景到 0
    assert s["control_mode"] == "scene"
    assert s["actual_level"] == pytest.approx(0.0)


def test_chase_when_scene_outruns_then_holds(eng: LightingEngine) -> None:
    # 场景以 200pp/s 向下淡变（背离实亮、快于追赶 20pp/s），保持后实亮才追上
    eng.start_scene(80, 0)        # 实亮 80
    eng.move_fader(100)           # 接管，实亮 100，场景 80
    eng.start_scene(0, 400)       # 场景 80->0，速度 0.2pp/ms 向下背离
    eng.release()                 # 实亮 100 向下追 0.02pp/ms，差距持续拉大
    s = eng.advance(400)
    assert s["control_mode"] == "chase"   # 淡变结束前追不上
    assert s["scene_level"] == 0.0
    assert s["actual_level"] == pytest.approx(92.0)  # 100 - 0.02*400
    s = eng.advance(4600)         # 场景保持 0，实亮 92 以 20pp/s 追平
    assert s["control_mode"] == "scene"
    assert s["actual_level"] == 0.0


def test_advance_zero_keeps_state(eng: LightingEngine) -> None:
    eng.start_scene(50, 1000)
    before = eng.snapshot()
    after = eng.advance(0)
    assert after == before


def test_validation_rejects_out_of_range(eng: LightingEngine) -> None:
    with pytest.raises(ValueError):
        eng.start_scene(120, 100)
    with pytest.raises(ValueError):
        eng.move_fader(-1)
    with pytest.raises(ValueError):
        eng.advance(-5)
