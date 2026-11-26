# 轮椅访客引路 + 接驳车登车 API

FastAPI 单服务，包含两部分：

1. **无障碍引路**（原有能力）：提交通道图后保证“至多一台电梯停运仍准时到达”，并逐步 confirm/outage。
2. **接驳车轮椅位与登车确认**（本次新增）：在 `/docs` 登记车辆、下车站顺序和两列轮椅位；维护最多 10 人名单；司机查询已上车名单与“当前可确认的全部访客×车位组合”；确认时一人一位，并做“名单其余人仍可全部就位”的前瞻校验与并发裁决。

- Swagger UI：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 健康检查：<http://localhost:8000/health>

## 启动

### Docker Compose

```bash
docker compose up --build
```

Compose 只启动一个 Uvicorn 进程（内存状态需要单进程；见“限制”）。

### 本地运行

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

测试与场景脚本：

```bash
pip install -r requirements-dev.txt
pytest -q
python scripts/demo_shuttle_scenarios.py                 # 进程内验证两个指定场景
python scripts/demo_shuttle_scenarios.py --base-url http://127.0.0.1:8000
python scripts/demo_scenarios.py                          # 原有引路场景
```

---

## 一、接驳车登车规则

### 登记一辆车

`POST /api/shuttle`（等价 `PUT /api/shuttle`；具名车用 `POST /api/shuttle/vehicles`，
之后用 `/api/shuttle/vehicles/{vehicle_id}/...`）。

| 字段 | 说明 |
| --- | --- |
| `boarding_point` | 上车接驳点 ID，需与引路会话到达的点位一致。 |
| `stops` | 下车站顺序，按车辆沿途停靠先后排列；元素可是字符串或 `{"stop_id"/"name": ...}`。 |
| `columns` | **恰好两列**轮椅位；每列 0–5 位，数组顺序 = **从最里面到靠门口**。列可是车位数组，或 `{"column_id":"A","spaces":[...]}`。 |
| 每个车位 | `space_id`（不填自动 `A1、A2…`）与 `supported_specs`/`specs`/`spec`：该位可固定的一个或多个轮椅规格；也允许直接写规格字符串。 |
| `roster` | 可选：登记时一并写入名单。 |

示例见 [`examples/shuttle-01-vehicle-lookahead.json`](examples/shuttle-01-vehicle-lookahead.json)
与 [`examples/shuttle-02-race-bus.json`](examples/shuttle-02-race-bus.json)。

### 名单（最多 10 人）

- `POST /api/shuttle/roster`：加入/更新访客，可传单个对象、对象数组或 `{"visitors":[...]}`；
  超过 10 人整体拒绝（批量事务，不会写入一半）。`PUT` 整体替换名单并清空已确认车位。
- 每位访客填写：`session_id`（引路会话号，也接受 `guidance_session_id`）、
  `wheelchair_spec`（轮椅规格）、`destination_stop`（下车站，必须在 `stops` 中）。
- 同一 `session_id` 重复提交按更新处理；已登车者的规格/下车站不允许修改（车位已固定）。

### 到站判定（与引路会话联动）

确认登车要求访客**已到该接驳点**。服务端读取引路会话：
`current_point == boarding_point` 即视为到站（正常走完全部路段时会话为 `arrived`）。
引路会话丢失（如服务重启）或现场访客，可用 `POST /api/shuttle/arrive`
body `{"session_id":"..."}` 手工标记到站。名单中的 `arrived` 字段也会给出
`arrival_source = guidance / manual / manual+guidance / none`。

### 就位规则（`app/shuttle_service.py`）

1. **由里向外**：每列从最里面的空位开始，占用位始终是从 index 0 起的连续前缀；
   不能跳过里侧空车位直接固定门口位（`NOT_INNERMOST_EMPTY_SPACE`）。
2. **规格匹配**：访客规格必须在该车位登记的可固定规格集合内
   （`WHEELCHAIR_SPEC_MISMATCH`，匹配做 trim/大小写归一）。
3. **下车顺序**：从里到门，下车站序号只能不增——靠门乘客的下车站必须**早于或同于**
   其内侧相邻乘客（`ALIGHTING_ORDER_CONFLICT`；同站允许）。
