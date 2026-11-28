# 旧库备份交付平台

面向质检的 SQLite 旧库备份交付系统（Flask + SQLite + Docker Compose）。
客服可登记客户注销、选择内置备份生成可下载的交付文件，并在生成中途暂停/继续；
发布与注销按规则保证交付内容合规。
另内置**主备号码库回切演练**：备库临时接管期间的号码更正，可在主库恢复后
按整组号码带回，支持暂缓/继续、失败整批撤销与重启恢复。

## 一、功能规则与实现对照

| 需求 | 实现方式 |
| --- | --- |
| 内置两份 SQLite 备份，各含客户表和号码表 | `app/seed.py` 启动时生成 `backup_2024q1`（C0001–C0040）与 `backup_2024q2`（C0041–C0080），每库 40 客户 / 120 号码；源文件置为只读 `0444`，重复启动不覆盖 |
| 按客户编号登记注销 | `POST /api/deregister`，写入平台库 `deregistered_customers`；可选备份编号做存在性校验，重复注销幂等 |
| 选备份生成可下载 SQLite | `POST /api/jobs`，后台线程逐表分批拷贝生成交付库，发布后得到一次性随机令牌下载地址 `GET /download/<token>` |
| 生成中途暂停/继续 | 每批边界检查暂停事件；暂停状态由工作线程在批次边界切换，保证暂停后不再写入，进度冻结；`POST /api/jobs/<id>/pause|resume` |
| 发布时剔除已注销客户及其号码 | 拷贝阶段 `WHERE customer_code NOT IN (...)` 排除；发布前再次快照注销名单做二次 `DELETE`，并做零残留校验与源/目标行数核对 |
| 源备份原样保留 | 全程以 `file:...?mode=ro` 只读 URI 打开，文件权限 `0444`；自测校验前后 SHA256 不变 |
| 发布后再注销：仍含该客户的交付立即停供 | 注销事务内通过 `job_customers`（记录每个交付实际包含的客户集合）找出 `published` 且含该客户的任务，置 `revoked` 并清空 `download_token` |
| 旧下载链接拒绝 | 令牌被清空后，旧 URL 命中不到任务返回 404；非 published 状态返回 410；下载接口对状态/令牌/文件存在性三重校验 |
| 其他文件照常可取 | 停供只更新命中的任务行，其他任务的令牌与文件不受影响 |
| 可选原备份重新生成 | 失败/停供任务保留记录，可再次对同一备份发起新任务，生成时自动按当前注销名单剔除 |
| 生成失败不发布半成品 | 临时文件写在 `tmp/`，仅全部校验通过后 `os.replace` 原子落入 `deliveries/`；异常时任务置 `failed`、删除临时文件、不发令牌。支持 `FAIL_POINT` 故障注入验证 |
| 服务重启恢复 | 启动时 `recover_on_startup()` 将所有未完成任务标记 failed 并清理临时文件 |

## 一·补、主备号码库回切演练

质检号码库临时由**备库**接管，主库恢复后把代班期间的号码更正带回主库。
演练数据完全独立于交付任务，落在 `/data/failover/`，不影响原有交付链路。

### 数据准备

`app/failover.py` 启动时（幂等）用**同一份内置备份** `backup_2024q1`
经 SQLite 在线备份 API 复制出两套库：

| 文件 | 角色 | 说明 |
| --- | --- | --- |
| `/data/failover/primary.db` | 主库 | 与内置备份完全一致，演练期间只读等待回切 |
| `/data/failover/standby.db` | 备库（初始在用） | 预置 3 个客户的号码差异（C0002 改号、C0005 改号、C0009 清空），直观体现主备差异 |

两库均为可写（`0644`，区别于只读源备份）；已存在则保留现场，重复启动不重建、不覆盖。
平台库 `failover_state`（单行）记录当前在用库，初始为 `standby`。

### 规则与实现对照

| 需求 | 实现方式 |
| --- | --- |
| 网页标明在用库，按客户查号 | `GET /api/failover/customers/<code>` 路由到当前在用库；页面顶部标签实时显示「备库（接管中）/主库（已回切）」及库文件路径 |
| 保存整组号码 / 清空 | `POST /api/failover/numbers`、`/numbers/clear`：在在用库单事务「先删后插」整组替换；同时 upsert 更正台账 `number_corrections`，每客户只保留**最后一次成功保存的整组号码**（含清空标记与保存次数） |
| 回切只更新接管以来更正过的客户 | 回切批次仅以台账客户为明细（`failback_items`），未更正客户主库一行不动 |
| 按最后一次成功保存的整组号码写入，清空也要带回 | 明细保存整组 `numbers_json` 与 `is_clear`；回切时 DELETE 后按整组重放，`is_clear=1` 只删不插，主库该客户号码同样被清空 |
| 可在读到部分更正后暂缓，期间备库仍可查号/保存 | 回切在**客户边界**检查暂缓事件，状态由工作线程切换，暂缓后不再写主库、进度冻结；备库的查号/保存/清空接口不受影响，继续后新更正经 `_refresh_items()` 自动纳入同一批次（已应用客户若被重新保存则按最新整组重放） |
| 主库号码生效时查询与后续写入一同切主库 | 全部客户写入在主库**单个 `BEGIN IMMEDIATE` 事务**内完成，`commit()` 成功后同一平台库事务把 `failover_state.active_role` 翻为 `primary`；此后查号、保存、清空全部路由主库，备库冻结 |
| 模拟回切提交失败，整批撤销，可再次回切 | 页面勾选「模拟回切提交失败」，提交阶段抛错 → 主库 `rollback()`，本批所有写入消失；批次置 `failed`、明细回退 `pending`、在用库仍是备库，可原样再次发起 |
| 服务重启沿用最近提交的在用库和号码 | 在用库角色、号码文件、更正台账、批次均持久化；启动时把未结束批次标记 `failed`（主库未提交事务随进程死亡自动回滚），角色与数据不变，可再次回切 |

