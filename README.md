# 八队单败淘汰赛记分台

Flask + SQLite 的八队单败签表记分台：网页录入队名、按固定签表开赛、报胜方、改判，
并沿晋级路线自动作废受影响的场次。Docker Compose 一键启动。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据保存在命名卷 `scoreboard-data`（`/data/scoreboard.db`）中，容器重启不丢。
生产部署务必设置 `SECRET_KEY`：

```bash
SECRET_KEY="$(python3 -c 'import secrets;print(secrets.token_hex(32))')" docker compose up -d --build
```

本机不装 Docker 时也可直接运行：

```bash
python3 -m pip install -r requirements.txt
DATABASE_PATH=./instance/scoreboard.db gunicorn --bind 127.0.0.1:8000 'app:create_app()'
```

健康检查：`GET /healthz` 返回 `{"status":"ok"}`。

## 签表与状态

固定签表（种子按录入顺序 1–8）：

| 轮次 | 对阵 |
| --- | --- |
| 1/4 决赛 1 | 1 vs 8 |
| 1/4 决赛 2 | 4 vs 5 |
| 1/4 决赛 3 | 3 vs 6 |
| 1/4 决赛 4 | 2 vs 7 |
| 半决赛 1 | QF1 胜 vs QF2 胜 |
| 半决赛 2 | QF3 胜 vs QF4 胜 |
| 决赛 | SF1 胜 vs SF2 胜 |

场次状态：

- `待上游赛果` — 上游未出胜方，暂不显示对阵或只显示一侧。
- `可开赛` — 双方齐整，可开始或直接报分。
- `进行中` — 已点“开始比赛”。
- `已结束` — 已登记有效赛果。
- `待重赛（需重开）` — 因改判/换队，原对阵或赛果被作废；**双方已齐也必须裁判手动重开**。
- `停赛（缺队）` — 同上，但当前缺一侧或两侧，**不能重开**，等上游补齐后才能重开。

签表页顶部单独列出“需要裁判处理”（停赛/待重赛）和“可以开赛/可报分”的场次，
每张卡片标出状态、第几次尝试、是否与改判相关。

## 改判与作废规则

1. 改判入口只出现在**当前有效且已结束**的场次上；改判页会先列出受影响的下游场次。
2. 改判在单个 SQLite 事务中完成：记录旧赛果存档与改判理由，应用新胜方，然后从 1/4 决赛起
   逐轮重算每一场的对阵。
3. 重算后**对阵发生变化**的场次：
   - 已开赛/已结束 → 原对阵与原赛果整条作废存档，尝试号 +1，转为“待重赛（需重开）”或“停赛（缺队）”；
   - 未开赛 → 直接更新对阵，状态回到“可开赛/待上游赛果”。
4. 对阵未变的下游场次不受影响，其他支路照常记分。
5. 每一个被作废的版本保留独立存档页（`/matches/<id>?try=<旧尝试号>`），
   可查当时的双方、赛果、作废原因、由哪一场引发。
6. 旧报分页交赛果、开赛、重开一律会被服务端拒绝，**即使作废前的两支队伍后来又重新相遇**：
   页面同时携带尝试号和对阵指纹（`pair_token`），两者任一与当前不符即拒绝。
7. 已登记的赛果不能直接覆盖，只能走改判；改判后的本场成为新一次尝试。
8. 冻结/重赛二选一的实现选择：默认**直接改判并更新对阵**，但被影响的场次一律转为
   “停赛/待重赛”冻结态，必须裁判逐场确认重开，未被影响的支路不受阻。
   如果更想“先冻结、后确认改判”，可以后续加一个待审批队列（见待补事项）。

## 页面

- `/setup` — 录入 8 个队名（必填、不可重名，忽略大小写）。
- `/` — 签表、停赛/可赛清单、晋级来源表。
- `/matches/<id>` — 场次详情：开赛、报胜方、重开、改判入口、尝试记录。
- `/matches/<id>?try=<n>` — 历史版本存档（只读）。
- `/matches/<id>/override` — 改判确认页。
- `/history` — **改判溯源页**：按“被作废的下游场次”筛选改判，逐笔展开改判、改判前赛果与该笔作废的全部下游存档（见下节）。
- `/history/raw` — 旧版两张全量长表（`attempt_history` + `decisions`），供 exhaustive 查阅。
- `/reset` — 清空赛事重来（需确认）。

