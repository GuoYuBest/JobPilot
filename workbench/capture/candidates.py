"""本机审核真实开发中的 Gemma 决策。不读取评测库，不调用模型或启动训练。"""

import argparse
import json
import sqlite3
import sys
from collections.abc import Iterator
from dataclasses import asdict
from typing import Annotated, get_args

from pydantic import Field, TypeAdapter

from backend.config import get_development_settings

from .candidate_review import (
    Action,
    Review,
    ReviewConflictError,
    State,
    load_review,
    parse_action,
    source_version,
)
from .candidate_sources import project_candidates
from .decisions import Stage
from .sample_store import ReviewSource, SampleStore, open_samples

type CandidateId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}\.[a-f0-9]{32}$")]


class CandidateNotFoundError(LookupError):
    """没有仍在保留期内且可审核的对应记录。"""


class InvalidReviewError(ValueError):
    """纠正或核验未满足原始决策的要求。"""


def _reviews(snapshot: ReviewSource) -> Iterator[Review]:
    items = project_candidates(snapshot.runs)
    if items:
        source = source_version(snapshot.runs)
        for item in items:
            yield load_review(item, source, snapshot)


def list_candidates(*, stage: Stage | None = None, state: State | None = None) -> dict[str, object]:
    days = get_development_settings().capture.retention_days
    rows = []
    skipped = 0
    with open_samples() as store:
        for snapshot in store.review_sources(days):
            try:
                selected = [
                    review.summary()
                    for review in _reviews(snapshot)
                    if (not state or state == review.state)
                    and (not stage or stage == review.item.candidate["stage"])
                ]
            except (ValueError, TypeError, KeyError, RecursionError):
                skipped += 1
                continue
            rows.extend(selected)
    rows.sort(key=lambda row: (not row["signals"], str(row["id"])))
    return {"count": len(rows), "invalid_requests": skipped, "items": rows}


def _save_review(
    store: SampleStore, snapshot: ReviewSource, review: Review, action: Action, days: int
) -> dict[str, object]:
    try:
        review.apply(action)
    except ReviewConflictError:
        raise
    except ValueError as error:
        raise InvalidReviewError from error
    item = review.item
    try:
        store.append_review(
            snapshot, item.run, item.decision, review.source, action.model_dump_json(), days
        )
    except ValueError as error:
        raise ReviewConflictError("审核快照已变化") from error
    return review.summary()


def process_candidate(
    candidate_id: CandidateId, *, action: Action | None = None, messages: bool = False
) -> dict[str, object]:
    """CLI 和本机页面共用同一快照与审核事务。纠正对话仅由 CLI 显式请求。"""
    days = get_development_settings().capture.retention_days
    with open_samples() as store:
        for snapshot in store.review_sources(days, candidate_id.split(".")[0]):
            for review in _reviews(snapshot):
                item = review.item
                if item.key != candidate_id:
                    continue
                if action is not None:
                    return _save_review(store, snapshot, review, action, days)
                if messages:
                    return review.messages()
                return {
                    **review.summary(),
                    "source": asdict(item),
                    "history": [
                        {"current_source": source == review.source, "review": json.loads(raw)}
                        for source, raw in snapshot.history.get(item.key, [])
                    ],
                }
    raise CandidateNotFoundError("无可审核候选")


def _run(args: argparse.Namespace) -> dict[str, object]:
    if args.action == "list":
        return list_candidates(state=args.state, stage=args.stage)
    candidate_id = TypeAdapter(CandidateId).validate_python(args.id)
    if args.action == "show":
        return process_candidate(candidate_id, messages=args.messages)
    action = parse_action(args.action, sys.stdin.read().removeprefix("\ufeff"))
    return process_candidate(candidate_id, action=action)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    listing = commands.add_parser("list", help="只列摘要，优先列出复盘线索")
    listing.add_argument("--stage", choices=get_args(Stage.__value__))
    listing.add_argument("--state", choices=get_args(State.__value__))
    show = commands.add_parser("show", help="查看单条本机明文和审核历史")
    show.add_argument("id")
    show.add_argument("--messages", action="store_true", help="仅查看已通过的纠正对话")
    for key, help_text in (
        ("propose", "提出纠正"),
        ("verify", "独立核验"),
        ("reject", "拒绝或撤销"),
    ):
        command = commands.add_parser(key, help=f"{help_text}，从标准输入读取 JSON")
        command.add_argument("id")
    args = parser.parse_args()
    try:
        result = _run(args)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except LookupError:
        parser.exit(1, "未找到有效候选，请检查编号、来源及保留期。\n")
    except (ValueError, TypeError, RecursionError):
        parser.exit(1, "审核资料无效，请重新查看版本、答案格式、核验人与证据。\n")
    except (RuntimeError, OSError, sqlite3.Error):
        parser.exit(1, "本机审核读写异常，请先核对当前记录，勿自动重试。\n")


if __name__ == "__main__":
    main()