4. **前瞻可行性（关键）**：每次确认前，把“所有已确认固定 + 本次拟确认”作为不变量，
   对名单上**其余全部访客**（含尚未到站者）求一次完整合法就位解。不存在则拒绝：
   `409 CONFIRMATION_LEAVES_ROSTER_UNSEATABLE`，并在 `detail.blockers` 中给出
   其余访客及其规格可匹配车位，便于司机改选。
5. 求解器是精确回溯：枚举两列最终人数切分，再按“列内从里到外”逐位分配，
   ≤10 人/≤10 位，规模很小；另有 500 组随机用例与独立全排列 oracle 对拍
   （`tests/test_seating_solver.py`）。

### 司机查询

- `GET /api/shuttle/boarded`：已上车名单（人、车位、列、里外位置、确认时间、序号）。
- `GET /api/shuttle/confirmable`：**当前可以确认的全部“访客×车位”组合**。
  只包含已到站、未上车、当前位可直接确认且通过前瞻保证的组合；每个组合附
  `feasible_completion`（系统给出的剩余名单完整就位方案）。
- `GET /api/shuttle`：以上全部状态 + 名单 + 车位占用 + `revision`。
- `GET /api/shuttle/spaces`：两列车位与占用。

### 确认登车与并发

`POST /api/shuttle/confirm`：

```json
{"session_id": "<引路会话号>", "space_id": "s1"}
```

- 也支持 `guidance_session_id`、`visitor_id`、`combination_id`（`<key>@<space>`）、
  `{"space": {"column": 1, "position_from_inner": 1}}` 等写法；
  不传 `space_id` 且该访客只有一个可确认位时会自动选用，多个时返回 `SPACE_ID_REQUIRED`。
- 可选 `expected_revision`（或 `version`）做乐观版本校验，过期返回
  `409 ROSTER_REVISION_CONFLICT` 与 `current_revision`。
- 每辆车一把 `RLock`，“校验前瞻 + 写入确认”是同一把锁内的原子操作；
  两笔并发确认被串行化，**后执行者一定基于包含先执行者确认的最新名单重新求解**，
  因此“各自单独可行、合在一起无解”的两笔并发确认恰好一笔 `200`、一笔 `409`，
  失败方不留任何写入，已有固定安排保持不变。每次名单/确认变更令 `revision +1`。

错误信封与引路接口一致：`{"detail": {"code": "...", "message": "...", ...}}`。

### 路径兼容别名

主路径是 `/api/shuttle...` 与 `/api/shuttle/vehicles/{id}/...`。另外（不在 `/docs` 展开）
提供常见命名别名：`/api/vehicles[/{id}]/...`、`/api/buses[/{id}]/...`、
`/api/shuttles[/{id}]/...`、`/api/bus/...`、短形式 `/api/shuttle/{id}/...`，
以及 `/api/confirm`、`/api/roster`、`/api/boarded`、`/api/confirmable`、
`/api/driver(/boarded|/confirmable)`、`POST /api/sessions/{session_id}/board` 等。

---

## 二、交付前要求的两个试演

`python scripts/demo_shuttle_scenarios.py` 会自动建引路会话并完整复现，实测输出（节选）：

### 试演 A：规格匹配却占掉后来者唯一车位

车位 `U` 兼容 `alpha/gamma`，`V` 只兼容 `alpha`。已到站的 alpha 访客 P 若进 `U`，
未到站 gamma 访客 L（全车只有 `U` 能固定）将无法就位：

```text
当前可确认组合： [('224540d9', 'V')]      # U 组合已被前瞻排除
-> P -> U : HTTP 409 / CONFIRMATION_LEAVES_ROSTER_UNSEATABLE
   受阻访客 late-gamma（尚未到站=True），仅有的规格匹配车位=['U']
-> P -> V : 200
-> L 未到站确认 U : 409 VISITOR_NOT_ARRIVED
-> /arrive 后 L -> U : 200
```

### 试演 B：两笔并发确认各自可行、车位不同但不能同时接受

`A(alpha)->s1` 与 `B(beta)->s2` 单独都在可确认列表中（补位方案分别为
`C->s2,B->t1` 与 `C->s1,A->t1`）；但两笔同时成立后，gamma 的 C 只剩不兼容的 `t1`。
用 `threading.Barrier(2)` 让两个请求真正同时发出：

