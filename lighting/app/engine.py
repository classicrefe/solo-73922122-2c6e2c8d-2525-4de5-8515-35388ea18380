"""调光演练引擎：毫秒时钟 + 场景/推子/追赶三态。

亮度统一用 0~100 的百分数（percentage points）表示。
时钟完全由外部通过 /advance 推进，引擎自身不读取墙钟时间，因此演练可重复、可回放。

控制状态机：
    scene（跟随场景）
      ── 推子移动且扫过当前实亮（仅起点≠终点且实亮落在两位置之间）──> fader
    fader（推子接管，实亮=推子位置，场景亮度仍按自身淡变继续走）
      ── /release ──> chase
    chase（实亮以每秒 20 个百分点追赶场景，追上即回到 scene；追赶中推子扫过实亮可重新接管）

追赶速率：20 pp/s = 0.02 pp/ms。
"""

from __future__ import annotations

from threading import RLock
from typing import Optional

CHASE_SPEED = 20.0  # 每秒 20 个百分点
_EPS = 1e-9


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


def _between(value: float, a: float, b: float) -> bool:
    """value 是否落在闭区间 [min(a,b), max(a,b)] 内。"""
    return min(a, b) - _EPS <= value <= max(a, b) + _EPS


class LightingEngine:
    """单路灯具的虚拟调光台状态。"""

    def __init__(self) -> None:
        self._lock = RLock()
        self._revision: int = 0
        with self._lock:
            self._reset_state_locked()

    @property
    def revision(self) -> int:
        """单调递增的可见状态版本；复位也一定会产生新版本。"""
        with self._lock:
            return self._revision

    # ------------------------------------------------------------------ #
    # 基础状态
    # ------------------------------------------------------------------ #
    def reset(self) -> None:
        with self._lock:
            self._reset_state_locked()
            # 复位是显式信号：即使复位前后的可见快照完全相同，也必须唤醒
            # 所有长轮询等待者。
            self._revision += 1

    def _reset_state_locked(self) -> None:
        self.now_ms: int = 0
        # 当前场景段：[start_ms, end_ms] 内从 start_level 匀速到 target_level
        self.fade_start_ms: int = 0
        self.fade_end_ms: int = 0
        self.fade_start_level: float = 0.0
        self.scene_target: float = 0.0
        # 实亮 / 控制模式 / 推子位置
        self.actual_level: float = 0.0
        self.mode: str = "scene"  # scene | fader | chase
        self.fader_position: float = 0.0

    # ------------------------------------------------------------------ #
    # 场景亮度：分段匀速线性函数
    # ------------------------------------------------------------------ #
    def scene_level_at(self, t_ms: int) -> float:
        if t_ms <= self.fade_start_ms:
            return _clamp(self.fade_start_level)
        if t_ms >= self.fade_end_ms:
            return _clamp(self.scene_target)
        duration = self.fade_end_ms - self.fade_start_ms
        if duration <= 0:
            return _clamp(self.scene_target)
        ratio = (t_ms - self.fade_start_ms) / duration
        return _clamp(self.fade_start_level + ratio * (self.scene_target - self.fade_start_level))

    # ------------------------------------------------------------------ #
    # 时钟推进
    # ------------------------------------------------------------------ #
    def advance(self, delta_ms: int) -> dict:
        """把毫秒时钟向前推进 delta_ms（可为 0），按当前模式推进实亮。"""
        if delta_ms < 0:
            raise ValueError("delta_ms 不能为负")
        with self._lock:
            before = self._snapshot_locked()
            if delta_ms == 0:
                return self._finish_mutation_locked(before)

            end_time = self.now_ms + delta_ms

            if self.mode == "fader":
                # 接管期间实亮始终等于推子位置，场景在后台继续走
                self.now_ms = end_time
                self.actual_level = _clamp(self.fader_position)
                return self._finish_mutation_locked(before)

            # scene / chase 都以场景曲线为基准。追赶时按场景淡变结束点把区间切段，
            # 保证每一小段内场景亮度匀速线性，追平时刻可精确解析。
            cursor = self.now_ms
            while cursor < end_time:
                if self.mode == "scene":
                    self.actual_level = self.scene_level_at(end_time)
                    self.now_ms = end_time
                    break

                # chase：若场景淡变在本区间内结束，先在淡变结束点切段
                seg_end = (
                    min(end_time, self.fade_end_ms)
                    if self.fade_end_ms > cursor
                    else end_time
                )
                cursor = self._advance_chase_segment(cursor, seg_end)
                self.now_ms = cursor
                # 段内追平时模式已切回 scene，下一轮循环即按场景跟随到区间末尾

            self.actual_level = _clamp(self.actual_level)
            return self._finish_mutation_locked(before)

    def _advance_chase_segment(self, t0: int, t1: int) -> int:
        """在 [t0, t1] 内推进追赶；该段内场景亮度匀速线性。

        实亮以固定速率 0.02 pp/ms 朝场景方向移动；若在段内追平，
        剩余时间直接跟随场景（不跳亮、不越过）。返回推进到达的时刻。
        """
        s0 = self.scene_level_at(t0)
        s1 = self.scene_level_at(t1)
        gap0 = self.actual_level - s0
        # 数值噪声归零
        if abs(gap0) <= _EPS:
            self.mode = "scene"
            self.actual_level = s1
            return t1

        chase_distance = CHASE_SPEED * (t1 - t0) / 1000.0
        sign = 1.0 if gap0 < 0 else -1.0  # 实亮低于场景则向上追，反之向下
        # 场景在段内的线性变化：s(t) = s0 + v*(t-t0)
        v = (s1 - s0) / (t1 - t0) if t1 > t0 else 0.0

        # gap(d) = actual(d) - s(d)：实亮以 sign*speed 移动（低于场景向上、高于向下），
        # 场景以 v 变化，故 gap 的导数为 sign*speed - v，求 gap(d)=0 的最小正解
        gap_dot = sign * CHASE_SPEED / 1000.0 - v
        if abs(gap_dot) <= _EPS:
            catch_d: Optional[float] = None
        else:
            d = -gap0 / gap_dot
            catch_d = d if d > _EPS else None

        if catch_d is not None and catch_d <= (t1 - t0) + _EPS:
            # 段内追平：从追平时刻起跟随场景，余下区间按场景曲线走（解析解保证不跳亮）
            self.mode = "scene"
            self.actual_level = self.scene_level_at(t1)
            return t1

        # 段内追不上：实亮朝场景方向走固定距离，不越过场景
        move = min(chase_distance, abs(gap0))
        self.actual_level = self.actual_level + sign * move
        return t1

    # ------------------------------------------------------------------ #
    # 切场景：从“当时的场景亮度”起匀速淡变，绝不以实亮为起点造成跳亮
    # ------------------------------------------------------------------ #
    def start_scene(self, target_level: float, duration_ms: int) -> dict:
        if not 0.0 <= target_level <= 100.0:
            raise ValueError("target_level 必须在 0~100 之间")
        if duration_ms < 0:
            raise ValueError("duration_ms 不能为负")
        with self._lock:
            before = self._snapshot_locked()
            current_scene = self.scene_level_at(self.now_ms)
            self.fade_start_ms = self.now_ms
            self.fade_end_ms = self.now_ms + int(duration_ms)
            self.fade_start_level = current_scene
            self.scene_target = _clamp(target_level)
            # 时长为 0：场景立即到位
            if duration_ms == 0:
                self.fade_start_level = self.scene_target
            # 接管中：场景切景只影响后台场景曲线，实亮仍归推子
            if self.mode == "scene":
                # 0 时长切景要立即跟随到新亮度，不能停在旧值
                self.actual_level = self.scene_level_at(self.now_ms)
            elif self.mode == "chase":
                # 追赶中切景：保持实亮不动，继续朝新场景曲线追赶（不跳亮）
                if abs(self.actual_level - self.scene_level_at(self.now_ms)) <= _EPS:
                    self.mode = "scene"
                    self.actual_level = self.scene_level_at(self.now_ms)
            return self._finish_mutation_locked(before)

    # ------------------------------------------------------------------ #
    # 推子：只有“移动扫过实亮”才接管；灯光扫过静止推子不接管
    # ------------------------------------------------------------------ #
    def move_fader(self, position: float) -> dict:
        if not 0.0 <= position <= 100.0:
            raise ValueError("position 必须在 0~100 之间")
        with self._lock:
            before = self._snapshot_locked()
            old = self.fader_position
            new = _clamp(position)
            self.fader_position = new

            if new != old and self.mode != "fader" and _between(self.actual_level, old, new):
                # 推子移动且实亮落在扫过的区间内 -> 接管
                self.mode = "fader"
                self.actual_level = new
            elif self.mode == "fader":
                # 已接管：实亮始终取推子位置
                self.actual_level = new
            # 其余情况（静止、或移动但没扫到实亮）：实亮与模式均不变
            return self._finish_mutation_locked(before)

    # ------------------------------------------------------------------ #
    # 交还：进入追赶，以 20 pp/s 追场景，追上自动跟随
    # ------------------------------------------------------------------ #
    def release(self) -> dict:
        with self._lock:
            before = self._snapshot_locked()
            if self.mode != "fader":
                raise StateError("当前不是推子接管状态，无需交还")
            scene_now = self.scene_level_at(self.now_ms)
            if abs(self.actual_level - scene_now) <= _EPS:
                # 交还瞬间恰好与场景齐平：直接跟随
                self.mode = "scene"
                self.actual_level = scene_now
            else:
                self.mode = "chase"
            return self._finish_mutation_locked(before)

    # ------------------------------------------------------------------ #
    # 查询与版本
    # ------------------------------------------------------------------ #
    def _snapshot_locked(self) -> dict:
        scene = self.scene_level_at(self.now_ms)
        return {
            "clock_ms": self.now_ms,
            "scene_level": round(scene, 4),
            "actual_level": round(_clamp(self.actual_level), 4),
            "fader_position": round(self.fader_position, 4),
            "control_mode": self.mode,
            "scene": {
                "target_level": round(self.scene_target, 4),
                "fade_start_ms": self.fade_start_ms,
                "fade_end_ms": self.fade_end_ms,
                "fade_start_level": round(self.fade_start_level, 4),
            },
        }

    def _finish_mutation_locked(self, before: dict, *, force: bool = False) -> dict:
        """按 /state 可见字段决定是否产生新版本。

        一次操作从可见状态 A 到 B、再从 B 回到 A 时，两次操作前后的快照都
        不相同，因此都会递增版本；客户端即使跳过 B，也能凭旧标记发现更新。
        """
        after = self._snapshot_locked()
        if force or after != before:
            self._revision += 1
        return after

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()


class StateError(RuntimeError):
    """控制状态不允许该操作。"""
