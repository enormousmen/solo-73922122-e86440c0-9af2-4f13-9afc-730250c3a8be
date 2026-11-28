"""gunicorn / flask 运行入口。"""
from app import create_app

app = create_app(seed=True)

if __name__ == "__main__":
    # 本地调试用；容器内由 gunicorn 启动
    app.run(host="0.0.0.0", port=8000, threaded=True)
