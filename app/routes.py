"""Flask 路由：页面、注册注销、生成控制（暂停/继续）、安全下载、主备回切演练。"""
import os

from flask import (Blueprint, jsonify, render_template, request,
                   send_file, abort)

from .database import get_conn
from .engine import manager, ACTIVE_STATUSES
from .failover import (failover_manager, FailoverError,
                       FailoverValidationError, FailoverNotFoundError,
                       FailoverConflictError)

bp = Blueprint("main", __name__)


def _failover_status(exc):
    """把演练异常映射为对应 HTTP 状态码。"""
    if isinstance(exc, FailoverNotFoundError):
        return 404
    if isinstance(exc, FailoverConflictError):
        return 409
    if isinstance(exc, FailoverValidationError):
        return 400
    return 400


def _job_to_dict(row):
    pct = 0
    if row["total_rows"]:
        pct = round(row["processed"] * 100.0 / row["total_rows"], 1)
    return {
        "id": row["id"],
        "backup_id": row["backup_id"],
        "status": row["status"],
        "phase": row["phase"],
        "total_rows": row["total_rows"],
        "processed": row["processed"],
        "progress_pct": pct,
        "error": row["error"],
        "sha256": row["sha256"],
        "created_at": row["created_at"],
        "published_at": row["published_at"],
        "download_url": (f"/download/{row['download_token']}"
                         if row["download_token"] else None),
    }


@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/api/state")
def state():
    with get_conn() as conn:
        backups = [dict(r) for r in conn.execute(
            "SELECT * FROM backups ORDER BY id")]
        deregistered = [r["customer_code"] for r in conn.execute(
            "SELECT customer_code FROM deregistered_customers ORDER BY id")]
        jobs = [_job_to_dict(r) for r in conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC")]
    return jsonify(backups=backups, deregistered=deregistered, jobs=jobs,
                   failover=failover_manager.get_state())


@bp.post("/api/deregister")
def deregister():
    data = request.get_json(silent=True) or {}
    code = (data.get("customer_code") or "").strip()
    backup_id = data.get("backup_id")
    if backup_id in ("", None):
        backup_id = None
    else:
        try:
            backup_id = int(backup_id)
        except (TypeError, ValueError):
            return jsonify(error="备份编号无效"), 400
    try:
        revoked_ids = manager.deregister_customer(code, backup_id)
    except LookupError as exc:
        return jsonify(error=str(exc)), 404
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True, customer_code=code, revoked_jobs=revoked_ids)


@bp.post("/api/jobs")
def create_job():
    data = request.get_json(silent=True) or {}
    try:
        backup_id = int(data.get("backup_id"))
    except (TypeError, ValueError):
        return jsonify(error="请选择有效的备份"), 400
    try:
        job_id = manager.create_job(backup_id)
    except LookupError as exc:
        return jsonify(error=str(exc)), 404
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(ok=True, job_id=job_id)


@bp.post("/api/jobs/<int:job_id>/pause")
def pause_job(job_id):
    try:
        manager.pause_job(job_id)
    except LookupError as exc:
        return jsonify(error=str(exc)), 404
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(ok=True)


@bp.post("/api/jobs/<int:job_id>/resume")
def resume_job(job_id):
    try:
        manager.resume_job(job_id)
    except LookupError as exc:
        return jsonify(error=str(exc)), 404
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(ok=True)


@bp.get("/download/<token>")
def download(token):
    """下载入口：任何状态非 published 或令牌不匹配都拒绝。"""
    with get_conn() as conn:
        job = conn.execute(
            "SELECT * FROM jobs WHERE download_token=?", (token,)).fetchone()
        if job is None:
            # 已停供任务的旧令牌已被清空，同样落到这里
            abort(404, description="下载链接已失效或该交付文件已停供")
        if job["status"] != "published":
            abort(410, description=f"交付文件当前状态为 {job['status']}，停止提供")
        path = job["file_path"]
        if not path or not os.path.exists(path):
            abort(410, description="交付文件不可用")
        fname = os.path.basename(path)
        checksum = job["sha256"]
    # 离开平台库连接后再发送文件
    resp = send_file(path, as_attachment=True, download_name=fname,
                     mimetype="application/x-sqlite3")
    resp.headers["X-Content-SHA256"] = checksum or ""
    return resp


# ================= 主备回切演练 =================

@bp.get("/api/failover/state")
def failover_state():
    return jsonify(failover_manager.get_state())


@bp.get("/api/failover/customers/<customer_code>")
def failover_query(customer_code):
    try:
        result = failover_manager.query_customer(customer_code)
    except FailoverError as exc:
        return jsonify(error=str(exc)), _failover_status(exc)
    return jsonify(ok=True, **result)


@bp.post("/api/failover/numbers")
def failover_save():
    data = request.get_json(silent=True) or {}
    code = (data.get("customer_code") or "").strip()
    numbers = data.get("numbers") or []
    try:
        result = failover_manager.save_numbers(code, numbers, clear=False)
    except FailoverError as exc:
        return jsonify(error=str(exc)), _failover_status(exc)
    return jsonify(ok=True, **result)


@bp.post("/api/failover/numbers/clear")
def failover_clear():
    data = request.get_json(silent=True) or {}
    code = (data.get("customer_code") or "").strip()
    try:
        result = failover_manager.save_numbers(code, [], clear=True)
    except FailoverError as exc:
        return jsonify(error=str(exc)), _failover_status(exc)
    return jsonify(ok=True, **result)


@bp.post("/api/failover/failback")
def failover_start_failback():
    data = request.get_json(silent=True) or {}
    simulate = bool(data.get("simulate_fail"))
    try:
        run_id = failover_manager.start_failback(simulate_fail=simulate)
    except FailoverError as exc:
        return jsonify(error=str(exc)), _failover_status(exc)
    return jsonify(ok=True, run_id=run_id)


@bp.post("/api/failover/failback/<int:run_id>/pause")
def failover_pause(run_id):
    try:
        failover_manager.pause_failback(run_id)
    except FailoverError as exc:
        return jsonify(error=str(exc)), _failover_status(exc)
    return jsonify(ok=True)


@bp.post("/api/failover/failback/<int:run_id>/resume")
def failover_resume(run_id):
    try:
        failover_manager.resume_failback(run_id)
    except FailoverError as exc:
        return jsonify(error=str(exc)), _failover_status(exc)
    return jsonify(ok=True)
