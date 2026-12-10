from __future__ import annotations

import sqlite3
import hashlib
from _thread import LockType
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from time import perf_counter
from threading import Lock
from time import monotonic
from typing import Generator
from urllib.parse import urlsplit

from nl2sql_agent.app.config import Settings, spider_rag_enabled
from nl2sql_agent.app.orchestrator import NL2SQLOrchestrator
from nl2sql_agent.app.web_support import assistant_message, subtask_data
from nl2sql_agent.core.local_db_assets import ensure_local_database_assets, refresh_database_assets
from nl2sql_agent.core.llm_client import OpenAICompatibleLLM
from nl2sql_agent.core.multi_agent import AgentResponseError
from nl2sql_agent.core.models import (
    NL2SQLResponse, PipelineResult, QueryAnalysis, QueryExecution, StageUpdate, SubTaskResult, ValidationResult,
)
from nl2sql_agent.core.schema_loader import clear_schema_loader_caches


@dataclass
class CompoundTask:
    question: str
    plan: list[str]
    mode: str
    previous_steps: tuple[SubTaskResult, ...] = ()


API_CHECK_TTL_SECONDS = 300


@dataclass
class WebSession:
    api: Settings = field(default_factory=Settings)
    database: Path | None = None
    history: list[dict] = field(default_factory=list)
    latest: NL2SQLResponse | None = None
    pending: NL2SQLResponse | CompoundTask | None = None
    retry: CompoundTask | None = None
    notice: str = ""
    touched: float = field(default_factory=monotonic)
    api_checked_at: float | None = None
    api_checked_settings: tuple[str, str, int, bool, bytes] | None = None
    api_check_result: dict[str, object] | None = None
    lock: LockType = field(default_factory=Lock, repr=False)

    def settings(self) -> Settings:
        return replace(
            self.api,
            enable_spider_rag=spider_rag_enabled(),
            llm_analysis_model=self.api.llm_model,
            llm_thinking_model=self.api.llm_model,
            llm_generation_model=self.api.llm_model,
            llm_repair_model=self.api.llm_model,
            llm_answer_model=self.api.llm_model,
        )

    def active_settings(self) -> Settings:
        settings = self.settings()
        if self.database is None:
            return settings
        if not self.database.is_file():
            self.select_database(None)
            raise ValueError("所选数据库已移除，已切换至默认库。")
        paths = ensure_local_database_assets(self.database, settings=settings)
        return replace(
            settings, database_path=self.database, schema_metadata_path=paths["metadata"],
            semantic_layer_path=paths["semantic"], demo_questions_path=paths["examples"],
        )

    def select_database(self, database: Path | None) -> None:
        if database != self.database:
            self.database = database
            self.history.clear()
            self.latest = self.pending = self.retry = None
            self.notice = ""
            clear_schema_loader_caches()

    def set_api(self, data: dict) -> None:
        url, model, key = (data.get(name) for name in ("base_url", "model", "api_key"))
        timeout, thinking = data.get("timeout"), data.get("thinking")
        try:
            if not isinstance(url, str):
                raise ValueError
            url = url.strip()
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.query or parsed.fragment
                    or any(char.isspace() for char in url)):
                raise ValueError
            parsed.port
        except ValueError as error:
            raise ValueError("请填写有效的 HTTPS 服务地址，并将凭据单独填入 API Key。") from error
        if not isinstance(model, str) or not model.strip() or not isinstance(key, str) or not key.strip():
            raise ValueError("请填写 API Key 和模型名称。")
        if type(timeout) is not int or not 1 <= timeout <= 600 or type(thinking) is not bool:
            raise ValueError("请求超时须为 1 至 600 秒，思考模式须为布尔值。")
        self.api = Settings(
            llm_api_key=key.strip(), llm_base_url=url.rstrip("/"), llm_model=model.strip(),
            llm_timeout_seconds=timeout, llm_enable_thinking=thinking,
        )
        self._clear_api_check()

    def clear_api(self) -> None:
        self.api = Settings()
        self._clear_api_check()

    def test_api(self) -> dict[str, object]:
        return self._check_api(force=True)

    def preflight_api(self) -> dict[str, object]:
        return self._check_api(force=False)

    def _api_settings_key(self) -> tuple[str, str, int, bool, bytes]:
        return (
            self.api.llm_base_url,
            self.api.llm_model,
            self.api.llm_timeout_seconds,
            self.api.llm_enable_thinking,
            hashlib.sha256(self.api.llm_api_key.encode("utf-8")).digest(),
        )

    def _clear_api_check(self) -> None:
        self.api_checked_at = None
        self.api_checked_settings = None
        self.api_check_result = None

    def _check_api(self, force: bool) -> dict[str, object]:
        settings_key = self._api_settings_key()
        checked_at = monotonic()
        if (
            not force
            and self.api_checked_at is not None
            and checked_at - self.api_checked_at < API_CHECK_TTL_SECONDS
            and self.api_checked_settings == settings_key
            and self.api_check_result is not None
        ):
            return self.api_check_result

        if not self.api.llm_api_key or not self.api.llm_model:
            result: dict[str, object] = {
                "ok": False,
                "failure_type": "not_configured",
                "message": "尚未配置 API Key 和模型名称，请在帮助页配置 API。",
                "elapsed_ms": 0,
                "model": self.api.llm_model,
            }
        else:
            started = perf_counter()
            client = OpenAICompatibleLLM(
                api_key=self.api.llm_api_key,
                base_url=self.api.llm_base_url,
                model=self.api.llm_model,
                timeout_seconds=self.api.llm_timeout_seconds,
                enable_thinking=self.api.llm_enable_thinking,
            )
            call = client.chat_with_diagnostics(
                system_prompt="You are an API connectivity test. Reply with OK only.",
                user_prompt="Reply with OK only.",
                model=self.api.llm_model,
                temperature=0,
                max_tokens=16,
                enable_thinking=False,
            )
            elapsed_ms = round((perf_counter() - started) * 1000)
            if call.response is None:
                result = {
                    "ok": False,
                    "failure_type": call.failure_type or "empty_response",
                    "message": call.failure_message or "API 请求已完成，但响应内容为空。",
                    "elapsed_ms": elapsed_ms,
                    "model": self.api.llm_model,
                }
            else:
                result = {
                    "ok": True,
                    "message": call.response.content,
                    "elapsed_ms": elapsed_ms,
                    "model": call.response.model,
                }
        self.api_checked_at = monotonic()
        self.api_checked_settings = settings_key
        self.api_check_result = result
        return result

    def snapshot(self) -> dict:
        pending = self.pending
        if isinstance(pending, CompoundTask):
            decision = {"kind": "compound", "steps": pending.plan}
        elif pending and pending.execution_confirmation:
            decision = {"kind": "ddl", "message": pending.execution_confirmation.message}
        else:
            decision = None
        return {
            "database": self.database.name if self.database else "",
            "database_label": (self.database or self.settings().database_path).stem,
            "messages": self.history,
            "pending": decision,
            "retry": len(self.retry.previous_steps) + 1 if self.retry else None,
            "notice": self.notice,
            "api": {
                "configured": bool(self.api.llm_api_key), "base_url": self.api.llm_base_url,
                "model": self.api.llm_model, "timeout": self.api.llm_timeout_seconds,
                "thinking": self.api.llm_enable_thinking,
            },
        }

    def ask(self, question: str, mode: str) -> Generator[dict, None, None]:
        if self.pending:
            raise ValueError("请确认或取消当前任务，再发送下一条问题。")
        self.history.append({"role": "user", "content": question})
        self.retry = None
        yield {"event": "message", "message": self.history[-1]}
        yield {"event": "stage", "message": "正在检查 API 连接"}
        api_check = self.preflight_api()
        if not api_check["ok"]:
            failure_type = str(api_check["failure_type"])
            message = str(api_check["message"])
            assistant = {
                "role": "assistant",
                "content": f"API 连接失败（{failure_type}）：{message}",
                "status": ["error", "API 连接失败"],
                "failure_type": failure_type,
                "guidance": "请在帮助页检查 API 服务地址、API Key、模型权限和网络连接，再重试。",
            }
            self.history.append(assistant)
            yield {"event": "message", "message": assistant}
            return
        try:
            orchestrator = NL2SQLOrchestrator(self.active_settings())
            yield {"event": "stage", "message": "API 连接正常，正在分析问题"}
            plan = orchestrator.plan_compound(question)
        except AgentResponseError as error:
            yield self._record_agent_error(error)
            return
        if plan and len(plan) >= 2:
            self.pending = CompoundTask(question, plan, mode)
            return
        try:
            for event, payload in orchestrator.answer_question_stream(question, operation_mode=mode):
                if event == "stage" and isinstance(payload, StageUpdate):
                    yield {"event": "stage", **asdict(payload)}
                elif event == "final" and isinstance(payload, NL2SQLResponse):
                    confirmation = payload.execution_confirmation
                    if confirmation and confirmation.required and not confirmation.confirmed:
                        self.pending = payload
                    self._record(payload)
                    self._refresh(orchestrator, [payload.execution])
                    return
        except AgentResponseError as error:
            yield self._record_agent_error(error)
            return
        raise RuntimeError("NL2SQL pipeline ended without a final response")

    def _record_agent_error(self, error: AgentResponseError) -> dict:
        api_failure = error.failure_type in {"not_configured", "client_unavailable", "request_error"}
        assistant = {
            "role": "assistant",
            "content": (
                f"{error.stage} 阶段 API 调用失败（{error.failure_type}）：{error.reason}"
                if api_failure
                else f"{error.stage} 阶段收到无效响应（{error.failure_type}）：{error.reason}"
            ),
            "status": ["error", "API 连接失败" if api_failure else "AI 响应无效"],
            "failure_type": error.failure_type,
            "guidance": (
                "请检查 API 服务地址、API Key、模型权限和网络连接后重试。"
                if api_failure
                else "请检查 API 返回格式、模型配置和请求内容后重试。"
            ),
            "diagnostic": error.preview,
        }
        self.history.append(assistant)
        return {"event": "message", "message": assistant}

    def decide(self, confirm: bool) -> Generator[dict, None, None]:
        pending = self.pending
        if pending is None:
            raise ValueError("当前没有待确认的任务。")
        self.pending = None
        if not confirm:
            self.history.append({"role": "assistant", "content": "已取消本次执行。"})
        elif isinstance(pending, CompoundTask):
            yield from self._run_compound(pending)
        else:
            try:
                yield {"event": "stage", "message": "已确认，正在执行 SQL"}
            except GeneratorExit:
                self.pending = pending
                raise
            try:
                orchestrator = NL2SQLOrchestrator(self.active_settings())
                confirmed = orchestrator.confirm_ddl_response(pending)
            except AgentResponseError as error:
                yield self._record_agent_error(error)
                return
            self._record(confirmed)
            self._refresh(orchestrator, [confirmed.execution])

    def resume(self) -> Generator[dict, None, None]:
        if self.pending or not self.retry:
            raise ValueError("当前没有可继续执行的复合任务。")
        task = self.retry
        self.retry = None
        yield from self._run_compound(task)

    def _run_compound(self, task: CompoundTask) -> Generator[dict, None, None]:
        try:
            orchestrator = NL2SQLOrchestrator(self.active_settings())
        except AgentResponseError as error:
            yield self._record_agent_error(error)
            return
        results: tuple[SubTaskResult, ...] | None = None
        completed = list(task.previous_steps)
        new_steps: list[SubTaskResult | QueryExecution | None] = []
        try:
            for event, payload in orchestrator.execute_compound_stream(
                task.question, task.plan, task.mode,
                start_index=len(task.previous_steps), prior_results=task.previous_steps,
            ):
                if event == "step_start":
                    index, total, description = payload
                    yield {"event": "stage", "message": f"步骤 {index}/{total}：{description}"}
                elif event == "step_done":
                    new_steps.append(payload)
                    if payload.succeeded:
                        completed.append(payload)
                    yield {"event": "step", "step": subtask_data(payload)}
                elif event == "done":
                    results = payload
        finally:
            if len(completed) < len(task.plan):
                self.retry = replace(task, previous_steps=tuple(completed))
            self._refresh(orchestrator, new_steps)
        if results is None:
            raise RuntimeError("Compound task ended without a final response")
        succeeded = sum(result.succeeded for result in results)
        complete = succeeded == len(task.plan)
        summary = (
            f"复合任务完成：{succeeded} 步全部成功。" if complete
            else f"复合任务：{succeeded} 步成功，第 {succeeded + 1} 步中断。"
        )
        self._record(NL2SQLResponse(
            pipeline=PipelineResult(
                analysis=QueryAnalysis(task.question, task.question, ()), retrievals=(),
                example_candidates=(), operation_mode=task.mode,
            ),
            prompt="", draft=None, validation=ValidationResult(is_valid=complete, message=summary),
            execution=QueryExecution(succeeded=complete, sql=""),
            answer_text=summary, sub_results=results, operation_mode=task.mode,
        ))

    def _record(self, response: NL2SQLResponse) -> None:
        self.latest = response
        self.history.append(assistant_message(response))

    def _refresh(
        self, orchestrator: NL2SQLOrchestrator, results: list[QueryExecution | SubTaskResult | None],
    ) -> None:
        if not any(result and result.succeeded and result.statement_type in {
            "create", "alter", "drop", "insert", "update", "delete",
        } for result in results):
            return
        settings = orchestrator.settings
        try:
            refresh_database_assets(
                settings.database_path, settings.schema_metadata_path,
                settings.semantic_layer_path, settings.demo_questions_path,
            )
            self.notice = f"已更新 {settings.database_path.name} 的库表结构摘要。"
        except (OSError, ValueError, sqlite3.Error) as error:
            self.notice = f"SQL 已执行，库表结构摘要刷新失败：{error}"
        finally:
            clear_schema_loader_caches()
