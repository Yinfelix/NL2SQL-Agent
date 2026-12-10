from __future__ import annotations

import json
import re

import sqlglot
from sqlglot import exp

from nl2sql_agent.core.llm_client import LLMProfile, OpenAICompatibleLLM
from nl2sql_agent.core.models import AgentTrace, ExampleCandidate, GenerationDiagnostics, OPERATION_MODE_DDL, OPERATION_MODE_DML, OPERATION_MODE_QUERY, QueryAnalysis, QueryExecution, RetrievalHit, RoutedDatabase, SQLDraft, SemanticInterpretation, TableProfile
from nl2sql_agent.core.prompt_builder import PromptBuilder


CODE_BLOCK_PATTERN = re.compile(r"^```(?:json|sql)?\s*|\s*```$", re.IGNORECASE)
FENCED_BLOCK_PATTERN = re.compile(r"```(?:[A-Za-z0-9_+-]+)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)


class AgentResponseError(RuntimeError):
    def __init__(self, stage: str, failure_type: str, reason: str, preview: str = ""):
        super().__init__(f"{stage} 阶段响应无效（{failure_type}）：{reason}")
        self.stage = stage
        self.failure_type = failure_type
        self.reason = reason
        self.preview = preview

    @staticmethod
    def response_preview(content: str) -> str:
        return " ".join(content.split())[:300] or "<empty>"


class SemanticThinkingAgent:
    def __init__(self, llm: OpenAICompatibleLLM, prompt_builder: PromptBuilder, profile: LLMProfile):
        self.llm = llm
        self.prompt_builder = prompt_builder
        self.profile = profile

    def interpret(
        self,
        question: str,
        analysis: QueryAnalysis,
        retrievals: tuple[RetrievalHit, ...],
    ) -> tuple[SemanticInterpretation, AgentTrace]:
        if not self.llm.is_available():
            raise AgentResponseError("语义澄清", "not_configured", "未配置可用的 API Key 或模型。")
        prompt = self.prompt_builder.build_thinking_prompt(question, retrievals, analysis)
        result = self.llm.chat_with_diagnostics(
            system_prompt="You are a semantic interpretation agent for ambiguous analytics questions.",
            user_prompt=prompt,
            model=self.profile.model,
            temperature=self.profile.temperature,
            max_tokens=self.profile.max_tokens,
            enable_thinking=self.profile.enable_thinking,
        )
        if result.response is None:
            raise AgentResponseError(
                "语义澄清", result.failure_type or "empty_response",
                result.failure_message or "API 未返回语义解释。",
            )
        interpretation = self._parse_interpretation(result.response.content)
        if interpretation is None:
            raise AgentResponseError(
                "语义澄清", "invalid_json",
                "响应必须是包含有效 rewritten_question、assumptions 和 confidence 的 JSON。",
                AgentResponseError.response_preview(result.response.content),
            )
        return interpretation, AgentTrace(
            "thinking_agent",
            "llm",
            f"已使用 thinking LLM 将问题解释为：{interpretation.rewritten_question}",
        )

    def _parse_interpretation(
        self,
        content: str,
    ) -> SemanticInterpretation | None:
        cleaned = CODE_BLOCK_PATTERN.sub("", content.strip())
        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            return None

        if not isinstance(payload, dict):
            return None
        rewritten_question = str(payload.get("rewritten_question") or "").strip()
        assumptions = payload.get("assumptions")
        confidence = payload.get("confidence")
        if (
            not rewritten_question
            or not isinstance(assumptions, list)
            or any(not isinstance(item, str) for item in assumptions)
            or isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0 <= confidence <= 1
        ):
            return None

        resolved_metric = payload.get("resolved_metric")
        resolved_entity = payload.get("resolved_entity")
        if not isinstance(resolved_metric, str) or not isinstance(resolved_entity, str):
            return None

        return SemanticInterpretation(
            rewritten_question=rewritten_question,
            resolved_metric=resolved_metric.strip(),
            resolved_entity=resolved_entity.strip(),
            assumptions=tuple(item.strip() for item in assumptions if item.strip()),
            confidence=confidence,
        )

class QueryAnalysisAgent:
    def __init__(
        self,
        llm: OpenAICompatibleLLM,
        prompt_builder: PromptBuilder,
        semantic_layer: dict,
        profile: LLMProfile,
    ):
        self.llm = llm
        self.prompt_builder = prompt_builder
        self.semantic_layer = semantic_layer
        self.profile = profile

    def analyze(self, question: str, operation_mode: str = OPERATION_MODE_QUERY) -> tuple[QueryAnalysis, AgentTrace]:
        if not question.strip():
            raise ValueError("问题不能为空。")
        if not self.llm.is_available():
            raise AgentResponseError("问题分析", "not_configured", "未配置可用的 API Key 或模型。")
        prompt = self.prompt_builder.build_analysis_prompt(question, self.semantic_layer, operation_mode=operation_mode)
        result = self.llm.chat_with_diagnostics(
            system_prompt="You are a semantic analysis agent for analytics questions.",
            user_prompt=prompt,
            model=self.profile.model,
            temperature=self.profile.temperature,
            max_tokens=self.profile.max_tokens,
            enable_thinking=self.profile.enable_thinking,
        )
        if result.response is None:
            raise AgentResponseError(
                "问题分析", result.failure_type or "empty_response",
                result.failure_message or "API 未返回结构化分析。",
            )
        analysis = self._parse_analysis(result.response.content, question)
        if analysis is None:
            raise AgentResponseError(
                "问题分析", "invalid_json",
                "响应必须是包含全部规定字段且类型正确的 JSON。",
                AgentResponseError.response_preview(result.response.content),
            )
        detail = (
            f"已使用 analysis LLM 完成结构化分析: tokens={list(analysis.tokens)}, "
            f"intents={list(analysis.intent_tags)}, metrics={list(analysis.metric_hints)}, "
            f"entities={list(analysis.entity_hints)}, ambiguous={list(analysis.ambiguous_terms)}, "
            f"generation_status={analysis.generation_status}"
        )
        return analysis, AgentTrace("analysis_agent", "llm", detail)

    def _parse_analysis(
        self,
        content: str,
        original_question: str,
    ) -> QueryAnalysis | None:
        cleaned = CODE_BLOCK_PATTERN.sub("", content.strip())
        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            return None

        if not isinstance(payload, dict):
            return None

        string_fields = (
            "normalized_question", "generation_reason",
        )
        array_fields = ("tokens", "intent_tags", "metric_hints", "entity_hints", "ambiguous_terms")
        if any(not isinstance(payload.get(field), str) or not payload[field].strip() for field in string_fields):
            return None
        if any(
            not isinstance(payload.get(field), list)
            or any(not isinstance(item, str) for item in payload[field])
            for field in array_fields
        ):
            return None
        if payload.get("time_grain") not in (None, "year", "month", "day"):
            return None
        top_k = payload.get("top_k")
        if top_k is not None and (type(top_k) is not int or top_k <= 0):
            return None
        if type(payload.get("is_follow_up")) is not bool:
            return None
        generation_status = payload.get("generation_status")
        if not isinstance(generation_status, str) or generation_status not in {
            "generate", "unsupported", "irrelevant",
        }:
            return None

        return QueryAnalysis(
            original_question=original_question,
            normalized_question=payload["normalized_question"].strip().lower(),
            tokens=tuple(dict.fromkeys(item.strip().lower() for item in payload["tokens"] if item.strip())),
            intent_tags=tuple(dict.fromkeys(item.strip().lower() for item in payload["intent_tags"] if item.strip())),
            metric_hints=tuple(dict.fromkeys(item.strip().lower() for item in payload["metric_hints"] if item.strip())),
            entity_hints=tuple(dict.fromkeys(item.strip().lower() for item in payload["entity_hints"] if item.strip())),
            ambiguous_terms=tuple(dict.fromkeys(item.strip().lower() for item in payload["ambiguous_terms"] if item.strip())),
            time_grain=payload["time_grain"],
            top_k=top_k,
            is_follow_up=payload["is_follow_up"],
            generation_status=payload["generation_status"],
            generation_reason=payload["generation_reason"].strip(),
        )


class SQLGenerationAgent:
    def __init__(self, llm: OpenAICompatibleLLM, prompt_builder: PromptBuilder, profile: LLMProfile):
        self.llm = llm
        self.prompt_builder = prompt_builder
        self.profile = profile

    def generate(
        self,
        question: str,
        analysis: QueryAnalysis,
        retrievals: tuple[RetrievalHit, ...],
        example_candidates: tuple[ExampleCandidate, ...],
        semantic_interpretation: SemanticInterpretation | None,
        routed_database: RoutedDatabase | None,
        operation_mode: str = OPERATION_MODE_QUERY,
        schema_catalog: tuple[TableProfile, ...] = (),
    ) -> tuple[SQLDraft | None, AgentTrace, str, GenerationDiagnostics | None]:
        prompt = self.prompt_builder.build_generation_prompt(
            question,
            retrievals,
            example_candidates,
            analysis,
            semantic_interpretation,
            routed_database,
            operation_mode,
            schema_catalog,
        )
        if not self.llm.is_available():
            raise AgentResponseError("SQL 生成", "not_configured", "未配置可用的 API Key 或模型。")
        llm_result = self.llm.chat_with_diagnostics(
            system_prompt="You are a careful SQLite SQL generation agent.",
            user_prompt=prompt,
            model=self.profile.model,
            temperature=self.profile.temperature,
            max_tokens=self.profile.max_tokens,
            enable_thinking=self.profile.enable_thinking,
        )
        response = llm_result.response
        if response is None:
            diagnostics = GenerationDiagnostics(
                strategy=llm_result.failure_type or "llm_call_failed",
                message=llm_result.failure_message or "LLM 调用失败，未返回可用内容。",
            )
            return None, AgentTrace(
                "generation_agent",
                llm_result.failure_type or "llm_call_failed",
                llm_result.failure_message or "LLM 调用失败，未返回可用内容。",
            ), prompt, diagnostics
        sanitized_sql = self._sanitize_sql(response.content, operation_mode)
        if sanitized_sql:
            return (
                SQLDraft(
                    sql=sanitized_sql,
                    source="llm_generation_agent",
                    rationale="由 LLM SQL Generation Agent 根据 schema、示例和语义解释生成。",
                    prompt=prompt,
                ),
                AgentTrace("generation_agent", "llm", "已使用 SQL 生成模型生成语句。"),
                prompt,
                None,
            )
        diagnostics = GenerationDiagnostics(
            strategy="llm_invalid_output",
            message="LLM 已返回内容，但清洗后未提取到有效 SQL。",
            raw_response_preview=self._build_preview(response.content),
        )
        detail = self._build_invalid_output_message(response.content, operation_mode)
        return None, AgentTrace("generation_agent", "llm_invalid_output", detail), prompt, diagnostics

    def _build_invalid_output_message(self, content: str, operation_mode: str) -> str:
        if operation_mode == OPERATION_MODE_DML:
            mode_hint = "SELECT / INSERT / UPDATE / DELETE"
        elif operation_mode == OPERATION_MODE_DDL:
            mode_hint = "CREATE / ALTER / DROP"
        else:
            mode_hint = "SELECT / INSERT / UPDATE / DELETE / CREATE / ALTER / DROP"
        preview = " ".join(content.strip().split())[:180] or "<empty>"
        return f"LLM 已返回内容，但清洗后未提取到有效 SQL。当前模式要求输出以 {mode_hint} 开头的单条 SQL。原始返回预览: {preview}"

    def _build_preview(self, content: str) -> str:
        return " ".join(content.strip().split())[:500] or "<empty>"

    def _sanitize_sql(self, content: str, operation_mode: str) -> str:
        candidate_segments = self._extract_candidate_segments(content)
        for segment in candidate_segments:
            extracted_sql = self._extract_first_valid_sql(segment, operation_mode)
            if extracted_sql:
                return extracted_sql
        return ""

    def _extract_candidate_segments(self, content: str) -> list[str]:
        stripped = content.strip()
        if not stripped:
            return []

        segments = [match.strip() for match in FENCED_BLOCK_PATTERN.findall(stripped) if match.strip()]
        segments.append(stripped)
        return segments

    def _extract_first_valid_sql(self, segment: str, operation_mode: str) -> str:
        cleaned = segment.replace("```", " ").strip()
        if operation_mode == OPERATION_MODE_DML:
            keyword_pattern = r"(?:select|insert|update|delete)\b"
        elif operation_mode == OPERATION_MODE_DDL:
            keyword_pattern = r"(?:create|alter|drop)\b"
        else:
            keyword_pattern = r"(?:select|insert|update|delete|create|alter|drop)\b"

        match = re.search(keyword_pattern, cleaned, flags=re.IGNORECASE)
        if match is None:
            return ""

        candidate = cleaned[match.start():].strip()
        normalized_sql = self._normalize_if_valid(candidate, operation_mode)
        if normalized_sql:
            return normalized_sql

        semicolon_positions = [index for index, char in enumerate(candidate) if char == ";"]
        for position in semicolon_positions:
            normalized_sql = self._normalize_if_valid(candidate[: position + 1].strip(), operation_mode)
            if normalized_sql:
                return normalized_sql

        accumulated_lines: list[str] = []
        last_valid = ""
        for line in candidate.splitlines():
            stripped_line = line.strip()
            if not stripped_line:
                continue
            accumulated_lines.append(stripped_line)
            combined = "\n".join(accumulated_lines)
            normalized_sql = self._normalize_if_valid(combined, operation_mode)
            if normalized_sql:
                last_valid = normalized_sql
        return last_valid

    def _normalize_if_valid(self, candidate: str, operation_mode: str) -> str:
        cleaned = candidate.strip()
        if not cleaned:
            return ""
        try:
            statements = sqlglot.parse(cleaned, read="sqlite")
        except sqlglot.errors.ParseError:
            return ""

        if len(statements) != 1:
            return ""
        statement = statements[0]
        if not self._statement_allowed(statement, operation_mode):
            return ""

        normalized_sql = statement.sql(dialect="sqlite")
        if normalized_sql and not normalized_sql.endswith(";"):
            normalized_sql = f"{normalized_sql};"
        return normalized_sql

    def _statement_allowed(self, statement: exp.Expression, operation_mode: str) -> bool:
        if operation_mode == OPERATION_MODE_QUERY:
            return isinstance(statement, exp.Select) or statement.find(exp.Select) is not None
        if operation_mode == OPERATION_MODE_DML:
            return isinstance(statement, (exp.Select, exp.Insert, exp.Update, exp.Delete)) or statement.find(exp.Select) is not None
        if operation_mode == OPERATION_MODE_DDL:
            return isinstance(statement, (exp.Create, exp.Alter, exp.Drop))
        # AUTO and anything else: allow all
        return True

class AnswerAgent:
    def __init__(self, llm: OpenAICompatibleLLM, prompt_builder: PromptBuilder, profile: LLMProfile):
        self.llm = llm
        self.prompt_builder = prompt_builder
        self.profile = profile

    def answer(self, question: str, sql: str, execution: QueryExecution, operation_mode: str = OPERATION_MODE_QUERY) -> tuple[str, AgentTrace]:
        if not self.llm.is_available():
            raise AgentResponseError("回答生成", "not_configured", "未配置可用的 API Key 或模型。")
        if execution.succeeded:
            prompt = self.prompt_builder.build_answer_prompt(question, sql, execution, operation_mode)
        else:
            prompt = (
                f"用户想执行以下操作：{question}\n生成的 SQL：{sql}\n"
                f"执行失败，原始错误信息：{execution.error_message or '未知错误'}\n"
                "请用一句通俗易懂的中文解释失败原因，并给出修正建议。控制在 60 字以内。"
            )
        result = self.llm.chat_with_diagnostics(
            system_prompt=(
                "You are a concise Chinese answer agent for analytics results."
                if execution.succeeded else "你是数据库助教，用简洁中文解释 SQL 执行失败原因并给出修正建议。"
            ),
            user_prompt=prompt,
            model=self.profile.model,
            temperature=0.2,
            max_tokens=self.profile.max_tokens if execution.succeeded else 200,
            enable_thinking=self.profile.enable_thinking if execution.succeeded else False,
        )
        if result.response is None:
            raise AgentResponseError(
                "回答生成", result.failure_type or "empty_response",
                result.failure_message or "API 未返回回答内容。",
            )
        if not result.response.content.strip():
            raise AgentResponseError("回答生成", "empty_content", "AI 返回的回答内容为空。")
        return result.response.content.strip(), AgentTrace(
            "answer_agent", "llm", "已使用 AI 根据执行结果生成回答。",
        )