# 验证报告

验证环境：Linux 7.0、Python 3.11.2、SQLite 3.40.1、Flask 3.1.3、gunicorn 27.0.1。
本环境未安装 Docker 引擎（无 `docker` 二进制、无 `/var/run/docker.sock`），
因此 Docker Compose 的实际 `up` 未在本机执行；已对 `Dockerfile`、
`docker-compose.yml`、`entrypoint.sh` 做语法/结构校验，应用本身在与容器
**完全相同的 gunicorn 启动命令（1 worker / 4 threads）**下完成端到端验证，
容器入口脚本与本地启动走同一份 `create_app()` 初始化逻辑。

本次交付在原「旧库备份交付平台」基础上新增**主备号码库回切演练**模块，
原有交付/注销/下载链路保持不变且回归通过。

## 一、回切演练：实际完成的功能

1. **同一份内置备份生成两套有号码差异的 SQLite 库**：`primary.db`（主库，
   与 `backup_2024q1` 完全一致）与 `standby.db`（备库，预置 C0002 改号、
   C0005 改号、C0009 清空三处差异）。经 SQLite 在线备份 API 逐页复制，
   幂等构建，已存在则保留现场，权限 `0644` 可写（源备份仍 `0444` 只读）。
2. **初始在用备库**：平台库单行表 `failover_state.active_role='standby'`，
   页面顶部标签实时标明「备库（接管中）/主库（已回切）」及库文件绝对路径。
3. **按客户查号 / 保存整组号码 / 清空**：全部路由到当前在用库；保存为单事务
   「先删后插」整组替换；更正台账 `number_corrections` 每客户只保留最后一次
   成功保存的整组号码、清空标记与累计保存次数。
4. **回切只更新更正过的客户**：批次明细仅来自台账，未更正客户主库零改动；
   按最后一次成功保存的整组号码重放，清空客户在主库同样被清空。
5. **可暂缓/继续，暂缓期间备库仍可操作**：客户边界检查暂缓事件，暂缓后不再
   写主库、进度冻结；期间的新增保存/清空经 `_refresh_items()` 自动纳入同一
   批次（已应用客户若被重新保存则按最新整组重放）。
6. **主库生效即切流**：主库单个 `BEGIN IMMEDIATE` 事务承载全部客户写入，
   `commit()` 成功后同一平台库事务把在用库翻为 `primary`，此后查询与后续
   写入全部走主库，备库冻结。
7. **模拟提交失败整批撤销**：勾选故障注入后提交阶段抛错，主库 `rollback()`，
   本批写入全部消失、明细回退 pending、在用库仍是备库，可再次回切成功。
8. **重启恢复**：在用库角色、号码、台账、批次均持久化；启动时未结束批次标记
   `failed`（主库未提交事务随进程死亡由 SQLite 自动回滚），角色与数据不变。

## 二、自测结果

### 1. 回切演练自测 `tests/failover_selftest.py`（6 用例，全部通过）

```
$ python tests/failover_selftest.py -v
test_01_pair_initialized_from_same_backup ... ok   # 同源构建、三处预置差异、初始用备库、幂等
test_02_query_save_clear_on_standby ... ok         # 查号/整组保存/清空落备库、台账只留最后整组、400/404 边界
test_03_simulated_fail_rolls_back_and_retry ... ok # 模拟失败主库零改动、备库继续、再次回切成功、清空带回
test_04_traffic_switches_to_primary ... ok         # 切主后查号/写入走主库、备库不再被改、重复回切 409
test_05_pause_resume_with_midway_corrections ... ok# 部分应用后暂缓且进度冻结、期间备库可查/存/清、继续后5条全带回
test_06_restart_persistence ... ok                 # 重启沿用备库与号码、中断批次 failed、主库未污染、可再回切
----------------------------------------------------------------------
Ran 6 tests in 6.2s — OK
```

### 2. 原有交付链路回归 `tests/selftest.py`（8 用例，全部通过）

```
$ python tests/selftest.py -v
test_01_source_backups ... ok
test_02_pause_and_resume ... ok
test_03_exclude_deregistered_on_publish ... ok
test_03b_deregister_during_generation ... ok
test_04_revoke_after_publish ... ok
test_05_failure_publishes_nothing_and_retry ... ok
test_06_restart_recovery ... ok
test_07_boundaries ... ok
----------------------------------------------------------------------
Ran 8 tests in 3.3s — OK
```

两套合计 **14 个用例全部通过**，多轮重复执行结果一致。

### 3. 真实 gunicorn HTTP 端到端（与容器相同启动参数）

命令：`DATA_DIR=<卷> FAILOVER_BATCH_DELAY=0.4 gunicorn --workers 1 --threads 4 wsgi:app`