## /history 改判溯源与分页

裁判要查“决赛为什么作废”时，旧版 `/history` 把整届赛事的两张长表一次性铺出，
需要人工把 `decisions` 与 `attempt_history` 对起来。现在的 `/history` 以**改判（decision）为中心**：

1. 顶部下拉选择一个**被作废的下游场次**（半决赛 1/2、决赛，或任意场次；选项带该场作废存档数），
   也可用 URL：`/history?voided=7`（支持场次 id 或中文名，如 `?voided=决赛`；
   兼容 `match_id`/`downstream`/`voided_match` 参数名）。
2. 命中的每笔改判渲染一张卡片，包含：
   - 改判本身（时间、场次、第几次尝试、原胜方 → 新胜方、理由），标题与“进入原存档”都链接到
     `/matches/<改判场次>?try=<被改判的尝试号>`；
   - **改判前的赛果**（该笔事务写入的 `event_type='overridden'` 锚点存档），可点进原存档页；
   - **该笔改判作废的全部下游存档**（`event_type='invalidated'`，按入账顺序），
     每条都链接到 `/matches/<下游场次>?try=<旧尝试号>` 的只读原存档页。
3. 排序与分页：严格按 `decisions.id`（改判入账顺序）**倒序**，每页最多 **10** 笔。
   翻页使用游标 `?voided=<id>&before=<本页最旧 decision id>`：游标只引用更早的 id，
   所以翻页期间新改判照常入账（出现在最新一页），继续向旧处翻不会跳过或重列原有记录。
   另保留常规 `?page=N` 的 OFFSET 访问。
4. 查询按需取数：列表只 `LIMIT 10` 取本页改判；赛果与作废存档只按本页的 `decision_id IN (...)`
   批量取回，不再全表加载；筛选计数/场次选项/作废计数都是聚合或 7 行签表结构。

### 同场同秒两笔改判的归属

`created_at` 只有秒级精度，同一场在同一秒内的两笔改判不能靠时间区分。归属键是**入账顺序**：

- 新数据在同一个 SQLite 事务里先插入 `decisions` 拿到 `decision_id`，再把改判前锚点存档和
  `sync_bracket` 产生的每条作废存档都盖上 `attempt_history.decision_id`，一笔改判对应自己的整批存档。
- 对旧 SQLite 卷（`scoreboard-data` 里由旧版本写入、没有 `decision_id` 列的库），启动时
  `init_db` 会自动 `ALTER TABLE` 加列并执行一次幂等整理（`backfill_decision_links`）：
  改判前锚点按 `(match_id, try_no)` 精确配对；下游作废批按 `attempt_history.id` 的单调顺序、
  以同一场各次改判的锚点 id 为界分段——同一秒的连续两笔改判因此各归各的记录。
  普通报赛果引发的下游作废（理由模板是“上游《…》产生赛果”）不属于任何改判，不会被误挂。
- 不启动 Web 也能查原卷：`scripts/history_query.py` 是纯标准库 CLI，可直接读
  `/data/scoreboard.db`（或卷的副本），在查档时按页还原同样的归属，支持 `--voided 决赛 --json`。
  Compose 栈里可用：

  ```bash
  docker compose exec scoreboard python /app/scripts/history_query.py --voided 决赛
  docker compose exec scoreboard python /app/scripts/history_query.py --voided 7 --page 2 --json
  ```

  （CLI 默认只读查询；Web 启动时的集中整理会把归属写回卷里。）

## 实测结果

### /history 改判溯源优化（2026-12-06，本次交付）

环境：Python 3.11.2 + Flask 3.1.3 + gunicorn 27.0.1（用户态安装），沙箱内**没有 docker/docker-compose
二进制、没有 /var/run/docker.sock、也没有 root**，无法真正执行 `docker compose up`；
因此用与 Dockerfile `CMD` 完全相同的入口
`gunicorn --workers 2 --threads 4 'app:create_app()'`（另加 `--chdir /workspace`）在 8000/8099/8001/8002
端口做真实 HTTP 验证，并做了 Compose YAML 校验与“构建上下文复制”模拟（按 Dockerfile 的 COPY 清单
复制 app/templates/static/scripts 到独立目录后用同一 CMD 启动，`/healthz`、`/setup` 均 200）。

