# 社区堆肥站交班记录变点定位

小蒲社区园艺站四人值班组，负责公共堆放棚交接的纯后端工作流。值班组分时记录棚内空气温湿度和进场周转箱重量。按日均值核对时会漏掉半日换班偏移，多通道同时位移时难定位起始记录，翻日志时常重复查看已经核对过的时段。向园艺站领班发布记录分段和疑似换班断点，按可用查册次数生成带前后窗口范围的复核单。

## 本机启动

```bash
cp .env.example .env
python3 -c 'import pathlib,secrets; p=pathlib.Path(".env"); s=p.read_text(); p.write_text(s.replace("replace-with-a-random-string-of-32-or-more-characters",secrets.token_hex(32))); p.chmod(0o600)'
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18299/healthz
curl --fail http://127.0.0.1:18299/api/workflow
```

直接访问 API 使用端口 19299，通过网关使用 18299，PostgreSQL 映射至 17799。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `xiaopu-yard-shift-X14.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-community-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/compost-station-shift-log` 定位 `xiaopu-yard-shift-X14.csv`。自有批次通过 `POST /api/compost-station-shift-log` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 稳健双窗 CUSUM 变点检测 指标 `holdout_confirmed_share`。门槛为 ≥ 0.67，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。
8. 审批通过的确认断点按 `## 运趟签收与晚到更正` 生成运趟趟单，车队逐趟累加 `cart_inbound_kg` 签收；晚到更正按原槽替换、重找断点并在已签重量约束下重分，趟单可回读。

登录请求样例

```bash
curl --fail http://127.0.0.1:18299/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-community-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 容量约束交接

审批通过后，`GET /api/runs/{id}/release/shift-log-windows?capacity=5` 生成本班次计划。
容量接受 0–500 的整数。容量为 0 时交接项为空，同时保留本批的需求摘要。下游可用返回的输入 SHA-256 定位源批次。

上游为社区园艺站棚内的空气温湿度与进场周转箱的总称量记录。值班员导入 `xiaopu-yard-shift-X14.csv` 对应的连续时段 JSON，领班按排班本逐次核对最可能发生转折的记录。种子以 180 个等间距时段模拟进场和棚内读数，其中第 44、90 和 133 槽发生水平变化。

相邻双窗以两侧读数中位数的差作为稳健 CUSUM 对比，用检出子集相邻差的 MAD 估计通道尺度，再取跨通道差向量的二范数识别候选。每三个时段抽出第二个，独立于候选计算，在两侧窗口上复算幅度并核对主通道方向。验收指标是候选的留出确认比例。没有检出候选的批次按 1.0 计，并独立报告候选计数为零。导入槽号有重复、间断，或批次长度不足三倍窗口时应拦截。模型使用前后窗口，仅用于离线复核。

`capacity` 以可人工对照的前后记录窗口对计。容量规划优先分配留出证据强的断点，重叠的窗口仅派发证据更强的一份，最终按时间顺序给出窗口起止槽号以及要对照的读数。偏移可能源于记录方式、天气或运营班次变化，仍需检查原值班记录。

验证时可将额度设为 0、1、4，确认耗用数及未派发量；以固定无变化输入检查零候选行为；打乱行顺序并重新计算可比较断点槽号，移除任何中间槽号可复核间断处理。

## 运趟签收与晚到更正

审批通过运行的 `report.diagnostics.confirmed_boundaries` 即**获批断点**。断点槽归后一趟：边界槽 `b` 是后一趟的首个槽，前一趟止于 `b-1`。按槽位顺序用断点把连续记录切成固定趟数，逐趟累加 `cart_inbound_kg` 形成趟单交车队签收。

| 动作 | 端点 | 权限 |
|---|---|---|
| 从已审批运行建趟单（重复创建返回同一趟单） | `POST /api/runs/{run_id}/trip-sheet` | analyst |
| 按运行回读趟单 | `GET /api/runs/{run_id}/trip-sheet` | 任意登录角色 |
| 建趟单（直接给 `dataset_id` 与 `boundaries`；省略 boundaries 则同步检测） | `POST /api/trip-sheets` | analyst |
| 回读趟单（各趟起止槽、累加重量、签收数/签收人/时间、当前版本与最近重分结论） | `GET /api/trip-sheets/{sheet_id}` | 任意登录角色 |
| 历史版本 | `GET /api/trip-sheets/{sheet_id}/versions` | 任意登录角色 |
| 逐趟签收，重量由服务端按当前趟单累加并锁定 | `POST /api/trip-sheets/{sheet_id}/trips/{trip_no}/sign` | 任意登录角色 |
| 按体签收别名 `{"trip_no": n, "note": "..."}` | `POST /api/trip-sheets/{sheet_id}/sign` | 任意登录角色 |
| 提交晚到更正（批量 `{"records":[...]}` 或单条更正对象；`/correction` 同效） | `POST /api/trip-sheets/{sheet_id}/corrections` | analyst |

更正记录以 `slot` 为原槽键替换该行，未提供的字段保留原值；随后用建单时的 `window_slots` 重跑稳健双窗 CUSUM，得到**本次确认断点**及强度。重分引擎在 `backend/src/domain/trips.py` 的 `solve_partition`（纯标准库，可直接单测）：

- 趟数与趟序照旧，每个分界只能**留原位**或**移到本次任一确认断点**；分界保持严格递增，断点槽始终归后趟。
- 每个已签趟按新读数、新分界重算的重量必须等于签收数（重量按十进制精确累加后规范化到 6 位小数，比较容差 `1e-6`）；未签趟无约束。
- 可行分法的选优顺序：使用本次确认断点的分界数越多越好 → 所用确认断点的总 `confirmation_strength` 越高越好 → 槽位序列字典序确定兜底。动态规划按分界层保存到达每个位置的最优前缀，目标值可加且后续约束只依赖所选位置。
- 有解：写入新的 `trip_sheet_versions` 版本并把更正后的行快照留在趟单上，`state=active`；已签趟重量不变且仍对齐签收数，未签趟按新重量签收。
- 无解：保留最近有效趟单与版本（原趟单可继续回读，已签重量照认），更正批次与检测/无解结论写入 `trip_correction_events` 与审计，趟单置 `state=suspended`；此后新签收返回 `409 signing_paused`。再到的更正若能重新对上，会生成新版本并自动恢复 `active`。
- 并发：签收与更正事务都先对 `trip_sheets` 行 `SELECT ... FOR UPDATE`，由 PostgreSQL 行锁确定先后。先提交的签收把重量变成硬约束，之后的更正必须满足；先提交的更正先产出新趟单，之后的签收按新读数重量签。同一趟并发签收由锁内复查与 `UNIQUE(sheet_id,trip_no)` 保证只有一条签收。

本地验证：`cd backend && pytest tests/test_trips_domain.py` 覆盖槽归属、累加、选优、约束、无解与更正替换；`pytest tests/test_trips_api.py` 用 TestClient + 真实 PostgreSQL/Redis 覆盖建单、签收、无解挂起/恢复、403/422、审批运行建单以及签收/更正并发排序（服务不可用时该文件自动 skip）。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `slot` | 1–99999 |
| `shed_air_c` | -20–60 |
| `shed_rh_pct` | 0–100 |
| `cart_inbound_kg` | 0–300 |

调优字段为 `window_slots`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本；`trips.py` 是运趟分界与签收约束重分引擎（`trip_sheet.py` 为同名门面）。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询；运趟接口见 `routes/trips.py`，运趟表见 `migrations/002_trip_sheets.sql`。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
