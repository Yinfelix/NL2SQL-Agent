from __future__ import annotations

import base64
import io
import math
import re
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

import pytesseract
from PIL import Image, ImageFilter, ImageOps, UnidentifiedImageError

from nl2sql_agent.app.config import Settings
from nl2sql_agent.core.local_db_assets import (
    LOCAL_DATABASE_DIR,
    build_local_database_assets,
    delete_local_database_assets,
)
from nl2sql_agent.core.models import (
    NL2SQLResponse,
    OPERATION_MODE_AUTO,
    OPERATION_MODE_DDL,
    QueryExecution,
    SubTaskResult,
)


def configure_tesseract() -> None:
    for directory in (r"C:\Program Files", r"C:\Program Files (x86)"):
        path = Path(directory) / "Tesseract-OCR" / "tesseract.exe"
        if path.is_file():
            pytesseract.pytesseract.tesseract_cmd = str(path)
            break


def ocr_status() -> dict[str, str | bool]:
    try:
        version = pytesseract.get_tesseract_version()
        languages = set(pytesseract.get_languages())
    except pytesseract.TesseractNotFoundError:
        return {"ok": False, "label": "OCR 未配置：请安装 Tesseract 引擎。"}
    except (pytesseract.TesseractError, OSError) as error:
        return {"ok": False, "label": f"OCR 检测失败：{error}"}
    if not {"chi_sim", "eng"} <= languages:
        return {"ok": False, "label": "请补齐 Tesseract 的简体中文和英语语言包。"}
    return {"ok": True, "label": f"OCR 就绪（Tesseract {version}）"}


