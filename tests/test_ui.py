from __future__ import annotations

import unittest

from app.ui import _build_chat_history_export, _format_assistant_message, _make_unique_column_names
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


if __name__ == "__main__":
    unittest.main()
