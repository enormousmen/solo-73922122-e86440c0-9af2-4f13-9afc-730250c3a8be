#!/bin/sh
set -e

# 初始化平台库并创建两份内置 SQLite 源备份（已存在则原样保留）
python -c "from app.database import init_db; from app.seed import seed_all; init_db(); seed_all(); print('seed completed')"

# 单 worker + 多线程：保证任务管理器/暂停事件在同一进程内工作
exec gunicorn --bind 0.0.0.0:8000 \
    --workers 1 --threads 4 --timeout 120 \
    --access-logfile - --error-logfile - \
    wsgi:app
