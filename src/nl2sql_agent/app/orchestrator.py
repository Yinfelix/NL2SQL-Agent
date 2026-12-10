from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterator

from nl2sql_agent.app.config import Settings
from nl2sql_agent.core.database_registry import load_database_registry
from nl2sql_agent.core.database_router import DatabaseRouteError, DatabaseRouter
from nl2sql_agent.core.example_retriever import ExampleRetriever
from nl2sql_agent.core.llm_client import LLMProfile, OpenAICompatibleLLM
from nl2sql_agent.core.models import AgentTrace, ExampleCandidate, ExecutionConfirmation, NL2SQLResponse, OPERATION_MODE_AUTO, OPERATION_MODE_DDL, OPERATION_MODE_DML, OPERATION_MODE_QUERY, PipelineResult, QueryExecution, SemanticInterpretation, StageUpdate, SubTaskResult, ValidationResult
from nl2sql_agent.core.multi_agent import AgentResponseError, AnswerAgent, QueryAnalysisAgent, SQLGenerationAgent, SemanticThinkingAgent
from nl2sql_agent.core.prompt_builder import PromptBuilder
from nl2sql_agent.core.query_analyzer import QueryAnalyzer
from nl2sql_agent.core.schema_retriever import SchemaRetriever
from nl2sql_agent.core.sql_executor import SQLiteExecutor
from nl2sql_agent.core.sql_validator import SQLValidator


