from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from nl2sql_agent.app.ui import _build_chat_history_export, _format_assistant_message, _llm_failure_guidance, _make_unique_column_names, _validate_sqlite_database
from nl2sql_agent.core.models import NL2SQLResponse, OPERATION_MODE_DDL, PipelineResult, QueryAnalysis, RoutedDatabase, ValidationResult
from nl2sql_agent.paths import ROOT_DIR


class UITestCase(unittest.TestCase):
    def test_navigation_keeps_chat_and_mode_between_pages(self) -> None:
        app = AppTest.from_file(
            str(ROOT_DIR / "src" / "nl2sql_agent" / "app" / "main.py"), default_timeout=15
        ).run()
        self.assertFalse(app.exception)
        self.assertFalse(app.session_state["sidebar_open"])
        self.assertEqual(app.session_state["active_page"], "对话记录")
        history = list(app.session_state["chat_history"])

        app.button(key="sidebar_toggle").click().run()
        self.assertTrue(app.session_state["sidebar_open"])
        app.selectbox(key="chat_mode_selector").select("结构修改").run()
        self.assertIn("输入结构修改", app.chat_input(key="question_input").placeholder)

        app.button(key="nav_数据库资源管理").click().run()
        self.assertFalse(app.exception)
        self.assertEqual([tab.label for tab in app.tabs], ["数据库", "库表结构", "表数据", "执行详情"])
        self.assertEqual(len(app.chat_input), 0)
        self.assertTrue(app.selectbox(key="database_selector").options)
        self.assertFalse(any("OCR 配置引导" in item.value for item in app.markdown))

        app.button(key="nav_帮助").click().run()
        self.assertFalse(app.exception)
        self.assertTrue(any("OCR 配置引导" in item.value for item in app.markdown))
        self.assertEqual(len(app.tabs), 0)
        self.assertEqual(len(app.chat_input), 0)

        app.button(key="nav_对话记录").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["chat_history"], history)
        self.assertEqual(app.selectbox(key="chat_mode_selector").value, "结构修改")
        self.assertEqual(app.session_state["operation_mode"], OPERATION_MODE_DDL)

    def test_composer_dispatches_question_with_selected_mode(self) -> None:
        app = AppTest.from_file(
            str(ROOT_DIR / "src" / "nl2sql_agent" / "app" / "main.py"), default_timeout=15
        ).run()
        app.selectbox(key="chat_mode_selector").select("结构修改").run()
        with patch("nl2sql_agent.app.ui._handle_user_question") as handle_question:
            app.chat_input(key="question_input").set_value("创建课程表").run()
        self.assertFalse(app.exception)
        handle_question.assert_called_once()
        self.assertEqual(handle_question.call_args.args[1:], ("创建课程表", OPERATION_MODE_DDL))

    def test_composer_dispatches_image_with_selected_mode(self) -> None:
        app = AppTest.from_file(
            str(ROOT_DIR / "src" / "nl2sql_agent" / "app" / "main.py"), default_timeout=15
        ).run()
        app.selectbox(key="chat_mode_selector").select("结构修改").run()
        image = object()
        with (
            patch("nl2sql_agent.app.ui.st.file_uploader", side_effect=[image, None]),
            patch("nl2sql_agent.app.ui._handle_image_input") as handle_image,
        ):
            app.run()
        self.assertFalse(app.exception)
        handle_image.assert_called_once()
        self.assertIs(handle_image.call_args.args[0], image)
        self.assertEqual(handle_image.call_args.args[2], OPERATION_MODE_DDL)
        self.assertEqual(app.session_state["image_upload_counter"], 1)

    def test_make_unique_column_names_for_join_result(self) -> None:
        columns = ["id", "name", "country", "id", "customer_id", "amount", "year"]

        unique_columns = _make_unique_column_names(columns)

        self.assertEqual(
            unique_columns,
            ["id", "name", "country", "id_2", "customer_id", "amount", "year"],
        )

    def test_assistant_message_shows_routing_and_row_limit_context(self) -> None:
        response = NL2SQLResponse(
            pipeline=PipelineResult(
                analysis=QueryAnalysis(original_question="问题", normalized_question="问题", tokens=()),
                retrievals=(),
                example_candidates=(),
                routed_database=RoutedDatabase(
                    database_id="demo",
                    display_name="<Demo>",
                    reason="test",
                ),
            ),
            prompt="",
            draft=None,
            validation=ValidationResult(is_valid=True, message="ok"),
            answer_text="查询完成",
        )

        message = _format_assistant_message(response)

        self.assertIn("数据库：&lt;Demo&gt;", message)
        self.assertIn("候选表：无", message)
        self.assertIn("自动限制为 100 行", message)

    def test_chat_history_export_keeps_user_and_assistant_messages(self) -> None:
        exported = _build_chat_history_export(
            [
                {"role": "user", "content": "查一下客户"},
                {"role": "assistant", "content": "查询完成"},
            ]
        )

        self.assertIn("用户：\n查一下客户", exported)
        self.assertIn("助手：\n查询完成", exported)

    def test_sqlite_upload_validation_checks_header_and_integrity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "valid.sqlite"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute("CREATE TABLE sample (id INTEGER)")
            finally:
                connection.close()

            _validate_sqlite_database(database_path)

            invalid_path = Path(directory) / "invalid.sqlite"
            invalid_path.write_bytes(b"not a database")
            with self.assertRaisesRegex(ValueError, "不是有效的 SQLite"):
                _validate_sqlite_database(invalid_path)

    def test_llm_failure_guidance_distinguishes_common_failures(self) -> None:
        timeout_hint = _llm_failure_guidance("request_error", "connect timeout")
        auth_hint = _llm_failure_guidance("request_error", "401 unauthorized")
        setup_hint = _llm_failure_guidance("not_configured", "missing key")

        self.assertIn("NL2SQL_TIMEOUT_SECONDS", timeout_hint)
        self.assertIn("API Key", auth_hint)
        self.assertIn("NL2SQL_API_KEY", setup_hint)


if __name__ == "__main__":
    unittest.main()