| 步骤 | 实测结果 |
| --- | --- |
| 启动后 `GET /api/state` 出现 `failover.initialized=true`、`active_role=standby`、主备库路径 | 通过 |
| 备库 C0002 仅 1 个预置号码，主库 C0002 仍为原始 3 个，差异符合预期 | 通过 |
| `GET /` 页面 200，含在用库标签、查号/保存/清空、回切控制、台账等全部元素 | 通过 |
| 备库查号 C0001 返回 3 号码且 `active_role=standby` | 通过 |
| 保存 C0003 整组 2 号码、清空 C0004：备库生效，主库当时保持原样 | 通过 |
| 勾选模拟失败发起回切：批次 `failed`，主库 C0003/C0004 仍为原始 3 号码（整批撤销），在用库仍备库 | 通过 |
| 再次回切，处理 1 个客户后暂缓：状态 `paused`、进度 1/2 冻结，等待 1s 无变化 | 通过 |
| 暂缓期间在备库新保存 C0005、清空 C0006：返回 `active_role=standby`，操作成功 | 通过 |
| 继续后批次完成，`applied=4/4`，`active_role` 切为 `primary` | 通过 |
| 主库核对：C0003 两新号、C0004 空、C0005 新号、C0006 空；未更正的 C0010 仍 3 号码、预置差异的 C0002 保持主库原值 | 通过 |
| 切主后查号 C0003 走主库；再保存 C0007 只改主库，备库 C0007 不变 | 通过 |
| 已在主库再发起回切返回 409 | 通过 |
| 边界：空编号 400、不存在客户 404、组内重复号码 400 | 通过 |
| **重启 gunicorn（同一 DATA_DIR）**：在用库仍 `primary`、最近批次 `completed 4/4`、5 条台账与号码全部沿用，查号继续走主库 | 通过 |
| 进程内重建应用模拟回切中途崩溃：中断批次重启后 `failed` 且提示「主库未提交任何更新」，主库号码未污染，再次回切成功并切主 | 通过 |
| 原有交付链路回归：创建生成任务 → `published 100%` → 令牌下载 HTTP 200，交付 SQLite `integrity_check=ok`、40 客户/120 号码 | 通过 |

## 三、关键设计说明

- **整组语义与最后一次生效**：保存/清空以「先删后插」整组替换在用库号码，
  台账以客户编号为唯一键 upsert，天然只保留最后一次成功保存的整组；
  回切明细直接快照该整组（含清空标记），保证「按最后一次成功保存写入、清空也带回」。
- **单事务原子回切**：回切全程持有主库一个 `BEGIN IMMEDIATE` 事务，逐客户写入、
  平台库独立记录进度；任何异常（含页面模拟的提交失败）只 `rollback()` 主库，
  切换前的所有写入整体消失，不存在半批数据。角色翻转在主库提交成功之后才发生。
- **暂缓与新增更正的收敛**：暂缓事件只在客户边界生效，状态由工作线程切换，
  杜绝「界面暂缓但仍在写主库」。循环每轮 `_refresh_items()` 比对台账与批次
  快照：新客户补 pending、已应用但整组变化的重置 pending，既把暂缓期间的新
  更正纳入同批次，又避免已完成项被无条件重放造成死循环（本轮开发中实测发现
  并修复了该问题）。
- **节奏控制**：逐客户停顿使用 `time.sleep` 而非 `Event.wait(timeout)`——
  后者在事件 set（运行态）会立即返回，无法留出可观察的暂缓窗口。
- **重启一致性**：SQLite 未提交事务随进程死亡自动回滚，配合启动时把活跃批次
  统一标记 `failed`、明细回退，使「整批撤销 + 可再次回切」在崩溃场景同样成立；
  在用库角色与号码文件全部持久化，重启即沿用。
- **测试隔离**：`get_conn()` 改为调用时读取 `config.PLATFORM_DB`（而非导入期
  固化默认参数），使自测切换临时数据目录后平台库路径正确生效。

## 四、余项与限制

1. 本机无 Docker 引擎，**未实际执行 `docker compose up`**；Dockerfile、
   compose、entrypoint 已通过静态校验，应用在与容器一致的 gunicorn 命令下
   端到端验证通过，需在有 Docker 的环境执行一次冒烟（`docker compose up --build`
   后访问 `http://localhost:8000`）。
2. 回切暂停事件对象在内存中；进程重启后未完成回切按失败处理（产品上允许
   「再次回切」，明细已回退 pending 可整组重放），不支持跨进程自动续跑。
3. gunicorn 固定单 worker（多线程）以共享回切/任务管理器；水平扩容需把
   工作队列外置，当前未做。
4. 回切演练库与交付源备份物理隔离，演练操作不影响任何交付文件；演练库不做
   定期清理，重置演练可删除卷内 `failover/` 目录与平台库三张 `fail*`/
   `number_corrections` 表后重启（会幂等重建）。
5. 页面无登录鉴权，假定部署在内网/由上游网关管控访问。