- `python3 -m unittest test_unit test_history_feature -v`：**13 项全部通过**
  （原 7 项 + 新增 6 项：分组内容与原存档链接、筛选别名/空结果、同场同秒两笔改判分离、
  游标翻页插入稳定、`/history/raw`、**旧版 SQLite 卷启动迁移+回填**）。
- `python3 test_flow.py`：16 个检查点全部通过（`ALL TESTS PASSED`），旧流程与旧 `/history` 文案断言不变。
- `python3 test_http.py`（真实 gunicorn 2 worker + 4 thread，端口 8099，Cookie/表单）：
  `HTTP SMOKE PASSED`，覆盖完整赛程、改判传播、旧页拒交、重赛与 `/history` 文案。
- `python3 verify_history_web.py http://127.0.0.1:8000 /tmp/gsb-volume/scoreboard.db`：
  **25/25 检查通过（ALL WEB CHECKS PASSED）**。脚本从网页录入 8 支中文队、打完首轮与决赛，
  然后在 QF2 上连做 **13 个改判周期**（每周期交替胜方并重开/重赛 SF1 与决赛，使每笔改判都各有
  SF1+决赛两条作废存档）；随后直接打开 SQLite 卷把 #1/#2 两笔改判及其存档时间戳改成同一秒
  `2026-12-06 10:00:00 UTC`，复现“同一场同一秒两笔改判”。关键实测：
  - `GET /history?voided=7` 首页严格按 `decision id` 倒序返回 `[12..3]`（每页 10 笔），
    游标链接为 `/history?voided=7&before=3`；
  - 在“停在第 1 页”期间经网页完成第 13 笔改判后，用**旧游标**取旧页仍为 `[2,1]`，
    不含新 #13；按“改动前第 1 页 + 旧游标链”遍历，原始 1–12 号记录**恰好各出现一次**（无跳过/重列）；
  - 新首页变为 `[13..4]`，其游标页为 `[3,2,1]`；
  - 同秒的 #1/#2 各自卡片只含自己的锚点与 `try=1` / `try=2` 下游存档
    （D1 块含 `/matches/2?try=1`、`/matches/5?try=1`、`/matches/7?try=1` 且不含 `try=2`，D2 反之）；
  - 页面上收集到的 **39 个原存档链接逐一 GET 均 200 且含“历史版本”只读标记**；
  - 中文标签筛选 `?voided=决赛` 命中；从未被作废的 SF2（id=6）筛选显示空态；`/history/raw` 正常；
  - `scripts/history_query.py --voided 决赛 --json` 对同一卷返回 `[13..4]` 且每组 anchor+2 条 voided。
- 旧卷兼容实测：用**旧 schema**（`attempt_history` 无 `decision_id`）手工构造同秒双改判卷
  `/tmp/gsb-legacy/legacy.db`（6 条存档、时间戳全相同）：
  - 以新代码启动 gunicorn（2 worker）打开该卷，启动迁移后列出现 `decision_id`，
    回填结果为 `{1:1,2:1,3:1,4:2,5:2,6:2}`，网页 `/history?voided=7` 分组顺序 `[2,1]`、
    try 链接归属正确，错误日志无 Traceback；
  - `python3 -I scripts/history_query.py --db <旧卷> --voided 决赛`（纯标准库、隔离模式）
    不依赖迁移即按入账顺序还原出两笔改判各自的锚点与两条下游存档。
- 上述所有 gunicorn 实例的 error log 均无 Traceback/ERROR。

### 基线验证（首次交付时）

环境：Python 3.11 + Flask 3.1.3 + gunicorn 27.0.1，本机无 Docker，故用 gunicorn
运行同样的 `app:create_app()` 入口做真实 HTTP 验证；Dockerfile/Compose 仅做了静态校验。

- `python3 -m unittest test_unit -v`：7 项全部通过（签表结构、种子对阵、自动晋级、
  单侧缺队保持待定、非法胜方拒绝、重名校验、健康检查）。
