from __future__ import annotations

import sqlite3
import tempfile
import unittest
from dataclasses import replace
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nl2sql_agent.app.config import get_settings
from nl2sql_agent.app.orchestrator import NL2SQLOrchestrator
from nl2sql_agent.core.local_db_assets import build_local_database_assets, delete_local_database_assets
from nl2sql_agent.core.llm_client import LLMCallResult, LLMResponse
from nl2sql_agent.core.multi_agent import AgentResponseError
from nl2sql_agent.core.models import AgentTrace, GenerationDiagnostics, OPERATION_MODE_AUTO, OPERATION_MODE_DDL, OPERATION_MODE_DML, QueryExecution, SQLDraft, SubTaskResult
from nl2sql_agent.core.query_analyzer import QueryAnalyzer
from nl2sql_agent.core.sql_validator import SQLValidator


class _StubGenerationAgent:
    def __init__(self, sql: str) -> None:
        self.sql = sql

    def generate(self, *args, **kwargs):
        draft = SQLDraft(
            sql=self.sql,
            source="stub",
            rationale="测试中直接注入预期 SQL。",
            prompt="stub prompt",
        )
        return draft, AgentTrace("generation_agent", "stub", self.sql), "stub prompt", None


class _FailingGenerationAgent:
    def __init__(self, strategy: str, detail: str) -> None:
        self.strategy = strategy
        self.detail = detail

    def generate(self, *args, **kwargs):
        diagnostics = GenerationDiagnostics(strategy=self.strategy, message=self.detail)
        return None, AgentTrace("generation_agent", self.strategy, self.detail), "stub prompt", diagnostics


class _StubLLM:
    def __init__(self, content: str) -> None:
        self.content = content

    def is_available(self) -> bool:
        return True

    def chat_with_diagnostics(self, *args, **kwargs):
        return LLMCallResult(response=LLMResponse(content=self.content, model="stub-model"))


class _PipelineLLM(_StubLLM):
    def __init__(self) -> None:
        super().__init__("")

    def chat_with_diagnostics(self, system_prompt, user_prompt, **kwargs):
        if "任务规划器" in system_prompt:
            content = "SINGLE"
        elif "semantic analysis agent" in system_prompt:
            question = self._extract_question(user_prompt, "用户问题:")
            analysis = QueryAnalyzer().analyze(question).__dict__.copy()
            analysis["generation_reason"] = analysis["generation_reason"] or "AI 分析确认进入 SQL 流程。"
            content = json.dumps(analysis, ensure_ascii=False)
        elif "semantic interpretation agent" in system_prompt:
            question = self._extract_question(user_prompt, "原始问题:")
            content = json.dumps({
                "rewritten_question": question,
                "resolved_metric": "",
                "resolved_entity": "",
                "assumptions": [],
                "confidence": 0.9,
            }, ensure_ascii=False)
        elif "SQL generation agent" in system_prompt:
            question = self._extract_question(user_prompt, "用户问题:")
            content = self._generate_sql(question)
        elif "SQL 类型: create" in user_prompt or "SQL 类型: alter" in user_prompt:
            content = "数据库结构已更新"
        else:
            content = "影响 1 行数据"
        return LLMCallResult(response=LLMResponse(content=content, model="stub-model"))

    @staticmethod
    def _extract_question(prompt: str, marker: str) -> str:
        match = re.search(rf"{re.escape(marker)}\s*(.+)", prompt)
        return match.group(1).splitlines()[0].strip() if match else ""

    @staticmethod
    def _generate_sql(question: str) -> str:
        if "有多少条记录" in question:
            return "SELECT COUNT(*) FROM Student;"
        if "新增一条记录" in question:
            return "INSERT INTO Student(student_id, name, class_name) VALUES ('S1002', '李青', '软工2302');"
        if "更新 Student 表" in question:
            return "UPDATE Student SET class_name = '软工2401' WHERE student_id = 'S1001';"
        if "创建表 CourseRecord" in question:
            return "CREATE TABLE CourseRecord (course_id INTEGER, course_name TEXT, credit INTEGER);"
        if "新增字段 nickname" in question:
            return "ALTER TABLE Student ADD COLUMN nickname TEXT;"
        return "SELECT * FROM Student;"


class OperationModePipelineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "school.sqlite"
        self._create_test_database(self.database_path)
        asset_paths = build_local_database_assets(self.database_path)
        settings = replace(
            get_settings(),
            database_path=self.database_path,
            schema_metadata_path=asset_paths["metadata"],
            semantic_layer_path=asset_paths["semantic"],
            demo_questions_path=asset_paths["examples"],
            enable_spider_rag=False,
            llm_api_key="test-key",
            llm_model="test-model",
            llm_analysis_model="test-model",
            llm_thinking_model="test-model",
            llm_generation_model="test-model",
            llm_repair_model="test-model",
            llm_answer_model="test-model",
        )
        self.orchestrator = NL2SQLOrchestrator(settings)
        self.llm = _PipelineLLM()
        self.orchestrator.llm_client = self.llm
        self.orchestrator.thinking_agent.llm = self.llm
        self.orchestrator.answer_agent.llm = self.llm
        for agent in self.orchestrator.analysis_agents.values():
            agent.llm = self.llm
        for agent in self.orchestrator.generation_agents.values():
            agent.llm = self.llm
        self.validator = SQLValidator()

    def tearDown(self) -> None:
        delete_local_database_assets(self.database_path)
        self.temp_dir.cleanup()

    def test_dml_insert_executes_successfully(self) -> None:
        self.orchestrator.generation_agents[self.orchestrator.default_database_id] = _StubGenerationAgent(
            "INSERT INTO Student(student_id, name, class_name) VALUES ('S1002', '李青', '软工2302');"
        )

        response = self.orchestrator.answer_question(
            "向 Student 表新增一条学生记录，学号 S1002，姓名 李青，班级 软工2302",
            operation_mode=OPERATION_MODE_DML,
        )

        self.assertTrue(response.validation.is_valid)
        self.assertEqual(response.validation.statement_type, "insert")
        self.assertEqual(response.operation_mode, OPERATION_MODE_DML)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertTrue(response.execution.succeeded)
        self.assertEqual(response.execution.statement_type, "insert")
        self.assertEqual(response.execution.affected_rows, 1)
        self.assertIn("影响 1 行数据", response.answer_text)

        connection = sqlite3.connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT student_id, name, class_name FROM Student WHERE student_id = 'S1002'"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row, ("S1002", "李青", "软工2302"))

    def test_ddl_create_table_executes_successfully(self) -> None:
        self.orchestrator.generation_agents[self.orchestrator.default_database_id] = _StubGenerationAgent(
            "CREATE TABLE Course (course_id TEXT PRIMARY KEY, course_name TEXT NOT NULL, credit INTEGER NOT NULL);"
        )

        response = self.orchestrator.answer_question(
            "创建一张课程表，包含课程编号、课程名、学分",
            operation_mode=OPERATION_MODE_DDL,
        )

        self.assertTrue(response.validation.is_valid)
        self.assertEqual(response.validation.statement_type, "create")
        self.assertEqual(response.operation_mode, OPERATION_MODE_DDL)
        self.assertIsNotNone(response.execution_confirmation)
        assert response.execution_confirmation is not None
        self.assertTrue(response.execution_confirmation.required)
        self.assertFalse(response.execution_confirmation.confirmed)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertFalse(response.execution.succeeded)
        self.assertEqual(response.execution.statement_type, "create")
        self.assertIn("二次确认", response.answer_text)

        confirmed_response = self.orchestrator.confirm_ddl_response(response)

        self.assertIsNotNone(confirmed_response.execution_confirmation)
        assert confirmed_response.execution_confirmation is not None
        self.assertTrue(confirmed_response.execution_confirmation.confirmed)
        self.assertIsNotNone(confirmed_response.execution)
        assert confirmed_response.execution is not None
        self.assertTrue(confirmed_response.execution.succeeded)
        self.assertEqual(confirmed_response.execution.statement_type, "create")
        self.assertIn("数据库结构", confirmed_response.answer_text)

        connection = sqlite3.connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='Course'"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row, ("Course",))

    def test_validator_enforces_operation_mode_boundaries(self) -> None:
        dml_result = self.validator.validate(
            "INSERT INTO Student(student_id, name, class_name) VALUES ('S1003', '王晨', '软工2301');",
            operation_mode=OPERATION_MODE_DML,
        )
        ddl_result = self.validator.validate(
            "CREATE TABLE Demo (id INTEGER PRIMARY KEY);",
            operation_mode=OPERATION_MODE_DDL,
        )
        invalid_result = self.validator.validate(
            "CREATE TABLE Demo (id INTEGER PRIMARY KEY);",
            operation_mode=OPERATION_MODE_DML,
        )

        self.assertTrue(dml_result.is_valid)
        self.assertEqual(dml_result.statement_type, "insert")
        self.assertTrue(ddl_result.is_valid)
        self.assertEqual(ddl_result.statement_type, "create")
        self.assertFalse(invalid_result.is_valid)
        self.assertIn("DML 模式", invalid_result.message)

    def test_non_chinook_schema_rule_generates_count_query(self) -> None:
        response = self.orchestrator.answer_question(
            "Student 表有多少条记录",
            operation_mode=OPERATION_MODE_DML,
        )

        self.assertIsNotNone(response.draft)
        assert response.draft is not None
        self.assertEqual(response.draft.source, "llm_generation_agent")
        self.assertIn("COUNT(*)", response.draft.sql.upper())
        self.assertIn("FROM Student", response.draft.sql)
        self.assertTrue(response.validation.is_valid)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertTrue(response.execution.succeeded)
        self.assertEqual(response.execution.rows[0][0], 1)

    def test_non_chinook_schema_rule_generates_insert(self) -> None:
        response = self.orchestrator.answer_question(
            "向 Student 表新增一条记录，student_id = S1002，name = 李青，class_name = 软工2302",
            operation_mode=OPERATION_MODE_DML,
        )

        self.assertIsNotNone(response.draft)
        assert response.draft is not None
        self.assertEqual(response.draft.source, "llm_generation_agent")
        self.assertIn("INSERT INTO Student", response.draft.sql)
        self.assertTrue(response.validation.is_valid)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertTrue(response.execution.succeeded)

        connection = sqlite3.connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT student_id, name, class_name FROM Student WHERE student_id = 'S1002'"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row, ("S1002", "李青", "软工2302"))

    def test_non_chinook_schema_rule_generates_update(self) -> None:
        response = self.orchestrator.answer_question(
            "更新 Student 表，class_name = 软工2401，其中 student_id = S1001",
            operation_mode=OPERATION_MODE_DML,
        )

        self.assertIsNotNone(response.draft)
        assert response.draft is not None
        self.assertEqual(response.draft.source, "llm_generation_agent")
        self.assertIn("UPDATE Student", response.draft.sql)
        self.assertTrue(response.validation.is_valid)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertTrue(response.execution.succeeded)

        connection = sqlite3.connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT class_name FROM Student WHERE student_id = 'S1001'"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row, ("软工2401",))

    def test_generic_create_table_with_english_name(self) -> None:
        response = self.orchestrator.answer_question(
            "创建表 CourseRecord，包含 course_id INTEGER, course_name TEXT, credit INTEGER",
            operation_mode=OPERATION_MODE_DDL,
        )

        self.assertIsNotNone(response.draft)
        assert response.draft is not None
        self.assertEqual(response.draft.source, "llm_generation_agent")
        self.assertIn("CREATE TABLE CourseRecord", response.draft.sql)
        self.assertTrue(response.validation.is_valid)
        self.assertIsNotNone(response.execution_confirmation)
        assert response.execution_confirmation is not None
        self.assertTrue(response.execution_confirmation.required)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertFalse(response.execution.succeeded)

        confirmed_response = self.orchestrator.confirm_ddl_response(response)
        self.assertIsNotNone(confirmed_response.execution)
        assert confirmed_response.execution is not None
        self.assertTrue(confirmed_response.execution.succeeded)

        connection = sqlite3.connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='CourseRecord'"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row, ("CourseRecord",))

    def test_generic_add_column_with_english_name(self) -> None:
        response = self.orchestrator.answer_question(
            "给 Student 表新增字段 nickname TEXT",
            operation_mode=OPERATION_MODE_DDL,
        )

        self.assertIsNotNone(response.draft)
        assert response.draft is not None
        self.assertEqual(response.draft.source, "llm_generation_agent")
        self.assertIn("ALTER TABLE Student ADD COLUMN nickname TEXT", response.draft.sql)
        self.assertTrue(response.validation.is_valid)
        self.assertIsNotNone(response.execution_confirmation)
        assert response.execution_confirmation is not None
        self.assertTrue(response.execution_confirmation.required)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertFalse(response.execution.succeeded)

        confirmed_response = self.orchestrator.confirm_ddl_response(response)
        self.assertIsNotNone(confirmed_response.execution)
        assert confirmed_response.execution is not None
        self.assertTrue(confirmed_response.execution.succeeded)

        connection = sqlite3.connect(self.database_path)
        try:
            columns = [row[1] for row in connection.execute("PRAGMA table_info(Student)").fetchall()]
        finally:
            connection.close()
        self.assertIn("nickname", columns)

    def test_generation_extracts_sql_from_wrapped_llm_output(self) -> None:
        generation_agent = self.orchestrator.generation_agents[self.orchestrator.default_database_id]
        generation_agent.llm = _StubLLM(
            "下面是可执行 SQL：\n```sql\nCREATE TABLE WrappedCourse (course_id INTEGER PRIMARY KEY, course_name TEXT);\n```\n说明：如需更多字段可继续扩展。"
        )

        response = self.orchestrator.answer_question(
            "创建一张课程表，包含英文表名 WrappedCourse 和字段 course_id INTEGER, course_name TEXT",
            operation_mode=OPERATION_MODE_DDL,
        )

        self.assertIsNotNone(response.draft)
        assert response.draft is not None
        self.assertEqual(response.draft.source, "llm_generation_agent")
        self.assertIn("CREATE TABLE WrappedCourse", response.draft.sql)
        self.assertIsNone(response.generation_diagnostics)
        self.assertTrue(response.validation.is_valid)
        self.assertIsNotNone(response.execution_confirmation)
        assert response.execution_confirmation is not None
        self.assertTrue(response.execution_confirmation.required)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertFalse(response.execution.succeeded)

        confirmed_response = self.orchestrator.confirm_ddl_response(response)
        self.assertIsNotNone(confirmed_response.execution)
        assert confirmed_response.execution is not None
        self.assertTrue(confirmed_response.execution.succeeded)

    def test_invalid_ai_generation_does_not_use_rule_sql(self) -> None:
        generation_agent = self.orchestrator.generation_agents[self.orchestrator.default_database_id]
        generation_agent.llm = _StubLLM("无法生成 SQL")

        response = self.orchestrator.answer_question(
            "创建一张课程表，包含课程编号、课程名、学分",
            operation_mode=OPERATION_MODE_DDL,
        )

        self.assertIsNone(response.draft)
        self.assertFalse(response.validation.is_valid)
        self.assertIsNotNone(response.generation_diagnostics)
        assert response.generation_diagnostics is not None
        self.assertEqual(response.generation_diagnostics.strategy, "llm_invalid_output")
        self.assertEqual([update.stage for update in response.stage_updates], ["analysis", "thinking", "generation"])

    def test_unsupported_request_stops_before_generation(self) -> None:
        response = self.orchestrator.answer_question(
            "删除一整个数据库",
            operation_mode=OPERATION_MODE_DDL,
        )

        self.assertIsNone(response.draft)
        self.assertFalse(response.validation.is_valid)
        self.assertIn("数据库级管理", response.validation.message)
        self.assertEqual([update.stage for update in response.stage_updates], ["analysis", "analysis_decision"])
        self.assertIsNone(response.generation_diagnostics)

    def test_ddl_waits_for_confirmation_before_execution(self) -> None:
        self.orchestrator.generation_agents[self.orchestrator.default_database_id] = _StubGenerationAgent(
            "DROP TABLE Student;"
        )

        response = self.orchestrator.answer_question(
            "删除 Student 表",
            operation_mode=OPERATION_MODE_DDL,
        )

        self.assertTrue(response.validation.is_valid)
        self.assertEqual(response.validation.statement_type, "drop")
        self.assertEqual([update.stage for update in response.stage_updates], ["analysis", "thinking", "generation", "validation", "confirmation"])
        self.assertIsNotNone(response.execution_confirmation)
        assert response.execution_confirmation is not None
        self.assertTrue(response.execution_confirmation.required)
        self.assertFalse(response.execution_confirmation.confirmed)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertFalse(response.execution.succeeded)

        connection = sqlite3.connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='Student'"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row, ("Student",))

    def test_auto_mode_ddl_waits_for_confirmation_before_execution(self) -> None:
        self.orchestrator.generation_agents[self.orchestrator.default_database_id] = _StubGenerationAgent(
            "CREATE TABLE AutoCourse (course_id INTEGER PRIMARY KEY);"
        )

        response = self.orchestrator.answer_question(
            "创建 AutoCourse 表",
            operation_mode=OPERATION_MODE_AUTO,
        )

        self.assertTrue(response.validation.is_valid)
        self.assertEqual(response.validation.statement_type, "create")
        self.assertIsNotNone(response.execution_confirmation)
        assert response.execution_confirmation is not None
        self.assertTrue(response.execution_confirmation.required)
        self.assertFalse(response.execution_confirmation.confirmed)
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertFalse(response.execution.succeeded)

        confirmed_response = self.orchestrator.confirm_ddl_response(response)
        self.assertIsNotNone(confirmed_response.execution)
        assert confirmed_response.execution is not None
        self.assertTrue(confirmed_response.execution.succeeded)

    def test_compound_stream_resumes_after_completed_steps(self) -> None:
        prior_result = SubTaskResult(
            index=1,
            description="第一步",
            sql="CREATE TABLE FirstStep (id INTEGER)",
            succeeded=True,
            message="完成",
            statement_type="create",
        )
        response = SimpleNamespace(
            execution=QueryExecution(succeeded=True, sql="SELECT 1", statement_type="select"),
            final_sql="SELECT 1",
            answer_text="完成",
        )

        with patch.object(self.orchestrator, "execute_subtask", return_value=response) as execute_subtask:
            events = list(
                self.orchestrator.execute_compound_stream(
                    "复合任务",
                    ["第一步", "第二步", "第三步"],
                    OPERATION_MODE_DDL,
                    start_index=1,
                    prior_results=(prior_result,),
                )
            )

        execute_subtask.assert_any_call("第二步", OPERATION_MODE_DDL)
        execute_subtask.assert_any_call("第三步", OPERATION_MODE_DDL)
        done_results = next(payload for event_type, payload in events if event_type == "done")
        self.assertEqual([result.index for result in done_results], [1, 2, 3])
        self.assertEqual(done_results[0], prior_result)

    def test_generation_failure_short_circuits_after_generation(self) -> None:
        self.orchestrator.generation_agents[self.orchestrator.default_database_id] = _FailingGenerationAgent(
            "request_error",
            "LLM 调用失败: connect timeout",
        )

        response = self.orchestrator.answer_question(
            "创建一张课程表，包含课程编号、课程名、学分",
            operation_mode=OPERATION_MODE_DDL,
        )

        self.assertIsNone(response.draft)
        self.assertFalse(response.validation.is_valid)
        self.assertEqual(response.validation.message, "LLM 调用失败: connect timeout")
        self.assertIsNotNone(response.generation_diagnostics)
        assert response.generation_diagnostics is not None
        self.assertEqual(response.generation_diagnostics.strategy, "request_error")
        self.assertEqual(response.generation_diagnostics.message, "LLM 调用失败: connect timeout")
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertFalse(response.execution.succeeded)
        self.assertEqual(response.execution.error_message, "LLM 调用失败: connect timeout")
        self.assertEqual([update.stage for update in response.stage_updates], ["analysis", "thinking", "generation"])
        self.assertEqual(response.answer_text, "LLM 调用失败: connect timeout")

    def test_validation_failure_short_circuits_without_repair(self) -> None:
        self.orchestrator.generation_agents[self.orchestrator.default_database_id] = _StubGenerationAgent(
            "SELECT * FROM Student;"
        )

        response = self.orchestrator.answer_question(
            "创建一张课程表，包含课程编号、课程名、学分",
            operation_mode=OPERATION_MODE_DDL,
        )

        self.assertIsNotNone(response.draft)
        self.assertFalse(response.validation.is_valid)
        self.assertIn("DDL 模式", response.validation.message)
        self.assertIsNone(response.generation_diagnostics)
        self.assertEqual([update.stage for update in response.stage_updates], ["analysis", "thinking", "generation", "validation"])
        self.assertEqual(response.repairs, ())
        self.assertIsNotNone(response.execution)
        assert response.execution is not None
        self.assertFalse(response.execution.succeeded)
        self.assertEqual(response.execution.error_message, response.validation.message)

    def test_orchestrator_requires_ai_configuration(self) -> None:
        settings = replace(
            get_settings(),
            llm_api_key="",
            llm_model="",
            llm_analysis_model="",
            llm_thinking_model="",
            llm_generation_model="",
            llm_repair_model="",
            llm_answer_model="",
        )

        with self.assertRaises(AgentResponseError) as raised:
            NL2SQLOrchestrator(settings)

        self.assertEqual(raised.exception.failure_type, "not_configured")

    @staticmethod
    def _create_test_database(database_path: Path) -> None:
        connection = sqlite3.connect(database_path)
        try:
            connection.executescript(
                """
                CREATE TABLE Student (
                    student_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    class_name TEXT NOT NULL
                );

                INSERT INTO Student(student_id, name, class_name)
                VALUES ('S1001', '张敏', '软工2301');
                """
            )
            connection.commit()
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