```text
A->s1: HTTP 409 — CONFIRMATION_LEAVES_ROSTER_UNSEATABLE（最新 revision=2）
B->s2: HTTP 200 — 确认成功 revision=2
并发后已上车名单： [('be2ff9b4', 's2')]
此前已确认的 steady-bus 安排保持不变： [('34548856', 'L1')]
```

对真实 `uvicorn` HTTP 服务（非 TestClient）运行
`python scripts/demo_shuttle_scenarios.py --base-url http://127.0.0.1:8011`
结果相同；独立的 `/tmp/http_race.py` 也验证了线上端口的两线程并发：恰好一个 200、一个 409。

---

## 三、自测结果

```text
$ pytest -q
27 passed
```

- `tests/test_guidance_api.py`：原有 7 个引路测试全部保持通过（无回归）。
- `tests/test_shuttle_api.py`：登记校验（3 列、每列 >5、缺接驳点、字符串规格列）、
  名单 10 人上限与批量原子性、未知下车站、到站门槛（引路联动 + 手工）、规格不符、
  非最里空位、下车顺序（含同站允许）、重复登车/未知人与位、revision 冲突、
  试演 A 完整断言、试演 B 的 6 组真实双线程并发（每组恰一成一拒）与反向顺序、
  既有固定安排保留、单例/别名路由。
- `tests/test_seating_solver.py`：500 组随机小规模配置与独立全排列 oracle 对拍，
  可解性与返回安排合法性全部一致（开发期另跑过 6000 组零差异）。
- `scripts/demo_shuttle_scenarios.py` 进程内与 `--base-url` 真实 HTTP 均通过。

---

## 四、引路 API（原有能力，保留）

调用 `POST /api/guidance/plan` 提交 `points`（≤40，可省略）、`segments`、
`start_point`、`destination_point`（出口接驳点）、`available_minutes`。
路段字段：`from_point/to_point`（别名 `from/to`）、正整数 `minutes`、
`direction`（`one_way/two_way`，兼容 `forward/both/单向/双向`）、
可选 `elevator_id`（最多 8 台）。

随后：

1. `POST /api/sessions/{session_id}/confirm`：走完当前路段，可带 `edge_uid` 防旧页重提。
2. `POST /api/sessions/{session_id}/outage`：仅首次在未乘过的电梯口可报停运。
3. `GET /api/sessions/{session_id}`：当前位置、下一段、剩余分钟。

规划状态为 `(当前点位, 已乘电梯集合)`；首次选乘某梯前验证排除该梯全部路段后的
最短路仍能放进剩余时间。无解返回 `guaranteed=false`、`reason_code=NO_GUARANTEED_ROUTE`
且不建会话。详见 `app/planner.py` 与 `examples/01..03`。

## 五、目录与实现

```text
app/
  main.py               FastAPI 装配、异常信封
  models.py planner.py service.py   原引路能力（未改逻辑）
  shuttle_service.py    车辆/名单数据、精确就位求解器、Store 锁与全部业务规则
  shuttle_api.py        /api/shuttle 路由、车辆级路由与兼容别名
tests/                  27 个测试（含并发与 oracle 对拍）
scripts/demo_shuttle_scenarios.py   两个指定场景的可重复演示
examples/shuttle-*.json             接驳车登记样例
```

## 六、限制与未完成/未在本环境验证的工作

- 状态保存在单进程内存（引路会话与接驳车均如此），Compose 默认单 Uvicorn worker；
  多 worker/多副本需要外部存储与分布式锁，当前不支持。重启后需重新登记/规划，
  现场访客可用 `/arrive` 补标到站。
- 本沙箱没有 `docker`/`dockerd`，因此**没有实际执行 `docker compose up --build`**；
  已做的等价验证是：`docker-compose.yml` 通过 YAML 解析、Dockerfile 的启动命令
  `uvicorn app.main:app --host 0.0.0.0 --port 8000` 已在本地用相同依赖实际启动并通过
  HTTP 并发试演。镜像构建本身待有 Docker 的环境确认。
- 没有加鉴权/司机身份、多车实时位置、发车/到达站点推进、历史订单持久化；
  当前“多辆车”仅作按 `vehicle_id` 隔离的登记台账，产品主线是“当前一辆车”。
- “自由选位（允许里侧留空）”求解路径作为登记项 `inside_out=false` 的附加能力保留，
  需求默认的严格“由里向外”是测试与演示覆盖的主路径。
