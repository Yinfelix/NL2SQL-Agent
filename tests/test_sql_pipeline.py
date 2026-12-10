from __future__ import annotations

from dataclasses import replace
import json
import re
import unittest

from nl2sql_agent.app.config import get_settings
from nl2sql_agent.app.orchestrator import NL2SQLOrchestrator
from nl2sql_agent.core.llm_client import LLMCallResult, LLMResponse
from nl2sql_agent.core.sql_validator import SQLValidator


class _PipelineLLM:
    def is_available(self) -> bool:
        return True

    def chat_with_diagnostics(self, system_prompt, user_prompt, **kwargs):
        if "semantic analysis agent" in system_prompt:
            question = self._extract_question(user_prompt, "用户问题:")
            is_album = "专辑" in question
            analysis = {
                "normalized_question": question.lower(),
                "tokens": ["album", "track", "invoiceline"] if is_album else ["customer", "invoice"],
                "intent_tags": ["ranking"],
                "metric_hints": ["购买量" if is_album else "消费金额"],
                "entity_hints": ["专辑" if is_album else "客户"],
                "ambiguous_terms": ["最火"] if is_album else [],
                "time_grain": None,
                "top_k": 5,
                "is_follow_up": False,
                "generation_status": "generate",
                "generation_reason": "AI 分析确认该问题适合转换为 SQL。",
            }
            content = json.dumps(analysis, ensure_ascii=False)
        elif "semantic interpretation agent" in system_prompt:
            question = self._extract_question(user_prompt, "原始问题:")
            question = question.replace("最火", "销量最高").replace("热门", "销量最高")
            content = json.dumps({
                "rewritten_question": question,
                "resolved_metric": "购买量",
                "resolved_entity": "专辑",
                "assumptions": ["以购买量近似衡量热度。"],
                "confidence": 0.9,
            }, ensure_ascii=False)
        elif "SQL generation agent" in system_prompt:
            question = self._extract_question(user_prompt, "用户问题:")
            if "专辑" in question:
                content = (
                    "SELECT a.Title AS AlbumTitle, COUNT(il.InvoiceLineId) AS PurchaseCount, "
                    "SUM(il.UnitPrice * il.Quantity) AS Revenue "
                    "FROM Album a JOIN Track t ON a.AlbumId = t.AlbumId "
                    "JOIN InvoiceLine il ON t.TrackId = il.TrackId "
                    "GROUP BY a.AlbumId ORDER BY PurchaseCount DESC, Revenue DESC LIMIT 5;"
                )
            else:
                content = (
                    "SELECT c.FirstName || ' ' || c.LastName AS CustomerName, "
                    "SUM(i.Total) AS TotalSpent FROM Customer c "
                    "JOIN Invoice i ON c.CustomerId = i.CustomerId "
                    "GROUP BY c.CustomerId ORDER BY TotalSpent DESC LIMIT 5;"
                )
        else:
            content = "AI 已根据查询结果生成摘要。"
        return LLMCallResult(response=LLMResponse(content=content, model="stub-model"))

    @staticmethod
    def _extract_question(prompt: str, marker: str) -> str:
        match = re.search(rf"{re.escape(marker)}\s*(.+)", prompt)
        return match.group(1).splitlines()[0].strip() if match else ""


class SQLPipelineTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        settings = replace(
            get_settings(),
            llm_api_key="test-key",
            llm_model="test-model",
            llm_analysis_model="test-model",
            llm_thinking_model="test-model",
            llm_generation_model="test-model",
            llm_repair_model="test-model",
            llm_answer_model="test-model",
        )
        cls.orchestrator = NL2SQLOrchestrator(settings)
        llm = _PipelineLLM()
        cls.orchestrator.llm_client = llm
        cls.orchestrator.thinking_agent.llm = llm
        cls.orchestrator.answer_agent.llm = llm
        for agent in cls.orchestrator.analysis_agents.values():
            agent.llm = llm
        for agent in cls.orchestrator.generation_agents.values():
            agent.llm = llm
        cls.validator = SQLValidator()

    def test_customer_spend_pipeline_executes(self) -> None:
        response = self.orchestrator.answer_question("消费最高的 5 位客户是谁")

        self.assertIsNotNone(response.draft)
        self.assertTrue(response.validation.is_valid)
        self.assertIsNotNone(response.final_sql)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertTrue(response.execution.succeeded)
        self.assertEqual(response.execution.row_count, 5)
        self.assertIn("Invoice", [hit.table_name for hit in response.pipeline.retrievals])
        self.assertTrue(response.answer_text)
        self.assertTrue(response.agent_traces)
        self.assertTrue(response.stage_updates)
        self.assertEqual(response.stage_updates[0].stage, "analysis")
        self.assertEqual(response.agent_traces[0].agent_name, "analysis_agent")
        self.assertEqual(response.agent_traces[0].strategy, "llm")
        self.assertIsNotNone(response.pipeline.routed_database)
        assert response.pipeline.routed_database is not None
        self.assertEqual(response.pipeline.routed_database.database_id, "chinook")

    def test_ambiguous_album_popularity_question_executes(self) -> None:
        response = self.orchestrator.answer_question("帮我查一下最火的5个专辑")

        self.assertIsNotNone(response.semantic_interpretation)
        assert response.semantic_interpretation is not None
        self.assertIn("销量", response.semantic_interpretation.rewritten_question)
        self.assertTrue(response.validation.is_valid)
        self.assertIsNotNone(response.final_sql)
        assert response.final_sql is not None
        self.assertIn("FROM Album", response.final_sql)
        self.assertIn("InvoiceLine", response.final_sql)
        self.assertTrue(any(update.stage == "generation" for update in response.stage_updates))
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertTrue(response.execution.succeeded)

    def test_golden_queries_match_expected_tables_and_result_shape(self) -> None:
        cases = (
            (
                "消费最高的 5 位客户是谁",
                ("Customer", "Invoice"),
                ("CustomerName", "TotalSpent"),
            ),
            (
                "帮我查一下最火的5个专辑",
                ("Album", "Track", "InvoiceLine"),
                ("AlbumTitle", "PurchaseCount", "Revenue"),
            ),
        )

        for question, expected_tables, expected_columns in cases:
            with self.subTest(question=question):
                response = self.orchestrator.answer_question(question)

                self.assertTrue(response.validation.is_valid)
                self.assertIsNotNone(response.final_sql)
                assert response.final_sql is not None
                self.assertTrue(response.final_sql.upper().startswith("SELECT"))
                for table in expected_tables:
                    self.assertIn(table.lower(), response.final_sql.lower())
                self.assertIn("LIMIT 5", response.final_sql.upper())
                self.assertIsNotNone(response.execution)
                assert response.execution is not None
                self.assertTrue(response.execution.succeeded)
                self.assertEqual(response.execution.row_count, 5)
                for column in expected_columns:
                    self.assertIn(column, response.execution.columns)

    def test_validator_blocks_write_statement(self) -> None:
        result = self.validator.validate("DELETE FROM Customer;")

        self.assertFalse(result.is_valid)
        self.assertIn("只读 SELECT", result.message)

    def test_validator_adds_limit_for_order_by_query(self) -> None:
        result = self.validator.validate("SELECT Name FROM Track ORDER BY UnitPrice DESC")

        self.assertTrue(result.is_valid)
        self.assertIsNotNone(result.normalized_sql)
        assert result.normalized_sql is not None
        self.assertIn("LIMIT 100", result.normalized_sql.upper())


if __name__ == "__main__":
    unittest.main()