"""显式补齐本机任务评测集，不覆盖已编辑的题库，也不启动评测。"""

from pathlib import Path

from backend.config import get_development_settings
from workbench.evaluation.quiz_models import Library, normalized, task_datasets
from workbench.evaluation.quiz_store import read_library, save_library
from workbench.logger.llm_log import get_llm_log_directory


def install_datasets(directory: Path) -> int:
    current = read_library(directory)
    ids = {bank.id for bank in current.banks}
    names = {normalized(bank.name) for bank in current.banks}
    missing = [
        bank
        for bank in task_datasets()
        if bank.id not in ids and normalized(bank.name) not in names
    ]
    if missing:
        updated = Library(revision=current.revision, banks=missing + current.banks)
        save_library(directory, updated)
    return len(missing)


if __name__ == "__main__":
    count = install_datasets(get_llm_log_directory(get_development_settings().logging))
    print(f"已添加 {count} 套中文任务评测集。同名或同编号的已有题库保持原样。")