@dataclass
class NL2SQLOrchestrator:
    settings: Settings

    def __post_init__(self) -> None:
        self.llm_client = OpenAICompatibleLLM(
            api_key=self.settings.llm_api_key,
            base_url=self.settings.llm_base_url,
            model=self.settings.llm_model,
            timeout_seconds=self.settings.llm_timeout_seconds,
            enable_thinking=self.settings.llm_enable_thinking,
        )
        if not self.llm_client.is_available():
            raise AgentResponseError("API 连接", "not_configured", "请先配置可用的 API Key、服务地址和模型。")
        self.prompt_builder = PromptBuilder()
        self.database_registry = load_database_registry(self.settings)
        self.default_database_id = "chinook" if "chinook" in self.database_registry else next(iter(self.database_registry))
        self.database_router = DatabaseRouter(self.database_registry, self.default_database_id)
        self.router_seed_analyzer = QueryAnalyzer()
        self.example_retriever = ExampleRetriever(self.database_registry)
        self.sql_validator = SQLValidator()
        self.thinking_agent = SemanticThinkingAgent(
            self.llm_client,
            self.prompt_builder,
            LLMProfile(
                model=self.settings.llm_thinking_model,
                temperature=0.2,
                max_tokens=10240,
                enable_thinking=self.settings.llm_enable_thinking,
            ),
        )
        self.answer_agent = AnswerAgent(
            self.llm_client,
            self.prompt_builder,
            LLMProfile(
                model=self.settings.llm_answer_model,
                temperature=0.2,
                max_tokens=10240,
                enable_thinking=False,
            ),
        )
        self.schema_retrievers: dict[str, SchemaRetriever] = {}
        self.analysis_agents: dict[str, QueryAnalysisAgent] = {}
        self.generation_agents: dict[str, SQLGenerationAgent] = {}
        self.executors: dict[str, SQLiteExecutor] = {}

        for database_id, context in self.database_registry.items():
            retriever = SchemaRetriever(context.schema_catalog, context.semantic_layer)

            self.schema_retrievers[database_id] = retriever
            self.analysis_agents[database_id] = QueryAnalysisAgent(
                self.llm_client,
                self.prompt_builder,
                context.semantic_layer,
                LLMProfile(
                    model=self.settings.llm_analysis_model,
                    temperature=0.1,
                    max_tokens=10240,
                    enable_thinking=self.settings.llm_enable_thinking,
                ),
            )
            self.generation_agents[database_id] = SQLGenerationAgent(
                self.llm_client,
                self.prompt_builder,
                LLMProfile(
                    model=self.settings.llm_generation_model,
                    temperature=0.0,
                    max_tokens=10240,
                    enable_thinking=False,
                ),
            )
            if context.profile.database_path is not None and context.profile.database_path.exists() and context.profile.dialect == "sqlite":
                self.executors[database_id] = SQLiteExecutor(context.profile.database_path)

    def inspect_question(self, question: str, operation_mode: str = OPERATION_MODE_QUERY) -> PipelineResult:
        pipeline, _ = self._prepare_pipeline(question, operation_mode)
        return pipeline

    def _prepare_pipeline(self, question: str, operation_mode: str = OPERATION_MODE_QUERY) -> tuple[PipelineResult, AgentTrace]:
        try:
            routed_database = self.database_router.route(question, self.router_seed_analyzer.analyze(question))
        except DatabaseRouteError as error:
            raise AgentResponseError("数据库路由", "no_match", str(error)) from error
        analysis_agent = self.analysis_agents[routed_database.database_id]
        schema_retriever = self.schema_retrievers[routed_database.database_id]

        analysis, analysis_trace = analysis_agent.analyze(question, operation_mode)
        retrievals = schema_retriever.retrieve(question, analysis.tokens, analysis=analysis)
        example_candidates = self.example_retriever.retrieve(question, analysis, routed_database.database_id, limit=8)
        pipeline = PipelineResult(
            analysis=analysis,
            retrievals=retrievals,
            example_candidates=example_candidates,
            routed_database=routed_database,
            operation_mode=operation_mode,
        )
        return pipeline, self._build_analysis_trace(analysis_trace, pipeline)

    def answer_question(self, question: str, max_repair_rounds: int = 2, operation_mode: str = OPERATION_MODE_QUERY) -> NL2SQLResponse:
        final_response: NL2SQLResponse | None = None
        for event_type, payload in self.answer_question_stream(question, max_repair_rounds=max_repair_rounds, operation_mode=operation_mode):
            if event_type == "final":
                final_response = payload

        if final_response is None:
            raise RuntimeError("NL2SQL pipeline ended without producing a final response")
        return final_response

    def confirm_ddl_response(self, response: NL2SQLResponse) -> NL2SQLResponse:
        confirmation = response.execution_confirmation
        if confirmation is None or not confirmation.required or confirmation.confirmed:
            return response
        if response.final_sql is None:
            raise ValueError("Cannot confirm DDL execution without validated SQL")

        traces = list(response.agent_traces)
        stage_updates = list(response.stage_updates)
        confirmed_message = self._build_stage_message("confirmation", "已收到二次确认，开始执行 DDL SQL。")
        stage_updates.append(confirmed_message)
        database = response.pipeline.routed_database
        if database is None:
            raise RuntimeError("DDL 确认响应缺少已路由的数据库。")
        database_id = database.database_id
        execution = self._execute_sql(response.final_sql, traces, database_id, database)
        execution_message = self._build_execution_stage_message(execution)
        stage_updates.append(execution_message)
        answer_text, answer_trace = self.answer_agent.answer(
            response.pipeline.analysis.original_question,
            response.final_sql,
            execution,
            response.operation_mode,
        )
        traces.append(answer_trace)
        answer_message = self._build_stage_message("answer", "AI 结果解释完成，正在整理最终回答。")
        stage_updates.append(answer_message)

        return replace(
            response,
            execution_confirmation=ExecutionConfirmation(
                required=True,
                confirmed=True,
                message="DDL 已经由用户确认并执行。",
                statement_type=confirmation.statement_type,
            ),
            execution=execution,
            answer_text=answer_text,
            agent_traces=tuple(traces),
            stage_updates=tuple(stage_updates),
        )

    def answer_question_stream(self, question: str, max_repair_rounds: int = 2, operation_mode: str = OPERATION_MODE_QUERY) -> Iterator[tuple[str, StageUpdate | NL2SQLResponse]]:
        pipeline, initial_analysis_trace = self._prepare_pipeline(question, operation_mode)
        traces = [initial_analysis_trace]
        stage_updates: list[StageUpdate] = []
        analysis_message = self._build_stage_message(
            "analysis",
            f"问题分析完成，当前模式为 {operation_mode.upper()}，识别到 {len(pipeline.analysis.tokens)} 个关键信号，召回 {len(pipeline.retrievals)} 张候选表。",
        )
        stage_updates.append(analysis_message)
        yield "stage", analysis_message

        if pipeline.analysis.generation_status != "generate":
            reason = pipeline.analysis.generation_reason or (
                "当前请求超出系统支持范围，未进入 SQL 生成。"
                if pipeline.analysis.generation_status == "unsupported"
                else "当前问题与数据库操作无关，未进入 SQL 生成。"
            )
            decision_message = self._build_stage_message(
                "analysis_decision",
                reason,
            )
            stage_updates.append(decision_message)
            yield "stage", decision_message
            validation = ValidationResult(is_valid=False, message=reason, operation_mode=operation_mode)
            response = NL2SQLResponse(
                pipeline=pipeline,
                prompt="",
                draft=None,
                validation=validation,
                semantic_interpretation=None,
                final_sql=None,
                execution=QueryExecution(
                    succeeded=False,
                    sql="",
                    error_message=reason,
                ),
                answer_text=reason,
                agent_traces=tuple(traces),
                stage_updates=tuple(stage_updates),
                operation_mode=operation_mode,
            )
            yield "final", response
            return

        semantic_interpretation, thinking_trace = self.thinking_agent.interpret(
            question,
            pipeline.analysis,
            pipeline.retrievals,
        )
        traces.append(thinking_trace)
        if semantic_interpretation.rewritten_question.strip() != question.strip():
            thinking_message = self._build_stage_message(
                "thinking",
                f"语义解释完成，已将问题澄清为“{semantic_interpretation.rewritten_question}”。",
            )
        else:
            thinking_message = self._build_stage_message("thinking", "AI 已确认原问题语义，继续生成 SQL。")
        stage_updates.append(thinking_message)
        yield "stage", thinking_message

        generation_analysis = pipeline.analysis
        generation_retrievals = pipeline.retrievals
        generation_examples = pipeline.example_candidates
        generation_database = pipeline.routed_database
        rewritten_question = semantic_interpretation.rewritten_question.strip()
        if rewritten_question != question.strip():
            previous_database_id = generation_database.database_id
            rerouted_database = self.database_router.route(
                rewritten_question,
                self.router_seed_analyzer.analyze(rewritten_question),
            )
            generation_database = rerouted_database
            generation_analysis, refreshed_analysis_trace = self.analysis_agents[rerouted_database.database_id].analyze(rewritten_question, operation_mode)
            generation_retrievals = self.schema_retrievers[rerouted_database.database_id].retrieve(
                rewritten_question,
                generation_analysis.tokens,
                analysis=generation_analysis,
            )
            generation_examples = self.example_retriever.retrieve(
                rewritten_question,
                generation_analysis,
                rerouted_database.database_id,
                limit=8,
            )
            pipeline = PipelineResult(
                analysis=generation_analysis,
                retrievals=generation_retrievals,
                example_candidates=generation_examples,
                routed_database=rerouted_database,
                operation_mode=operation_mode,
            )
            traces.append(
                self._build_analysis_trace(
                    refreshed_analysis_trace,
                    pipeline,
                    prefix="基于语义改写重新完成分析",
                )
            )
            if rerouted_database.database_id != previous_database_id:
                traces.append(
                    AgentTrace(
                        "routing_agent",
                        "database_switch",
                        f"语义改写后切换数据库到 {rerouted_database.display_name}: {rerouted_database.reason}",
                    )
                )
            traces.append(
                AgentTrace(
                    "thinking_agent",
                    "retrieval_refresh",
                    f"根据语义改写后的问题刷新召回：{[hit.table_name for hit in generation_retrievals[:5]]}",
                )
            )
            refresh_message = self._build_stage_message(
                "retrieval_refresh",
                f"已基于改写后的问题刷新分析与召回，当前重点表包括 {', '.join(hit.table_name for hit in generation_retrievals[:3]) or '无'}。",
            )
            stage_updates.append(refresh_message)
            yield "stage", refresh_message

        active_database_id = generation_database.database_id
        draft, generation_trace, prompt, generation_diagnostics = self.generation_agents[active_database_id].generate(
            question,
            generation_analysis,
            generation_retrievals,
            generation_examples,
            semantic_interpretation,
            generation_database,
            operation_mode,
            self.database_registry[active_database_id].schema_catalog,
        )
        traces.append(generation_trace)
        sql_preview = draft.sql if draft is not None else "未生成 SQL"
        generation_message = self._build_stage_message(
            "generation",
            f"SQL 生成完成，当前结果为：{sql_preview}",
        )
        stage_updates.append(generation_message)
        yield "stage", generation_message

        if draft is None:
            failure_message = generation_trace.detail or "SQL 生成失败，未返回可执行 SQL。"
            validation = ValidationResult(is_valid=False, message=failure_message, operation_mode=operation_mode)
            response = NL2SQLResponse(
                pipeline=pipeline,
                prompt=prompt,
                draft=None,
                validation=validation,
                semantic_interpretation=semantic_interpretation,
                generation_diagnostics=generation_diagnostics,
                final_sql=None,
                execution=QueryExecution(
                    succeeded=False,
                    sql="",
                    error_message=failure_message,
                ),
                answer_text=failure_message,
                agent_traces=tuple(traces),
                stage_updates=tuple(stage_updates),
                operation_mode=operation_mode,
            )
            yield "final", response
            return

        current_sql = draft.sql if draft is not None else ""
        validation = self.sql_validator.validate(current_sql, operation_mode=operation_mode)
        if validation.normalized_sql is not None:
            current_sql = validation.normalized_sql

        validation_message = self._build_stage_message(
            "validation",
            f"SQL 校验完成，结果：{validation.message}",
        )
        stage_updates.append(validation_message)
        yield "stage", validation_message

        if not validation.is_valid:
            response = NL2SQLResponse(
                pipeline=pipeline,
                prompt=prompt,
                draft=draft,
                validation=validation,
                semantic_interpretation=semantic_interpretation,
                generation_diagnostics=generation_diagnostics,
                final_sql=current_sql or None,
                execution=QueryExecution(
                    succeeded=False,
                    sql=current_sql,
                    statement_type=validation.statement_type,
                    error_message=validation.message,
                ),
                answer_text=validation.message,
                agent_traces=tuple(traces),
                stage_updates=tuple(stage_updates),
                operation_mode=operation_mode,
            )
            yield "final", response
            return

        if self._requires_ddl_confirmation(operation_mode, validation.statement_type):
            confirmation_message = "DDL 语句已生成并校验通过。该语句会修改表结构，请在执行前进行二次确认。"
            confirmation_stage = self._build_stage_message("confirmation", confirmation_message)
            stage_updates.append(confirmation_stage)
            yield "stage", confirmation_stage
            response = NL2SQLResponse(
                pipeline=pipeline,
                prompt=prompt,
                draft=draft,
                validation=validation,
                semantic_interpretation=semantic_interpretation,
                generation_diagnostics=generation_diagnostics,
                execution_confirmation=ExecutionConfirmation(
                    required=True,
                    confirmed=False,
                    message=confirmation_message,
                    statement_type=validation.statement_type,
                ),
                final_sql=current_sql or None,
                execution=QueryExecution(
                    succeeded=False,
                    sql=current_sql,
                    statement_type=validation.statement_type,
                    error_message=confirmation_message,
                ),
                answer_text=confirmation_message,
                agent_traces=tuple(traces),
                stage_updates=tuple(stage_updates),
                operation_mode=operation_mode,
            )
            yield "final", response
            return

        execution = self._execute_sql(
            current_sql,
            traces,
            active_database_id,
            generation_database,
        )
        execution_message = self._build_execution_stage_message(execution)
        stage_updates.append(execution_message)
        yield "stage", execution_message

        answer_text, answer_trace = self.answer_agent.answer(question, current_sql, execution, operation_mode)
        traces.append(answer_trace)
        answer_message = self._build_stage_message("answer", "AI 结果解释完成，正在整理最终回答。")
        stage_updates.append(answer_message)
        yield "stage", answer_message

        response = NL2SQLResponse(
            pipeline=pipeline,
            prompt=prompt,
            draft=draft,
            validation=validation,
            semantic_interpretation=semantic_interpretation,
            generation_diagnostics=generation_diagnostics,
            execution_confirmation=ExecutionConfirmation(required=False, confirmed=True, message="当前请求无需额外执行确认。", statement_type=validation.statement_type),
            final_sql=current_sql or None,
            execution=execution,
            answer_text=answer_text,
            agent_traces=tuple(traces),
            stage_updates=tuple(stage_updates),
            operation_mode=operation_mode,
        )
        yield "final", response

    def _requires_ddl_confirmation(self, operation_mode: str, statement_type: str | None) -> bool:
        return (
            operation_mode in {OPERATION_MODE_AUTO, OPERATION_MODE_DDL}
            and statement_type in {"create", "alter", "drop"}
        )

    def _execute_sql(
        self,
        sql: str,
        traces: list[AgentTrace],
        database_id: str,
        routed_database,
    ) -> QueryExecution:
        executor = self.executors.get(database_id)
        if executor is None:
            database_name = routed_database.display_name if routed_database is not None else database_id
            return QueryExecution(
                succeeded=False,
                sql=sql,
                error_message=f"当前数据库 {database_name} 尚未接入可执行 SQLite 文件，现阶段仅支持 schema 与 example RAG。",
            )

        try:
            execution = executor.execute(sql)
            traces.append(
                AgentTrace(
                    "execution_agent",
                    "sqlite",
                    f"SQL 执行成功，statement_type={execution.statement_type}, row_count={execution.row_count}, affected_rows={execution.affected_rows}",
                )
            )
            return execution
        except Exception as error:
            traces.append(AgentTrace("execution_agent", "sqlite", f"SQL 执行失败: {error}"))
            return QueryExecution(
                succeeded=False,
                sql=sql,
                error_message=str(error),
            )

    def _build_analysis_trace(self, analysis_trace: AgentTrace, pipeline: PipelineResult, prefix: str | None = None) -> AgentTrace:
        routed_database = pipeline.routed_database
        detail = (
            f"db={routed_database.database_id}; "
            f"route_reason={routed_database.reason}; "
            f"{analysis_trace.detail}; retrievals={[hit.table_name for hit in pipeline.retrievals[:4]]}"
        )
        if prefix:
            detail = f"{prefix}: {detail}"
        return AgentTrace("analysis_agent", analysis_trace.strategy, detail)

    def _build_stage_message(self, stage: str, message: str) -> StageUpdate:
        return StageUpdate(stage=stage, message=message)

    def _build_execution_stage_message(self, execution: QueryExecution) -> StageUpdate:
        if not execution.succeeded:
            return self._build_stage_message("execution", f"SQL 执行失败：{execution.error_message or '未知错误'}")

        if execution.statement_type == "select":
            return self._build_stage_message("execution", f"SQL 执行完成，返回 {execution.row_count} 行结果。")
        if execution.statement_type in {"insert", "update", "delete"}:
            return self._build_stage_message("execution", f"SQL 执行完成，影响 {execution.affected_rows} 行数据。")
        if execution.statement_type in {"create", "alter", "drop"}:
            return self._build_stage_message("execution", "SQL 执行完成，数据库结构已更新。")
        return self._build_stage_message("execution", "SQL 执行完成。")

    # ── compound task ──

    def plan_compound(self, question: str) -> list[str] | None:
        if not self.llm_client.is_available():
            raise AgentResponseError("任务规划", "not_configured", "未配置可用的 API Key 或模型。")
        result = self.llm_client.chat_with_diagnostics(
            system_prompt=(
                "你是任务规划器。SQLite 一次只能执行一条 SQL，所以「创建三张表」必须拆成三步。\n"
                "输出格式（严格遵守）：\n"
                "如果是简单任务，只输出 SINGLE\n"
                "如果是复合任务，只输出：\n"
                "MULTI\n"
                "1. 第一条子任务描述\n"
                "2. 第二条子任务描述\n"
                "不要输出任何其他文字、解释或 Markdown。"
            ),
            user_prompt=f"请求：{question}",
            temperature=0.1,
            max_tokens=10240,
            enable_thinking=False,
        )
        if result.response is None:
            raise AgentResponseError(
                "任务规划", result.failure_type or "empty_response",
                result.failure_message or "API 未返回任务规划。",
            )
        text = result.response.content.strip()
        if text.upper() == "SINGLE":
            return None
        import re
        tasks: list[str] = []
        for ln in text.splitlines():
            ln = ln.strip()
            m = re.match(r"^(?:\d+[\.\)、]\s*|[-•]\s+)", ln)
            if m:
                task = ln[m.end():].strip()
                if task:
                    tasks.append(task)
        if text.startswith("MULTI") and len(tasks) >= 2:
            return tasks
        raise AgentResponseError(
            "任务规划", "invalid_output",
            "响应必须为 SINGLE，或以 MULTI 开头并包含至少两条子任务。",
            AgentResponseError.response_preview(text),
        )

    @staticmethod
    def _detect_subtask_mode(description: str, default_mode: str) -> str:
        upper = description.upper()
        ddl_keywords = (
            "CREATE", "ALTER", "DROP", "建表", "删表", "加列", "添加字段",
            "修改表", "增加字段", "删除字段", "新增", "修改字段",
        )
        if any(kw in upper for kw in ddl_keywords):
            return OPERATION_MODE_DDL
        return default_mode

    def execute_subtask(self, description: str, operation_mode: str) -> NL2SQLResponse:
        final: NL2SQLResponse | None = None
        for etype, payload in self.answer_question_stream(description, operation_mode=operation_mode):
            if etype == "final":
                final = payload
        if final is None:
            raise RuntimeError(f"子任务未产出结果: {description}")
        # auto-confirm DDL in compound mode
        if self._requires_ddl_confirmation(operation_mode, final.validation.statement_type):
            if final.execution_confirmation is not None and final.execution_confirmation.required:
                final = self.confirm_ddl_response(final)
        return final

    def execute_compound_stream(
        self,
        question: str,
        plan: list[str],
        operation_mode: str,
        start_index: int = 0,
        prior_results: tuple[SubTaskResult, ...] = (),
    ):
        yield "plan", plan
        results = list(prior_results)
        for i in range(start_index, len(plan)):
            desc = plan[i]
            yield "step_start", (i + 1, len(plan), desc)
            try:
                resp = self.execute_subtask(desc, operation_mode)
                exec_data = resp.execution
                sr = SubTaskResult(
                    index=i + 1,
                    description=desc,
                    sql=resp.final_sql or "",
                    succeeded=exec_data.succeeded if exec_data else False,
                    message=resp.answer_text or (exec_data.error_message if exec_data else ""),
                    columns=exec_data.columns if exec_data else (),
                    rows=exec_data.rows if exec_data else (),
                    row_count=exec_data.row_count if exec_data else 0,
                    statement_type=exec_data.statement_type if exec_data else "",
                )
                results.append(sr)
                yield "step_done", sr
                if not sr.succeeded:
                    break
            except Exception as exc:
                sr = SubTaskResult(
                    index=i + 1, description=desc, sql="",
                    succeeded=False, message=str(exc),
                )
                results.append(sr)
                yield "step_done", sr
                break
        yield "done", tuple(results)