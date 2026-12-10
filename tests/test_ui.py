from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

from nl2sql_agent.app.main import create_app
from nl2sql_agent.app.web_session import WebSession
from nl2sql_agent.core.llm_client import LLMCallResult, LLMResponse
from nl2sql_agent.core.multi_agent import AgentResponseError
from nl2sql_agent.core.models import SubTaskResult


REQUEST_HEADERS = {"X-NL2SQL-Request": "1"}
QUERY = "消费最高的 5 位客户是谁"


class WebUITestCase(unittest.TestCase):
    def setUp(self) -> None:
        stack = self.enterContext(ExitStack())
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.database_dir = directory / "local"
        for name, path in {
            "LOCAL_DATABASE_DIR": self.database_dir,
            "LOCAL_METADATA_DIR": directory / "metadata",
            "LOCAL_SEMANTIC_DIR": directory / "semantic",
            "LOCAL_EXAMPLES_DIR": directory / "examples",
        }.items():
            stack.enter_context(patch(f"nl2sql_agent.core.local_db_assets.{name}", path))
        stack.enter_context(patch("nl2sql_agent.app.web_support.LOCAL_DATABASE_DIR", self.database_dir))
        stack.enter_context(patch.dict("os.environ", {"NL2SQL_ENABLE_SPIDER_RAG": "false"}))
        api_probe = stack.enter_context(patch("nl2sql_agent.app.web_session.OpenAICompatibleLLM"))
        api_probe.return_value.chat_with_diagnostics.return_value = LLMCallResult(
            LLMResponse("OK", "test-model"),
        )
        self.app = create_app()
        self.app.testing = True
        self.client = self.app.test_client()

    def stream(self, path, **kwargs) -> tuple[list[dict], dict]:
        response = self.client.post(path, headers=REQUEST_HEADERS, buffered=True, **kwargs)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.mimetype, "application/x-ndjson")
        events = [json.loads(line) for line in response.get_data(as_text=True).splitlines()]
        self.assertNotIn("error", [event["event"] for event in events], events)
        self.assertEqual(events[-1]["event"], "state")
        return events[:-1], events[-1]["state"]

    def configure_api(self) -> None:
        response = self.client.put(
            "/api/config",
            json={
                "base_url": "https://api.example.com/v1",
                "model": "test-model",
                "api_key": "test-session-key",
                "timeout": 30,
                "thinking": False,
            },
            headers=REQUEST_HEADERS,
        )
        self.assertEqual(response.status_code, 200, response.json)

    def chat_with_api_ready(self, path: str, **kwargs) -> tuple[list[dict], dict]:
        with patch.object(WebSession, "preflight_api", return_value={"ok": True}):
            return self.stream(path, **kwargs)

    def test_native_entry_and_streamed_query(self) -> None:
        with self.client.get("/") as page:
            self.assertIn("/static/main.js", page.get_data(as_text=True))
            self.assertIn("/static/styles.css", page.get_data(as_text=True))
        for path in ("/static/main.js", "/static/styles.css"):
            with self.client.get(path) as asset:
                self.assertEqual(asset.status_code, 200)
        events, state = self.chat_with_api_ready("/api/chat", json={"question": QUERY, "mode": "dml"})
        self.assertEqual(events[0]["message"]["content"], QUERY)
        self.assertEqual(state["messages"][-1]["failure_type"], "not_configured")
        self.assertEqual(state["messages"][-1]["status"], ["error", "API 连接失败"])
        self.assertIsNone(self.client.get("/api/execution").json["details"])
        self.assertEqual(self.app.test_client().get("/api/state").json["messages"], [])

    def test_api_configuration_is_session_only_and_clearable(self) -> None:
        with patch.dict("os.environ", {
            "DASHSCOPE_API_KEY": "ignored-environment-key", "NL2SQL_TIMEOUT_SECONDS": "not-a-number",
        }):
            initial = self.client.get("/api/state").json["api"]
        self.assertFalse(initial["configured"])
        data = {"base_url": "https://api.example.com/v1/", "model": "test-model", "api_key": "session-key",
                "timeout": 30, "thinking": False}
        for url in ("http://example.com/v1", "https://user:password@example.com/v1", "https://example.com/v1?key=test"):
            with self.subTest(url=url):
                result = self.client.put("/api/config", json={**data, "base_url": url}, headers=REQUEST_HEADERS)
                self.assertEqual(result.status_code, 400)
        self.assertEqual(self.client.put("/api/config", json=data).status_code, 403)
        result = self.client.put("/api/config", json=data, headers=REQUEST_HEADERS)
        self.assertTrue(result.json["api"]["configured"])
        self.assertNotIn("session-key", result.get_data(as_text=True))
        self.assertNotIn("Set-Cookie", result.headers)
        self.assertFalse(self.app.test_client().get("/api/state").json["api"]["configured"])
        with patch("nl2sql_agent.app.web_session.NL2SQLOrchestrator") as build:
            build.return_value.plan_compound.return_value = ["第一步", "第二步"]
            self.stream("/api/chat", json={"question": QUERY, "mode": "auto"})
        configured = build.call_args.args[0]
        self.assertEqual(configured.llm_api_key, "session-key")
        self.assertEqual(configured.llm_generation_model, "test-model")
        self.assertEqual(configured.llm_base_url, "https://api.example.com/v1")
        self.assertFalse(self.client.delete("/api/config", headers=REQUEST_HEADERS).json["api"]["configured"])

    def test_api_connection_test_reports_success_and_failure(self) -> None:
        unconfigured = self.client.post("/api/config/test", headers=REQUEST_HEADERS)
        self.assertEqual(unconfigured.status_code, 502)
        self.assertEqual(unconfigured.json["failure_type"], "not_configured")
        settings = {
            "base_url": "https://api.example.com/v1",
            "model": "test-model",
            "api_key": "test-session-key",
            "timeout": 30,
            "thinking": False,
        }
        self.client.put("/api/config", json=settings, headers=REQUEST_HEADERS)
        with patch("nl2sql_agent.app.web_session.OpenAICompatibleLLM") as client_class:
            client_class.return_value.chat_with_diagnostics.return_value = type(
                "Result", (), {"response": type("LLMResponse", (), {"content": "OK", "model": "test-model"})(),
                                "failure_type": None, "failure_message": None},
            )()
            result = self.client.post("/api/config/test", headers=REQUEST_HEADERS)
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json["ok"])
        self.assertEqual(result.json["message"], "OK")
        self.assertEqual(result.json["model"], "test-model")
        self.assertTrue(result.json["elapsed_ms"] >= 0)

        with patch("nl2sql_agent.app.web_session.OpenAICompatibleLLM") as client_class:
            client_class.return_value.chat_with_diagnostics.return_value = type(
                "Result", (), {"response": None, "failure_type": "request_error",
                                "failure_message": "LLM 连接失败，请检查网络和服务地址。"},
            )()
            failed = self.client.post("/api/config/test", headers=REQUEST_HEADERS)
        self.assertEqual(failed.status_code, 502)
        self.assertFalse(failed.json["ok"])
        self.assertEqual(failed.json["failure_type"], "request_error")

    def test_unconfigured_chat_returns_visible_api_failure_and_skips_pipeline(self) -> None:
        with patch("nl2sql_agent.app.web_session.NL2SQLOrchestrator") as orchestrator:
            events, state = self.stream("/api/chat", json={"question": QUERY, "mode": "dml"})
        self.assertEqual([event["event"] for event in events], ["message", "stage", "message"])
        self.assertEqual(state["messages"][-1]["status"], ["error", "API 连接失败"])
        self.assertEqual(state["messages"][-1]["failure_type"], "not_configured")
        self.assertIn("尚未配置 API Key", state["messages"][-1]["content"])
        orchestrator.assert_not_called()

    def test_preflight_is_cached_per_user_for_five_minutes(self) -> None:
        session = WebSession()
        session.set_api({
            "base_url": "https://api.example.com/v1", "model": "test-model",
            "api_key": "key", "timeout": 30, "thinking": False,
        })
        with (
            patch("nl2sql_agent.app.web_session.monotonic", side_effect=[100, 100, 200, 401, 401, 402, 402]),
            patch("nl2sql_agent.app.web_session.OpenAICompatibleLLM") as client_class,
        ):
            client_class.return_value.chat_with_diagnostics.return_value = LLMCallResult(
                LLMResponse("OK", "test-model"),
            )
            first = session.preflight_api()
            cached = session.preflight_api()
            expired = session.preflight_api()
            session.set_api({
                "base_url": "https://api.example.com/v1", "model": "test-model",
                "api_key": "rotated-key", "timeout": 30, "thinking": False,
            })
            changed_settings = session.preflight_api()
        self.assertTrue(first["ok"])
        self.assertIs(first, cached)
        self.assertTrue(expired["ok"])
        self.assertTrue(changed_settings["ok"])
        self.assertEqual(client_class.return_value.chat_with_diagnostics.call_count, 3)

    def test_failed_preflight_is_cached_and_reason_is_returned(self) -> None:
        session = WebSession()
        session.set_api({
            "base_url": "https://api.example.com/v1", "model": "test-model",
            "api_key": "key", "timeout": 30, "thinking": False,
        })
        with (
            patch("nl2sql_agent.app.web_session.monotonic", side_effect=[100, 100, 200]),
            patch("nl2sql_agent.app.web_session.OpenAICompatibleLLM") as client_class,
        ):
            client_class.return_value.chat_with_diagnostics.return_value = LLMCallResult(
                None, failure_type="request_error", failure_message="LLM 连接失败，请检查网络和服务地址。",
            )
            first = session.preflight_api()
            cached = session.preflight_api()
        self.assertFalse(first["ok"])
        self.assertIs(first, cached)
        self.assertEqual(first["failure_type"], "request_error")
        self.assertIn("连接失败", first["message"])
        self.assertEqual(client_class.return_value.chat_with_diagnostics.call_count, 1)

    def test_invalid_analysis_response_is_exposed_in_chat(self) -> None:
        self.configure_api()

        def fail_analysis(*_args, **_kwargs):
            raise AgentResponseError(
                "analysis", "invalid_json", "missing required fields", '{"generation_status":"generate"}',
            )
            yield

        with (
            patch.object(WebSession, "preflight_api", return_value={"ok": True}),
            patch("nl2sql_agent.app.orchestrator.NL2SQLOrchestrator.plan_compound", return_value=None),
            patch("nl2sql_agent.app.orchestrator.NL2SQLOrchestrator.answer_question_stream", side_effect=fail_analysis),
        ):
            _, state = self.stream("/api/chat", json={"question": QUERY, "mode": "dml"})
        assistant = state["messages"][-1]
        self.assertEqual(assistant["status"], ["error", "AI 响应无效"])
        self.assertEqual(assistant["failure_type"], "invalid_json")
        self.assertIn("analysis", assistant["content"])
        self.assertEqual(assistant["diagnostic"], '{"generation_status":"generate"}')

    def test_history_expansion_uses_white_background(self) -> None:
        styles = (
            Path(__file__).parents[1] / "src" / "nl2sql_agent" / "app" / "static" / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn("#messages > details[open]", styles)
        self.assertIn("background: #fff", styles)

    def test_selected_database_ddl_requires_confirmation_and_cancel(self) -> None:
        created = self.client.post("/api/databases", json={"name": "web_test"}, headers=REQUEST_HEADERS)
        self.assertEqual(created.status_code, 200, created.json)
        path = self.database_dir / "web_test.sqlite"
        question = {"question": "创建表 CourseRecord，包含 course_id INTEGER, course_name TEXT, credit INTEGER", "mode": "ddl"}

        def tables():
            with closing(sqlite3.connect(path)) as connection:
                return connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()

        _, state = self.chat_with_api_ready("/api/chat", json=question)
        self.assertEqual(state["messages"][-1]["failure_type"], "not_configured")
        self.assertIsNone(state["pending"])
        self.assertEqual(tables(), [])
        self.assertEqual(self.client.get("/api/databases/schema").json["tables"], [])
        switched = self.client.put("/api/databases", json={"name": ""}, headers=REQUEST_HEADERS)
        self.assertEqual(switched.json["state"]["messages"], [])

    def test_compound_tasks_resume_without_reexecuting_completed_step(self) -> None:
        self.configure_api()
        first = SubTaskResult(1, "第一步", "", True, "完成")
        failure = SubTaskResult(2, "第二步", "", False, "请重试")
        last = SubTaskResult(2, "第二步", "", True, "完成")
        with (
            patch("nl2sql_agent.app.orchestrator.NL2SQLOrchestrator.plan_compound", return_value=["第一步", "第二步"]),
            patch("nl2sql_agent.app.orchestrator.NL2SQLOrchestrator.execute_compound_stream") as execute,
        ):
            _, pending = self.chat_with_api_ready("/api/chat", json={"question": QUERY, "mode": "auto"})
            self.assertEqual(pending["pending"]["steps"], ["第一步", "第二步"])
            execute.assert_not_called()
            execute.return_value = iter([("step_done", first), ("step_done", failure), ("done", (first, failure))])
            _, stopped = self.stream("/api/chat/decision", json={"confirm": True})
            self.assertEqual(stopped["retry"], 2)
            execute.return_value = iter([("step_done", last), ("done", (first, last))])
            _, complete = self.stream("/api/chat/resume")
            self.assertEqual(execute.call_args.kwargs, {"start_index": 1, "prior_results": (first,)})
            self.assertIsNone(complete["retry"])
            self.assertEqual(len(complete["messages"][-1]["steps"]), 2)

    def test_upload_rejects_non_database_and_accepts_valid_sqlite(self) -> None:
        rejected = self.client.post(
            "/api/databases", data={"database": (io.BytesIO(b"not SQLite"), "invalid.db")}, headers=REQUEST_HEADERS,
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(list(self.database_dir.iterdir()), [])
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute('CREATE TABLE "sample table" (id INTEGER);')
            connection.execute('INSERT INTO "sample table" VALUES (1);')
            content = connection.serialize()
        uploaded = self.client.post(
            "/api/databases", data={"database": (io.BytesIO(content), "sample.db")}, headers=REQUEST_HEADERS,
        )
        self.assertEqual(uploaded.status_code, 200, uploaded.json)
        self.assertEqual(uploaded.json["state"]["database"], "sample.db")
        preview = self.client.get("/api/databases/table", query_string={"name": "sample table", "limit": 50})
        self.assertEqual(preview.json, {"columns": ["id"], "rows": [[1]]})
        deleted = self.client.delete("/api/databases", headers=REQUEST_HEADERS)
        self.assertEqual(deleted.json["files"], [])
        self.assertEqual(deleted.json["state"]["database"], "")

    def test_image_upload_dispatches_ocr_question_with_selected_mode(self) -> None:
        with patch("nl2sql_agent.app.main.image_question", return_value=QUERY) as ocr:
            _, state = self.chat_with_api_ready(
                "/api/chat", data={"image": (io.BytesIO(b"image"), "sample.png"), "mode": "dml"},
            )
        ocr.assert_called_once_with(b"image", "dml")
        self.assertEqual(state["messages"][0]["content"], QUERY)
        self.assertEqual(state["messages"][-1]["failure_type"], "not_configured")
