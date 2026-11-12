from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.ui import _build_chat_history_export, _format_assistant_message, _llm_failure_guidance, _make_unique_column_names, _validate_sqlite_database
from core.models import NL2SQLResponse, PipelineResult, QueryAnalysis, RoutedDatabase, ValidationResult


class UITestCase(unittest.TestCase):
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