## 二、目录结构

```
app/
  config.py            环境变量配置（数据目录、批大小、节奏、故障注入开关、回切演练参数）
  database.py          平台库 schema 与连接（WAL + busy_timeout）
  seed.py              两份内置源备份的生成与登记（幂等、只读）
  engine.py            任务管理器：创建/暂停/继续、分批拷贝、原子发布、注销停供、重启恢复
  failover.py          主备回切演练：主备库构建、查号/保存/清空、回切批次（暂缓/继续/整批撤销）、重启恢复
  routes.py            HTTP 路由与 JSON API、令牌下载、回切演练 API
  templates/index.html 单页界面（轮询刷新，含进度条、暂停/继续、下载、回切演练区）
wsgi.py                gunicorn 入口
entrypoint.sh          容器入口：播种（含主备演练库）-> gunicorn（1 worker 4 线程）
Dockerfile / docker-compose.yml
tests/selftest.py            交付链路端到端自测（unittest，无需外部依赖）
tests/failover_selftest.py   回切演练端到端自测（6 个用例）
```

数据目录（容器内 `/data`，卷 `delivery-data`）：

```
/data/sources/     内置源备份（只读，永不修改）
/data/deliveries/  已发布交付文件（原子落盘）
/data/tmp/         生成中的临时库（失败即清理）
/data/failover/    回切演练：primary.db 主库、standby.db 备库（可写，幂等保留）
/data/platform.db  平台库：备份登记、注销名单、任务与交付客户集合、在用库状态、更正台账、回切批次
```

## 三、运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

 Compose 已配置健康检查、命名卷持久化与 `restart: unless-stopped`。
 调慢生成节奏（`BATCH_SIZE=20`、`BATCH_DELAY=0.2`）便于在页面观察暂停/继续。

### 本地直接运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DATA_DIR=./data python -c "from app.database import init_db; from app.seed import seed_all; init_db(); seed_all()"
gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 wsgi:app
```

### 自测

```bash
python tests/selftest.py            # 交付链路 8 个用例，约 3 秒
python tests/failover_selftest.py   # 回切演练 6 个用例，约 6 秒
```

### 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `/data` | 全部持久化数据根目录 |
| `BATCH_SIZE` | `20` | 每批拷贝行数（越小暂停粒度越细） |
| `BATCH_DELAY` | `0.15` | 批间停顿秒数，便于观察暂停 |
| `FAIL_POINT` | `none` | 故障注入：`customers`/`numbers`/`verify` 模拟对应阶段失败 |
| `FAILOVER_SOURCE` | `backup_2024q1` | 构建主备演练库所依据的内置备份编号 |
| `FAILOVER_BATCH_DELAY` | `0.25` | 回切逐客户写入停顿秒数，留出「部分更正后暂缓」窗口 |
| `MAX_NUMBER_GROUP` | `20` | 单客户整组号码保存上限 |

## 四、HTTP API 摘要

| 方法与路径 | 作用 |
| --- | --- |
| `GET /` | 操作页面（含交付与回切演练两区） |
| `GET /api/state` | 备份、注销名单、全部任务状态、回切演练状态 |
| `POST /api/deregister` | `{customer_code, backup_id?}` 登记注销，返回被停供的任务 id 列表 |
| `POST /api/jobs` | `{backup_id}` 创建生成任务 |
| `POST /api/jobs/<id>/pause` / `resume` | 暂停 / 继续 |
| `GET /download/<token>` | 令牌下载；失效链接 404，停供 410 |
| `GET /api/failover/state` | 在用库角色/路径、更正台账、最近回切批次 |
| `GET /api/failover/customers/<code>` | 在当前在用库按客户查号（含客户信息与整组号码） |
| `POST /api/failover/numbers` | `{customer_code, numbers:[{phone_number,number_type}]}` 整组保存到在用库并登记台账 |
| `POST /api/failover/numbers/clear` | `{customer_code}` 清空在用库该客户号码（回切时同步清空主库） |
| `POST /api/failover/failback` | `{simulate_fail?}` 发起回切批次 |
| `POST /api/failover/failback/<id>/pause` / `resume` | 回切暂缓 / 继续 |

## 五、验证结果

见 `VERIFICATION.md`。
