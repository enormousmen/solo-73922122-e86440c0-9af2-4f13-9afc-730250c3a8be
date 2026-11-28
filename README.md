# 旧库备份交付平台

面向质检的 SQLite 旧库备份交付系统（Flask + SQLite + Docker Compose）。
客服可登记客户注销、选择内置备份生成可下载的交付文件，并在生成中途暂停/继续；
发布与注销按规则保证交付内容合规。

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

## 二、目录结构

```
app/
  config.py            环境变量配置（数据目录、批大小、节奏、故障注入开关）
  database.py          平台库 schema 与连接（WAL + busy_timeout）
  seed.py              两份内置源备份的生成与登记（幂等、只读）
  engine.py            任务管理器：创建/暂停/继续、分批拷贝、原子发布、注销停供、重启恢复
  routes.py            HTTP 路由与 JSON API、令牌下载
  templates/index.html 单页界面（轮询刷新，含进度条、暂停/继续、下载）
wsgi.py                gunicorn 入口
entrypoint.sh          容器入口：播种 -> gunicorn（1 worker 4 线程）
Dockerfile / docker-compose.yml
tests/selftest.py      端到端自测（unittest，无需外部依赖）
```

数据目录（容器内 `/data`，卷 `delivery-data`）：

```
/data/sources/     内置源备份（只读，永不修改）
/data/deliveries/  已发布交付文件（原子落盘）
/data/tmp/         生成中的临时库（失败即清理）
/data/platform.db  平台库：备份登记、注销名单、任务与交付客户集合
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
python tests/selftest.py            # 8 个用例，约 3 秒
```

### 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `/data` | 全部持久化数据根目录 |
| `BATCH_SIZE` | `20` | 每批拷贝行数（越小暂停粒度越细） |
| `BATCH_DELAY` | `0.15` | 批间停顿秒数，便于观察暂停 |
| `FAIL_POINT` | `none` | 故障注入：`customers`/`numbers`/`verify` 模拟对应阶段失败 |

## 四、HTTP API 摘要

| 方法与路径 | 作用 |
| --- | --- |
| `GET /` | 操作页面 |
| `GET /api/state` | 备份、注销名单、全部任务状态 |
| `POST /api/deregister` | `{customer_code, backup_id?}` 登记注销，返回被停供的任务 id 列表 |
| `POST /api/jobs` | `{backup_id}` 创建生成任务 |
| `POST /api/jobs/<id>/pause` / `resume` | 暂停 / 继续 |
| `GET /download/<token>` | 令牌下载；失效链接 404，停供 410 |

## 五、验证结果

见 `VERIFICATION.md`。