- `python3 test_flow.py`：13 个 `ok` 检查点全部通过（脚本无断言失败、以 `ALL TESTS PASSED` 结束）。覆盖：
  完整赛程 → 改判 QF → 半决赛转“待重赛”、决赛转“停赛” → 旧半决赛报分页交赛果被拒
  → 缺队决赛重开被拒 → 半决赛重开重赛 → 决赛自动转“待重赛” → 重开决赛 → 二次改判回原胜方
  → **相同两队再次相遇时旧页仍被拒**（尝试号 + 对阵指纹）→ 其他支路状态不变
  → 过期改判表单被拒。
- `python3 test_http.py`（gunicorn 2 worker + 4 thread，真实 Cookie/表单）：
  HTTP 全流程通过。实测输出示例：
  - 改判后状态：`半决赛 1 → 待重赛（需重开）`、`决赛 → 停赛（缺队）`，
    其余 1/4 决赛保持 `已结束`；
  - 旧页交赛果：`这张报分页属于已作废的第 1 次尝试，不能交赛果；请从签表进入当前版本。`
  - 缺队重开：`双方未齐，不能重开本场。`
  - 重赛后决赛自动转 `待重赛（需重开）`，决赛重开并报分后整届正常结束；
  - `curl /healthz` → `{"status":"ok"}`，gunicorn 日志无 Traceback。
- 构建上下文模拟：把 `app.py/templates/static` 复制到独立目录，用与容器相同的
  `gunicorn 'app:create_app()'` 启动，`/healthz` 与 `/setup` 均 200。

## 待补事项

- **未在真实 Docker 中构建/启动**：本交付沙箱依然没有 docker/docker-compose 二进制、
  没有 docker socket、也无 root 安装运行时，因此 `docker compose up --build` 未能在此实际执行。
  已完成的等价核对：Compose YAML 解析与键值校验（8000 端口、`scoreboard-data:/data`、
  `DATABASE_PATH=/data/scoreboard.db`）；Dockerfile 每条 `COPY` 源均存在（新增 `COPY scripts ./scripts`）；
  按 Dockerfile 复制清单组装独立上下文后用同一 gunicorn CMD（2 worker/4 thread）启动成功；
  主功能在与容器相同的入口下做了 25/25 网页检查。首次在有 Docker 的机器上请跑
  `docker compose up --build`，并用 `docker compose ps` / `docker compose logs` 确认
  healthcheck（Dockerfile 内置 `/healthz`）与两个 worker 启动无迁移报错。
- 没有登录与权限控制：任何能访问页面的人都可以改判。正式使用时建议加裁判登录、
  操作人记录（表结构已预留 `decisions.note`，可加 `actor` 列）。
- 没有导出/打印（PDF 签表、CSV 结果）与实时推送；多人同时操作依赖 SQLite
  `BEGIN IMMEDIATE` 串行化，规模再大建议换 PostgreSQL。
- “先冻结涉事场次、等裁判确认再改”的审批流未做（当前是直接改判 + 受影响场次冻结重开）；
  如需审批队列，可在 `decisions` 上加状态列，并把 `sync_bracket` 拆成“预演/提交”两步。
- 停赛与重赛没有“原因分类/备注模板”，也没有操作审计时间线导出；历史溯源页已能按改判聚合全量存档，
  `/history/raw` 保留两张全量长表。
- 队名录入后不可改名/换人；如赛事开始后需要换队，当前只能重置或通过改判路径间接调整。
- 无自动化浏览器端到端测试（Playwright）；本次新增 `verify_history_web.py` 以真实 HTTP Cookie/表单
  覆盖“同场同秒双改判 + 翻页期间插入新记录 + 全部存档链接可达”，但尚未覆盖真实浏览器里的按钮点击/JS
  （页面无 JS 依赖，表单均为标准 POST）；建议后续补一条 Playwright 用例。
- 旧卷归属回填采用“锚点顺序 + 理由模板”的确定性还原，对本项目自己写出的库可精确到每笔改判；
  若外部手工写入过不符合现有事务顺序/理由模板的历史行，极少数孤儿作废存档可能保持
  `decision_id IS NULL`（不会被错误归属，也仍出现在 `/history/raw` 与 CLI 全量输出中）。
- SECRET_KEY 默认值是开发占位符，Compose 已支持环境变量注入，生产必须替换。
