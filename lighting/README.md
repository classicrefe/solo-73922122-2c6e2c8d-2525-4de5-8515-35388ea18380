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
.venv/bin/pip install pytest httpx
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
| `GET /state` | 查询状态；带 `marker` + `wait_ms` 时可长轮询 | 无 / query 参数 |
| `POST /reset` | 复位（调试用，必定唤醒等待） | 无 |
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

## 监看屏长轮询

多台监看屏可以挂在同一个 `GET /state` 请求上等待变化。不带等待参数时，
接口仍立即返回上面的原始快照 JSON，不增加 body 字段；标记放在响应头：

```http
X-State-Marker: 3
ETag: "state-3"
```

推荐流程：

```bash
# 1. 取完整快照，并从响应头记录 X-State-Marker
curl -i http://localhost:8000/state

# 2. 监看屏带上标记和最长等待时间（毫秒）；有变化时立即返回
curl -N 'http://localhost:8000/state?marker=3&wait_ms=25000'

# 3. 在另一个终端执行任意调光指令
curl -X POST http://localhost:8000/scenes \
  -H 'Content-Type: application/json' \
  -d '{"target_level": 80, "duration_ms": 0}'
```

有更新时默认返回 200，body 同时包含顶层快照字段、嵌套的 `state`/`snapshot`
以及新标记：

```json
{
  "updated": true,
  "status": "updated",
  "marker": 4,
  "version": 4,
  "cursor": 4,
  "actual_level": 80.0,
  "control_mode": "scene",
  "state": { "actual_level": 80.0, "control_mode": "scene" }
}
```

等到超时默认返回 200，只报告无更新和当前标记，不附带旧快照：

```json
{
  "updated": false,
  "status": "no_update",
  "timeout": true,
  "marker": 3,
  "version": 3
}
```

也可以试用以下等价写法：

```bash
# since/cursor/version/revision 都可作为标记参数
curl -N 'http://localhost:8000/state?since=3&timeout_seconds=25'

# 裸 timeout/wait 数字默认按秒解释；>=100 的裸整数按毫秒兼容
curl -N 'http://localhost:8000/state?cursor=3&timeout=25'

# 标准 ETag / If-None-Match：更新时返回原快照，超时返回 304
curl -N -H 'If-None-Match: "state-3"' \
  'http://localhost:8000/state?wait_ms=25000'

# query 标记也可加 format=raw；此时超时可用 on_timeout=304 选择 304
curl -N 'http://localhost:8000/state?marker=3&wait_ms=25000&format=raw&on_timeout=304'

# 复位即使前后快照完全相同，也会让所有等待请求得到 updated=true
curl -X POST http://localhost:8000/reset

# 一键实测 64 个并发等待、改了又改回、复位和超时（仅用 Python 标准库）
python3 scripts/long_poll_check.py http://127.0.0.1:8000
```

语义说明：

- 版本只依据 `/state` 可见快照变化递增；`advance`、切景、推子、交还中任一次
  操作使可见快照不同，就会产生新版本。
- A → B → A 这样“改了又改回”会经过两个新版本；监看屏即使跳过 B，也能凭旧
  标记看到最新 A 和更大的版本号。
- `POST /reset` 是显式唤醒信号，无论复位前后快照是否相同都递增版本并唤醒。
- 等待基于进程内 `asyncio.Future` + 线程通知，不使用定时循环读取引擎；超时或
  客户端断开后会从等待集合删除 Future。接口为 async，64 个以上长轮询不会占用
  FastAPI 同步命令所需的工作线程。
- 当前 Compose 使用单个 Uvicorn 进程；多进程/多副本部署时需要把进程内通知中心
  换成 Redis Pub/Sub 等共享消息源。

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