def image_question(content: bytes, operation_mode: str) -> str:
    try:
        with Image.open(io.BytesIO(content), formats=["PNG", "JPEG", "WEBP"]) as source:
            if source.width * source.height > 24_000_000:
                raise ValueError("图片像素过多，请缩小图片后重试。")
            image = source.convert("L")
        width, height = image.size
        if width < 800:
            scale = min(max(2, 1600 // width), max(1, int(math.sqrt(24_000_000 / (width * height)))))
            image = image.resize((width * scale, height * scale), Image.Resampling.LANCZOS)
        image = ImageOps.autocontrast(image, cutoff=1).filter(ImageFilter.SHARPEN)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as error:
        raise ValueError("无法读取图片，请上传 PNG、JPG 或 WebP。") from error
    try:
        text = pytesseract.image_to_string(
            image, lang="chi_sim+eng", config="--psm 6 --oem 3", timeout=30,
        ).strip()
    except pytesseract.TesseractNotFoundError as error:
        raise ValueError("请先按帮助页指引安装 Tesseract OCR。") from error
    except (pytesseract.TesseractError, RuntimeError) as error:
        raise ValueError("OCR 识别失败，请检查语言包并尝试更清晰的图片。") from error
    if not text:
        raise ValueError("未识别到文字，请尝试更清晰的图片。")
    column_lines = sum(
        len(words) >= 2 and all(word.isascii() for word in words[:2])
        for words in (line.split() for line in text.splitlines())
    )
    if operation_mode in (OPERATION_MODE_DDL, OPERATION_MODE_AUTO) and column_lines >= 2:
        return f"根据以下表结构信息创建表：\n\n{text}"
    return f"[📎 图片识别]\n\n{text}"


def _validate_sqlite_database(path: Path) -> None:
    with path.open("rb") as source:
        if source.read(16) != b"SQLite format 3\x00":
            raise ValueError("文件不是有效的 SQLite 数据库")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        result = connection.execute("PRAGMA quick_check").fetchone()
    if result is None or result[0] != "ok":
        raise ValueError("SQLite 数据库完整性检查未通过")


def import_database(filename: str, content: bytes, settings: Settings) -> Path:
    safe_name = re.sub(r"[\x00-\x1f<>:\"/\\|?*]+", "_", filename).strip(" .")
    original = Path(safe_name)
    if not safe_name or original.suffix.lower() not in {".sqlite", ".db"}:
        raise ValueError("请使用有效的 .sqlite 或 .db 文件名。")
    original = original.with_suffix(original.suffix.lower())
    LOCAL_DATABASE_DIR.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    save_path: Path | None = None
    published = False
    assets_built = False
    try:
        with tempfile.NamedTemporaryFile(dir=LOCAL_DATABASE_DIR, prefix=".upload-", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(content)
        _validate_sqlite_database(temporary_path)
        index = 1
        while True:
            candidate = LOCAL_DATABASE_DIR / (original.name if index == 1 else f"{original.stem}_{index}{original.suffix}")
            try:
                with candidate.open("xb"):
                    save_path = candidate
                break
            except FileExistsError:
                index += 1
        temporary_path.replace(save_path)
        published = True
        build_local_database_assets(save_path, settings=settings)
        assets_built = True
        return save_path
    finally:
        if temporary_path:
            temporary_path.unlink(missing_ok=True)
        if save_path and not assets_built:
            if published:
                delete_local_database_assets(save_path)
            save_path.unlink(missing_ok=True)


def create_database(name: str, settings: Settings) -> Path:
    name = re.sub(r"[\x00-\x1f <>:\"/\\|?*]+", "_", name).strip(" .")
    if not name or name.casefold() == "chinook" or len(name) > 100:
        raise ValueError("请填写有效的数据库名称。")
    LOCAL_DATABASE_DIR.mkdir(parents=True, exist_ok=True)
    path = LOCAL_DATABASE_DIR / f"{name}.sqlite"
    with path.open("xb"):
        pass
    built = False
    try:
        connection = sqlite3.connect(path)
        try:
            connection.execute("VACUUM")
        finally:
            connection.close()
        build_local_database_assets(path, settings=settings)
        built = True
        return path
    finally:
        if not built:
            delete_local_database_assets(path)
            path.unlink(missing_ok=True)


def _make_unique_column_names(columns: tuple[str, ...]) -> list[str]:
    used: set[str] = set()
    result: list[str] = []
    for index, column in enumerate(columns, 1):
        base = column.strip() or f"column_{index}"
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        result.append(candidate)
    return result


def _json_cell(cell: object) -> object:
    if isinstance(cell, bytes):
        return "base64:" + base64.b64encode(cell).decode("ascii")
    if isinstance(cell, float) and not math.isfinite(cell):
        return None
    if type(cell) is int and abs(cell) > 2**53 - 1:
        return str(cell)
    return cell


def table_data(columns: tuple[str, ...], rows: tuple[tuple[object, ...], ...]) -> dict:
    return {
        "columns": _make_unique_column_names(columns),
        "rows": [[_json_cell(cell) for cell in row] for row in rows],
    }


def _execution_status(execution: QueryExecution | None, pending: bool) -> list[str] | None:
    if pending:
        return ["pending", "等待确认"]
    if execution is None:
        return None
    if not execution.succeeded:
        return ["error", "执行失败"]
    if execution.statement_type == "select":
        return ["success", f"查询成功 · 返回 {execution.row_count} 行"]
    if execution.statement_type in ("insert", "update", "delete"):
        return ["success", f"写入成功 · 影响 {execution.affected_rows} 行"]
    if execution.statement_type in ("create", "alter", "drop"):
        return ["success", "DDL 已执行"]
    return ["success", "执行成功"]


def _llm_failure_guidance(failure_type: str, message: str) -> str:
    message = message.lower()
    if failure_type == "request_error":
        if "timeout" in message or "timed out" in message:
            return "请求超时，请检查网络或服务状态，也可在帮助页调大请求超时。"
        if "401" in message or "unauthorized" in message or "authentication" in message:
            return "认证失败，请检查 API Key 与服务地址配置。"
        if "429" in message or "rate limit" in message:
            return "服务请求频率受限，请稍后重试或检查账户配额。"
    if failure_type in {"empty_choices", "empty_content", "llm_invalid_output"}:
        return "模型返回内容不可用，可调整问题描述或切换模型后重试。"
    if failure_type == "failed":
        return "可补充表名、字段或目标条件后重试。"
    return "请在帮助页检查 API 配置后重试。"


def subtask_data(result: SubTaskResult) -> dict:
    return {
        "description": result.description, "succeeded": result.succeeded,
        "message": result.message, "sql": result.sql,
        "table": table_data(result.columns, result.rows) if result.columns else None,
    }


def assistant_message(response: NL2SQLResponse) -> dict:
    execution = response.execution
    route = response.pipeline.routed_database
    notice = response.generation_diagnostics
    confirmation = response.execution_confirmation
    diagnostics = [
        {"stage": trace.agent_name, "failure_type": trace.strategy, "message": trace.detail}
        for trace in response.agent_traces
        if trace.strategy in {
            "request_error", "client_unavailable", "empty_choices", "empty_content",
            "llm_invalid_output", "invalid_json",
        }
        or "LLM 回答失败" in trace.detail
        or "LLM 错误解释失败" in trace.detail
    ]
    return {
        "role": "assistant",
        "content": response.answer_text.strip() or "当前没有可展示的回答。",
        "status": _execution_status(execution, bool(confirmation and confirmation.required and not confirmation.confirmed)),
        "sql": response.final_sql,
        "table": table_data(execution.columns, execution.rows) if execution and execution.succeeded and execution.columns else None,
        "stages": [asdict(update) for update in response.stage_updates],
        "routing": {
            "name": route.display_name, "tables": [hit.table_name for hit in response.pipeline.retrievals[:3]],
        } if route else None,
        "guidance": _llm_failure_guidance(notice.strategy, notice.message) if notice else None,
        "diagnostics": diagnostics,
        "steps": [subtask_data(result) for result in response.sub_results],
    }
