"""中文题库和本机答题结果。导入只解析用户给出的文本，不接收路径或远程地址。"""

import csv
import io
import json
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from workbench.evaluation.quiz_models import Identifier, Library, Question, normalized
from workbench.evaluation.quiz_store import (
    COMPARISON_BANKS,
    QuizConflictError,
    RunHistory,
    delete_comparison_model,
    read_library,
    read_runs,
    save_library,
    start_judge,
    start_run,
)

from .json_body import parse_unique_json, read_json_body

_DELETE_COMPARISON = "/api/quiz-comparisons/delete"
QUIZ_ROUTES = (
    "/api/datasets",
    "/api/datasets/preview",
    "/api/quiz-runs",
    "/api/quiz-judge",
    _DELETE_COMPARISON,
)
_MAX_BODY = 8 * 1024 * 1024
# 200 道题每题最多 4112 个字符，预留 JSONL 结构和转义开销，允许整库回导。
_MAX_FILE = 5 * 1024 * 1024
_COLUMNS = {
    "分类": "category",
    "题目": "question",
    "标准答案": "answer",
    "评分要点": "keywords",
    "来源": "source",
}
_logger = logging.getLogger("uvicorn.monitor")


class PreviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    format: Literal["csv", "json", "jsonl"]
    text: str


class Preview(BaseModel):
    questions: list[Question]


class RunInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    bank_id: Identifier
    revision: int = Field(ge=1, le=2**53 - 1)


class DeleteComparisonModelInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    comparison_id: Identifier
    model: str = Field(min_length=1, max_length=160, pattern=r"\S")
    run_ids: list[Identifier] = Field(min_length=COMPARISON_BANKS, max_length=COMPARISON_BANKS)
    judged_run_ids: list[Identifier] = Field(max_length=COMPARISON_BANKS)
    confirm_delete: bool

    @field_validator("confirm_delete")
    @classmethod
    def _confirmed(cls, value: bool) -> bool:
        if not value:
            raise ValueError("未确认删除")
        return value

    @field_validator("run_ids", "judged_run_ids")
    @classmethod
    def _unique(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("记录编号重复")
        return values


class DeletedComparisonModel(BaseModel):
    comparison_id: Identifier
    model: str
    deleted: int = Field(ge=COMPARISON_BANKS, le=COMPARISON_BANKS)


async def _delete_input(request: Request) -> DeleteComparisonModelInput:
    return await read_json_body(
        request,
        DeleteComparisonModelInput,
        max_bytes=4096,
        too_large="删除请求过大。",
        invalid="请核对本轮所选模型的对比记录、评审记录并确认删除。",
    )


class JudgeInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    run_id: Identifier
    confirm_external: bool

    @field_validator("confirm_external")
    @classmethod
    def _confirmed(cls, value: bool) -> bool:
        if not value:
            raise ValueError("未确认发送")
        return value


async def _judge_input(request: Request) -> JudgeInput:
    return await read_json_body(
        request,
        JudgeInput,
        max_bytes=1024,
        too_large="裁判请求过大。",
        invalid="请选择已完成的记录，并确认将开放题材料发送给 Codex 评分。",
    )


def _body[T: BaseModel](model: type[T]) -> Callable[[Request], Awaitable[T]]:
    async def validate(request: Request) -> T:
        return await read_json_body(
            request,
            model,
            max_bytes=_MAX_BODY,
            too_large="请求超过 8 MiB，请减少题目数量。",
            invalid="请核对提交格式、中文题目、标准答案及重复项。",
        )

    return validate


def _parse_json(text: str, row: int | None = None) -> object:
    try:
        return parse_unique_json(text)
    except json.JSONDecodeError as error:
        raise HTTPException(422, f"第 {row or error.lineno} 行 JSON 格式错误。") from None
    except (ValueError, RecursionError):
        raise HTTPException(422, f"第 {row or 1} 行 JSON 字段重复或结构无效。") from None


def _rows(document: PreviewInput) -> Iterator[tuple[int, object]]:
    text = document.text.removeprefix("\ufeff")
    if document.format == "json":
        rows = _parse_json(text)
        if isinstance(rows, dict):
            rows = rows.get("questions")
        if not isinstance(rows, list):
            raise HTTPException(422, "第 1 行应为 JSON 题目数组或包含 questions 的对象。")
        yield from enumerate(rows, 1)
    elif document.format == "jsonl":
        for number, line in enumerate(io.StringIO(text, newline=None), 1):
            if line.strip():
                yield number, _parse_json(line, number)
    else:
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        try:
            header = [field.strip() for field in next(reader, [])]
            if not all(header) or len(set(header)) != len(header):
                raise HTTPException(422, "第 1 行 CSV 表头存在空白或重复列。")
            for values in reader:
                if not values:
                    continue
                if len(values) != len(header):
                    raise HTTPException(422, f"第 {reader.line_num} 行 CSV 列数与表头不符。")
                yield reader.line_num, dict(zip(header, values, strict=True))
        except csv.Error:
            raise HTTPException(422, f"第 {reader.line_num} 行 CSV 格式错误。") from None


def _question(row: object, number: int) -> Question:
    if not isinstance(row, dict):
        raise HTTPException(422, f"第 {number} 行应为题目对象。")
    if "inputs" in row or "outputs" in row:
        inputs, outputs, metadata = row.get("inputs"), row.get("outputs"), row.get("metadata")
        if metadata is None:
            metadata = {}
        if not (
            isinstance(inputs, dict) and isinstance(outputs, dict) and isinstance(metadata, dict)
        ):
            raise HTTPException(422, f"第 {number} 行 LangSmith 样例格式错误。")
        row = {**metadata, "question": inputs.get("question"), "answer": outputs.get("answer")}
    fields: dict[str, object] = {}
    for key, value in row.items():
        if not isinstance(key, str):
            raise HTTPException(422, f"第 {number} 行字段名无效。")
        field = _COLUMNS.get(key, key)
        if field in _COLUMNS.values():
            if field in fields:
                raise HTTPException(422, f"第 {number} 行存在重复字段。")
            fields[field] = value
    if fields.get("category", "") == "":
        fields["category"] = "自定义"
    keywords = fields.get("keywords")
    if isinstance(keywords, str):
        fields["keywords"] = re.split(r"\r\n|[;；\r\n]", keywords) if keywords.strip() else []
    try:
        return Question.model_validate({"id": uuid4().hex, **fields})
    except ValidationError as error:
        invalid = error.errors(include_input=False)[0]["loc"][0]
        if invalid == "keywords":
            raise HTTPException(
                422,
                f"第 {number} 行评分要点无效。请检查空项、重复项、长度和组数。"
                "数组每项仅限一组，不能含分号或换行。",
            ) from None
        name = next((label for label, key in _COLUMNS.items() if key == invalid), "字段")
        raise HTTPException(
            422, f"第 {number} 行{name}无效，题目与标准答案均需包含中文。"
        ) from None


@contextmanager
def _storage_errors() -> Iterator[None]:
    try:
        yield
    except QuizConflictError as error:
        raise HTTPException(409, str(error)) from None
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as error:
        _logger.error("中文评测库不可用 | type=%s", type(error).__name__)
        raise HTTPException(503, "无法核实题库或评测记录，请刷新后核对。") from None


def create_quiz_router(directory: Path) -> APIRouter:
    router = APIRouter()

    @router.get("/api/datasets")
    def datasets() -> Library:
        with _storage_errors():
            return read_library(directory)

    @router.post("/api/datasets")
    def update(document: Annotated[Library, Depends(_body(Library))]) -> Library:
        with _storage_errors():
            return save_library(directory, document)

    @router.post("/api/datasets/preview")
    def preview(document: Annotated[PreviewInput, Depends(_body(PreviewInput))]) -> Preview:
        try:
            size = len(document.text.encode("utf-8"))
        except UnicodeEncodeError as error:
            line = document.text.count("\n", 0, error.start) + 1
            raise HTTPException(422, f"第 {line} 行存在无效字符。") from None
        if size > _MAX_FILE:
            raise HTTPException(413, "导入文件超过 5 MiB。")
        questions: dict[str, Question] = {}
        for number, row in _rows(document):
            question = _question(row, number)
            key = normalized(question.question)
            if key in questions:
                raise HTTPException(422, f"第 {number} 行题目与前文重复。")
            if len(questions) >= 200:
                raise HTTPException(422, f"第 {number} 行超过单库 200 题上限。")
            questions[key] = question
        if not questions:
            raise HTTPException(422, "第 1 行起没有可导入的题目。")
        return Preview(questions=list(questions.values()))

    @router.get("/api/quiz-runs")
    def history() -> RunHistory:
        with _storage_errors():
            return read_runs(directory)

    @router.post("/api/quiz-runs", status_code=202)
    def launch(request: Annotated[RunInput, Depends(_body(RunInput))]) -> RunHistory:
        with _storage_errors():
            return start_run(directory, request.bank_id, request.revision)

    @router.post("/api/quiz-judge", status_code=202)
    def judge(request: Annotated[JudgeInput, Depends(_judge_input)]) -> RunHistory:
        with _storage_errors():
            return start_judge(directory, request.run_id)

    @router.post(_DELETE_COMPARISON)
    def remove_comparison_model(
        request: Annotated[DeleteComparisonModelInput, Depends(_delete_input)],
    ) -> DeletedComparisonModel:
        with _storage_errors():
            deleted = delete_comparison_model(
                directory,
                request.comparison_id,
                request.model,
                request.run_ids,
                request.judged_run_ids,
            )
            return DeletedComparisonModel(
                comparison_id=request.comparison_id, model=request.model, deleted=deleted
            )

    return router
