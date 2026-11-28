#!/bin/sh
set -e

# 初始化平台库、两份内置 SQLite 源备份与主备演练库（已存在则原样保留）
python -c "from app.database import init_db; from app.seed import seed_all; from app.failover import failover_manager; init_db(); seed_all(); failover_manager.ensure_initialized(); print('seed completed')"

# 单 worker + 多线程：保证任务管理器/暂停事件在同一进程内工作
exec gunicorn --bind 0.0.0.0:8000 \
    --workers 1 --threads 4 --timeout 120 \
    --access-logfile - --error-logfile - \
    wsgi:app
