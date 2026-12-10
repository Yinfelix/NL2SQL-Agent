from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import timedelta
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from typing import Generator

from flask import Flask, Response, g, request, session
from werkzeug.exceptions import HTTPException

from nl2sql_agent.app.web_session import WebSession
from nl2sql_agent.app.web_support import (
    configure_tesseract, create_database, image_question, import_database, ocr_status, table_data,
)
from nl2sql_agent.core.local_db_assets import (
    delete_local_database_assets, ensure_local_database_assets, list_local_database_files,
    rebuild_all_local_database_assets,
)
from nl2sql_agent.core.models import OPERATION_MODE_AUTO, OPERATION_MODE_DDL, OPERATION_MODE_DML
from nl2sql_agent.core.schema_loader import clear_schema_loader_caches, load_schema_catalog, load_schema_document


SESSION_LIFETIME = timedelta(hours=8)
MODES = {OPERATION_MODE_AUTO, OPERATION_MODE_DML, OPERATION_MODE_DDL}


def _json_body() -> dict:
    data = request.get_json()
    if not isinstance(data, dict):
        raise ValueError("请发送 JSON 对象。")
    return data


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=token_urlsafe(32),
        TRUSTED_HOSTS=["127.0.0.1", "localhost"],
        SESSION_COOKIE_NAME="nl2sql_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=SESSION_LIFETIME,
        MAX_CONTENT_LENGTH=64 * 1024 * 1024,
    )
    configure_tesseract()
    sessions: dict[str, WebSession] = {}
    store_lock = Lock()

    @app.before_request
    def load_session():
        if not request.path.startswith("/api/"):
            return None
        if request.method != "GET" and (
            request.headers.get("X-NL2SQL-Request") != "1"
            or request.headers.get("Sec-Fetch-Site") not in (None, "same-origin")
        ):
            return {"error": "请从本应用页面发起操作。"}, 403
        with store_lock:
            now = monotonic()
            for key in tuple(sessions):
                state = sessions[key]
                if not state.lock.locked() and now - state.touched > SESSION_LIFETIME.total_seconds():
                    del sessions[key]
            identifier = session.get("identifier")
            if identifier not in sessions:
                identifier = token_urlsafe(24)
                session["identifier"] = identifier
                sessions[identifier] = WebSession()
            g.web = sessions[identifier]
            g.web.touched = now
        return None

    @app.after_request
    def response_headers(response: Response) -> Response:
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.errorhandler(ValueError)
    def invalid_value(error):
        return {"error": str(error)}, 400

    @app.errorhandler(FileExistsError)
    def already_exists(_error):
        return {"error": "同名数据库已存在，请使用其他名称。"}, 409

    @app.errorhandler(sqlite3.Error)
    @app.errorhandler(OSError)
    def operation_error(error):
        app.logger.warning("Database or file operation failed", exc_info=error)
        return {"error": "无法完成数据库或文件操作，请检查文件和访问权限。"}, 422

    @app.errorhandler(HTTPException)
    def http_error(error):
        return {"error": error.description}, error.code

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/api/state")
    def state():
        with g.web.lock:
            return g.web.snapshot()

    @app.route("/api/config", methods=["PUT", "DELETE"])
    def api_config():
        web: WebSession = g.web
        with web.lock:
            if request.method == "PUT":
                web.set_api(_json_body())
                web.notice = "已应用会话配置，下一次请求将使用新接口。"
            else:
                web.clear_api()
                web.notice = "API 配置已清除，请重新配置有效 API 后继续对话。"
            return web.snapshot()

    @app.post("/api/config/test")
    def test_config():
        web: WebSession = g.web
        with web.lock:
            result = web.test_api()
            return result, 200 if result["ok"] else 502

    def stream(web: WebSession, events: Generator[dict, None, None]) -> Response:
        def generate():
            with web.lock:
                try:
                    for event in events:
                        yield json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n"
                except ValueError as error:
                    yield json.dumps({"event": "error", "message": str(error)}, ensure_ascii=False) + "\n"
                except Exception:
                    app.logger.exception("NL2SQL execution failed")
                    yield json.dumps({"event": "error", "message": "任务执行中断，请查看当前会话状态。"}, ensure_ascii=False) + "\n"
                finally:
                    events.close()
                    web.touched = monotonic()
                yield json.dumps({"event": "state", "state": web.snapshot()}, ensure_ascii=False, allow_nan=False) + "\n"
        return Response(generate(), mimetype="application/x-ndjson", headers={"X-Accel-Buffering": "no"})

    @app.post("/api/chat")
    def chat():
        web: WebSession = g.web
        if request.mimetype == "multipart/form-data":
            mode = request.form.get("mode")
            uploaded = request.files.get("image")
            if not uploaded or not uploaded.filename:
                raise ValueError("请选择图片。")
            image = uploaded.read(12 * 1024 * 1024 + 1)
            if len(image) > 12 * 1024 * 1024:
                raise ValueError("图片大小上限为 12 MB。")
            question = None
        else:
            data = _json_body()
            mode, question = data.get("mode"), data.get("question")
            if not isinstance(question, str) or not question.strip() or len(question) > 20_000:
                raise ValueError("请输入 1 至 20000 个字符的问题。")
            image = None
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError("请选择有效的操作模式。")

        def events():
            if image is not None:
                yield {"event": "stage", "message": "正在识别图片中的文字和表格"}
                yield from web.ask(image_question(image, mode), mode)
            elif question is not None:
                yield from web.ask(question.strip(), mode)

        return stream(web, events())

    @app.post("/api/chat/decision")
    def decide():
        confirmed = _json_body().get("confirm")
        if type(confirmed) is not bool:
            raise ValueError("请选择确认或取消。")
        return stream(g.web, g.web.decide(confirmed))

    @app.post("/api/chat/resume")
    def resume():
        return stream(g.web, g.web.resume())

    @app.get("/api/ocr")
    def ocr():
        return ocr_status()

    @app.route("/api/databases", methods=["GET", "PUT", "POST", "DELETE"])
    def databases():
        web: WebSession = g.web
        with web.lock:
            files = list_local_database_files()
            if request.method == "GET":
                return {"files": [path.name for path in files], "state": web.snapshot()}
            settings = web.settings()
            if request.method == "PUT":
                name = _json_body().get("name")
                selected = next((path for path in files if path.name == name), None)
                if name != "" and selected is None:
                    raise ValueError("请选择列表中的数据库。")
                if selected is not None:
                    ensure_local_database_assets(selected, settings=settings)
                web.select_database(selected)
            elif request.method == "POST":
                if request.mimetype == "multipart/form-data":
                    uploaded = request.files.get("database")
                    if not uploaded or not uploaded.filename:
                        raise ValueError("请选择 SQLite 文件。")
                    selected = import_database(uploaded.filename, uploaded.read(), settings)
                else:
                    name = _json_body().get("name")
                    if not isinstance(name, str) or not name.strip():
                        raise ValueError("请填写数据库名称。")
                    if any(path.stem.casefold() == name.strip().casefold() for path in files):
                        raise FileExistsError
                    selected = create_database(name, settings)
                web.select_database(selected)
                web.notice = f"已连接 {selected.name}，并生成库表结构摘要。"
            else:
                path = web.database
                if path is None or path not in files:
                    raise ValueError("请选择要删除的本地数据库。")
                path.unlink()
                delete_local_database_assets(path)
                web.select_database(None)
                web.notice = "已删除所选数据库并切换至默认库。"
            return {"files": [path.name for path in list_local_database_files()], "state": web.snapshot()}

    @app.post("/api/databases/refresh")
    def refresh():
        web: WebSession = g.web
        with web.lock:
            rebuild_all_local_database_assets(settings=web.settings())
            clear_schema_loader_caches()
            return {"files": [path.name for path in list_local_database_files()], "state": web.snapshot()}

    @app.get("/api/databases/schema")
    def schema():
        with g.web.lock:
            settings = g.web.active_settings()
            catalog = load_schema_catalog(settings.schema_metadata_path, settings.semantic_layer_path)
            return {
                "description": load_schema_document(settings.schema_metadata_path).get("description", ""),
                "tables": [asdict(table) for table in catalog],
            }

    @app.get("/api/databases/table")
    def table():
        name = request.args.get("name")
        limit = request.args.get("limit", type=int)
        if limit is None or not 10 <= limit <= 500:
            raise ValueError("返回行数上限须为 10 至 500。")
        with g.web.lock:
            settings = g.web.active_settings()
            catalog = load_schema_catalog(settings.schema_metadata_path, settings.semantic_layer_path)
            if not any(table.name == name for table in catalog) or name is None:
                raise ValueError("请选择当前数据库中的表。")
            quoted = name.replace('"', '""')
            with closing(sqlite3.connect(f"{settings.database_path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
                cursor = connection.execute(f'SELECT * FROM "{quoted}" LIMIT ?', (limit,))
                return table_data(tuple(column[0] for column in cursor.description), tuple(cursor.fetchall()))

    @app.get("/api/execution")
    def execution():
        with g.web.lock:
            response = g.web.latest
            if response is None:
                return {"details": None}
            return {"details": {
                "analysis": asdict(response.pipeline.analysis),
                "semantic": asdict(response.semantic_interpretation) if response.semantic_interpretation else None,
                "retrievals": [asdict(hit) for hit in response.pipeline.retrievals],
                "draft": asdict(response.draft) if response.draft else None,
                "validation": asdict(response.validation),
                "diagnostics": asdict(response.generation_diagnostics) if response.generation_diagnostics else None,
                "repairs": [asdict(repair) for repair in response.repairs],
                "traces": [asdict(trace) for trace in response.agent_traces],
                "sql": response.final_sql, "prompt": response.prompt,
            }}

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the local NL2SQL web application")
    parser.add_argument("--port", type=int, default=8000)
    create_app().run(host="127.0.0.1", port=parser.parse_args().port)
