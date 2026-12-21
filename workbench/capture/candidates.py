"""本机审核真实开发中的 Gemma 决策。不读取评测库，不调用模型或启动训练。"""

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Iterator
from dataclasses import asdict
from typing import get_args

from backend.config import get_development_settings

from .candidate_review import Review, State, load_review, parse_action, source_version
from .candidate_sources import project_candidates
from .decisions import Stage
from .sample_store import ReviewSource, SampleStore, open_samples


def _reviews(snapshot: ReviewSource) -> Iterator[Review]:
    items = project_candidates(snapshot.runs)
    if items:
        source = source_version(snapshot.runs)
        for item in items:
            yield load_review(item, source, snapshot)


def _list(store: SampleStore, days: int, args: argparse.Namespace) -> dict[str, object]:
    rows = []
    skipped = 0
    for snapshot in store.review_sources(days):
        try:
            selected = [
                review.summary()
                for review in _reviews(snapshot)
                if (not args.state or args.state == review.state)
                and (not args.stage or args.stage == review.item.candidate["stage"])
            ]
        except (ValueError, TypeError, KeyError, RecursionError):
            skipped += 1
            continue
        rows.extend(selected)
    rows.sort(key=lambda row: (not row["signals"], str(row["id"])))
    return {"count": len(rows), "invalid_requests": skipped, "items": rows}


def _run(args: argparse.Namespace) -> dict[str, object]:
    days = get_development_settings().capture.retention_days
    if args.action == "list":
        with open_samples() as store:
            return _list(store, days, args)
    if not re.fullmatch(r"[a-f0-9]{32}\.[a-f0-9]{32}", args.id):
        raise ValueError("候选编号无效")
    action = None
    if args.action != "show":
        action = parse_action(args.action, sys.stdin.read().removeprefix("\ufeff"))
    with open_samples() as store:
        for snapshot in store.review_sources(days, args.id.split(".")[0]):
            for review in _reviews(snapshot):
                item = review.item
                if item.key != args.id:
                    continue
                if action is not None:
                    review.apply(action)
                    store.append_review(
                        snapshot,
                        item.run,
                        item.decision,
                        review.source,
                        action.model_dump_json(),
                        days,
                    )
                    return review.summary()
                if args.messages:
                    return review.messages()
                return {
                    **review.summary(),
                    "source": asdict(item),
                    "history": [
                        {"current_source": source == review.source, "review": json.loads(raw)}
                        for source, raw in snapshot.history.get(item.key, [])
                    ],
                }
    raise LookupError("无可审核候选")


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
