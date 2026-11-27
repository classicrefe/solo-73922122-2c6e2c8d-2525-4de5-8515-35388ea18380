# 灯光调光演练 API（Lighting Rehearsal API）

排练场单路灯具的虚拟调光台。时钟是**请求驱动的虚拟毫秒时钟**（只随 `POST /advance`
推进，不读墙钟），支持切场景匀速淡变、推子移动扫过实亮时临时接管、交还后以
20 个百分点/秒追赶场景并自动跟随。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs  （根路径 / 会自动跳转到 /docs）
```

### 本地直接运行

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 测试

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest tests/ -q
```

## 规则与状态机

亮度统一为 0~100 的百分数（percentage points）。三种控制状态：

| 状态 | 含义 | 实亮来源 |
| --- | --- | --- |
| `scene` | 跟随场景 | 场景淡变曲线 |
| `fader` | 推子接管 | 推子当前位置（场景在后台继续走） |
| `chase` | 交还后追赶 | 以 **20 pp/s（0.02 pp/ms）** 朝场景移动，追平自动切回 `scene` |

关键规则：

- **切场景**：从**当时的场景亮度**（不是实亮）起，在给定毫秒数内匀速线性淡变到目标亮度；
  `duration_ms=0` 立即到位。接管/追赶中切景只改后台场景曲线，实亮不跳变。
- **推子接管**：仅当推子**发生移动**且移动区间（闭区间）**扫到当前实亮**时才接管；
  推子静止时灯光扫过推子位置不接管；移动但没扫到实亮也不接管。
- **交还**：仅 `fader` 状态可调；实亮保持当前值进入 `chase`，以 20 pp/s 追赶。
- **追平处理**：追赶按场景淡变结束点把推进区间解析切段，段内用解析解求追平时刻；
  一次 `advance` 跨过追平时刻时，剩余时间直接跟随场景，不跳亮、不越过。
  场景移动速度快于追赶速度时差距先拉大，场景保持后仍会追上。
- 追赶中推子再次移动并扫过实亮，可以重新接管。

## 接口

| 方法/路径 | 说明 | 请求体 |
| --- | --- | --- |
| `POST /advance` | 推进虚拟时钟 | `{"delta_ms": 500}` |
| `POST /scenes` | 切场景（匀速淡变） | `{"target_level": 80, "duration_ms": 1000}` |
| `POST /fader/move` | 移动推子 | `{"position": 60}` |
| `POST /fader/release` | 交还控制 | 无 |
| `GET /state` | 查询状态 | 无 |
| `POST /reset` | 复位（调试用） | 无 |
| `GET /docs` | Swagger UI 演示页 | 无 |

`GET /state`（以及所有写接口）返回：

```json
{
  "clock_ms": 1500,
  "scene_level": 50.0,
  "actual_level": 100.0,
  "fader_position": 100.0,
  "control_mode": "fader",
  "scene": {
    "target_level": 20.0,
    "fade_start_ms": 1000,
    "fade_end_ms": 2000,
    "fade_start_level": 80.0
  }
}
```

错误：参数越界返回 `422`；非接管状态调用交还返回 `409`。

## /docs 演示脚本

1. `POST /reset` 复位。
2. `POST /scenes` 切到 `target_level=80, duration_ms=1000`；`POST /advance` 两次
   （250ms、750ms）看到实亮随场景 20 → 50 → 80。
3. `POST /fader/move` 到 `50`：移动路径没扫到实亮 80，仍是 `scene`。
4. 再 `POST /fader/move` 到 `100`：扫过 80，接管，实亮变 100。
5. `POST /scenes` 切到 `20 / 1000ms` 后 `POST /advance` 500ms：实亮锁在 100，
   场景自己走到 50。
6. `POST /fader/release` 交还进入 `chase`；`POST /advance` 250ms，实亮 95。
7. 追赶中 `POST /scenes` 切到 `0 / 0ms`：实亮保持 95 不跳。
8. `POST /advance` 给一个很大的 `delta_ms`（如 5000）：一次跨过追平时刻，
   状态自动回到 `scene` 且实亮为 0，无跳变。
