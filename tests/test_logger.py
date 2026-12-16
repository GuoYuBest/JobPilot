import asyncio
import logging
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from langchain_core.documents import Document
from langchain_core.embeddings import DeterministicFakeEmbedding

import backend.config as config
from backend.config import LoggingSettings, Settings, get_settings, load_settings
from backend.database import open_store
from backend.logger import (
    configure_logging,
    get_logger,
    log_operation,
    log_run,
    request_context,
    shutdown_logging,
)


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    shutdown_logging()


@pytest.fixture
def log_file(tmp_path: Path) -> Path:
    configure_logging(LoggingSettings(directory=tmp_path))
    return tmp_path / "jobpilot.log"


def test_reconfigure_does_not_duplicate_output_or_change_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    root = logging.getLogger()
    original = (root.level, list(root.handlers))
    settings = LoggingSettings(directory=tmp_path)
    logger = get_logger("test")
    configure_logging(settings)
    configure_logging(settings)
    logger.warning("单次输出")
    shutdown_logging()

    assert (root.level, root.handlers) == original
    assert "单次输出" not in caplog.text
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert output.count("单次输出") == 1
        assert "WARNING" in output and "test" in output


def test_environment_and_level_override(tmp_path: Path) -> None:
    logger = get_logger("test")
    configure_logging(LoggingSettings(directory=tmp_path, environment="development"))
    logger.debug("开发调试")
    configure_logging(LoggingSettings(directory=tmp_path, environment="production"))
    logger.debug("生产调试")
    logger.info("生产常规")
    configure_logging(LoggingSettings(directory=tmp_path, level="WARNING"))
    logger.info("低于阈值")
    logger.warning("需要关注")
    logger.critical("无法启动")

    output = (tmp_path / "jobpilot.log").read_text("utf-8")
    assert "开发调试" in output and "生产调试" not in output
    assert "生产常规" in output and "低于阈值" not in output
    assert "需要关注" in output and "无法启动" in output
    assert all(level in output for level in ("DEBUG", "INFO", "WARNING", "CRITICAL"))


def test_request_ids_isolated_across_tasks_and_restored_after_exception(log_file: Path) -> None:
    logger = get_logger("test")

    async def run_worker(name: str) -> None:
        with request_context(name):
            await asyncio.sleep(0)
            logger.info("处理任务 %s", name)

    async def run() -> str:
        with request_context() as outer:
            assert outer and outer != "-"
            await asyncio.gather(run_worker("first"), run_worker("second"))
            with pytest.raises(ValueError), request_context("inner"):
                raise ValueError
            logger.info("恢复外层")
            return outer

    outer_id = asyncio.run(run())
    logger.info("结束请求")
    lines = log_file.read_text("utf-8").splitlines()
    for name in ("first", "second"):
        assert any(f"处理任务 {name}" in s and f"request_id={name}" in s for s in lines)
    assert any("恢复外层" in s and f"request_id={outer_id}" in s for s in lines)
    assert any("结束请求" in s and "request_id=-" in s for s in lines)


def test_operation_reports_stats_duration_and_expected_error(log_file: Path) -> None:
    logger = get_logger("test")
    with log_operation(logger, "模拟检索") as stats:
        stats["命中数"] = 3
    with pytest.raises(ValueError), log_operation(logger, "数据校验", expected=(ValueError,)):
        raise ValueError

    output = log_file.read_text("utf-8")
    assert re.search(r"命中数\D*3", output)
    assert re.search(r"\d+(?:\.\d+)?\s*ms", output)
    assert any("INFO" in s and "模拟检索" in s for s in output.splitlines())
    assert any("WARNING" in s and "数据校验" in s for s in output.splitlines())
    assert "ERROR" not in output


def test_exception_trace_and_messages_are_sanitized_in_both_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(LoggingSettings(directory=tmp_path))
    logger = get_logger("test")
    logger.info("请求参数 api_key=%s", "fake-key-123")
    logger.warning("请求头 Authorization: Bearer fake-token-456")
    failure = RuntimeError("测试简历中的未公开内容")
    with pytest.raises(RuntimeError) as caught, log_operation(logger, "模拟查询"):
        raise failure
    assert caught.value is failure

    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "请求参数" in output and "请求头" in output
        assert "ERROR" in output and "模拟查询" in output
        assert "RuntimeError" in output and "test_logger.py" in output
        assert "fake-key-123" not in output and "fake-token-456" not in output
        assert str(failure) not in output


def test_provider_credentials_and_personal_data_are_redacted_in_both_outputs(
    log_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    logger = get_logger("test")
    fake_token = "ghp_" + "FAKE" * 9
    samples = (
        ("", fake_token),
        ("https://", "private.example.invalid/path"),
        (f"https://private.example.invalid/path?token={fake_token}&q=", "private-query"),
        ("", "applicant@example.invalid"),
        ("", "19900000000"),
        ("验证码=", "000123"),
        ("验证码：", "321654"),
        ("Cookie: session=", "fake-session"),
        ("api_key=", "x1y"),
    )
    for prefix, value in samples:
        logger.info("模拟请求 %s%s", prefix, value)

    for output in (capsys.readouterr().err, log_file.read_text("utf-8")):
        assert output.count("模拟请求") == len(samples)
        for _, value in samples:
            assert value not in output


def test_listener_uses_run_latency_and_keeps_content_private(
    log_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Mock(
        spec_set=["run_type", "latency", "outputs", "error"],
        run_type="retriever",
        latency=0.123456,
        outputs={"documents": ["private-document"]},
        error=None,
    )
    log_run(run)
    run.latency = None
    run.error = "private-error"
    log_run(run)

    for output in (capsys.readouterr().err, log_file.read_text("utf-8")):
        assert re.search(r"INFO.*123\.46\s*ms", output)
        assert re.search(r"ERROR.*\b0\.00\s*ms", output)
        assert "private" not in output


def test_rotation_removes_only_expired_archives(tmp_path: Path) -> None:
    today = date.today()
    yesterday = today - timedelta(days=1)
    old = tmp_path / f"jobpilot.log.{today - timedelta(days=30)}"
    keep = tmp_path / f"jobpilot.log.{today - timedelta(days=29)}"
    unrelated = tmp_path / f"other.log.{today - timedelta(days=90)}"
    active = tmp_path / "jobpilot.log"
    for file in [old, keep, unrelated, active]:
        file.write_text("旧记录", encoding="utf-8")
    stamp = datetime.combine(yesterday, datetime.min.time()).replace(hour=12).timestamp()
    os.utime(active, (stamp, stamp))

    configure_logging(LoggingSettings(directory=tmp_path))
    get_logger("test").info("今日记录")
    assert not old.exists()
    assert keep.exists() and unrelated.exists()
    assert (tmp_path / f"jobpilot.log.{yesterday}").read_text("utf-8") == "旧记录"
    assert "今日记录" in active.read_text("utf-8")
    assert "旧记录" not in active.read_text("utf-8")


def test_file_failure_falls_back_to_console_without_leaking_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = tmp_path / "blocked"
    blocked.touch()
    configure_logging(LoggingSettings(directory=blocked))
    get_logger("test").info("控制台仍可用")
    get_logger("test").info("%d", "fake-sensitive-value")
    output = capsys.readouterr().err
    assert "WARNING" in output and "控制台仍可用" in output
    assert "fake-sensitive-value" not in output


def test_startup_shares_configuration_and_recovers_from_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "settings.json"
    source.write_text('{"wrong":"private-test-data"}', encoding="utf-8")
    monkeypatch.setattr(config, "_active", None)
    with patch.object(
        config, "load_settings", side_effect=lambda **opts: load_settings(source, **opts)
    ) as read:
        with pytest.raises(ValueError):
            get_settings()
        failure = capsys.readouterr().err
        assert "CRITICAL" in failure and "配置加载失败" in failure
        assert "private-test-data" not in failure
        source.write_text('{"logging":{"directory":"logs"}}', encoding="utf-8")
        assert load_settings(source).logging.directory == tmp_path / "logs"
        assert not (tmp_path / "logs").exists()
        with ThreadPoolExecutor(max_workers=4) as pool:
            instances = list(pool.map(lambda _: get_settings(), range(12)))
        assert all(item is instances[0] for item in instances)
        assert read.call_count == 2
    assert get_logger("config") is get_logger("config")
    output = (tmp_path / "logs" / "jobpilot.log").read_text("utf-8")
    assert output.count("配置加载完成") == 1


def test_database_and_langchain_log_only_operational_data(log_file: Path) -> None:
    settings = Settings.model_validate(
        {
            "qdrant": {"path": log_file.parent / "local", "collection": "private_collection"},
            "embedding": {"dimension": 3},
            "retrieval": {"top_k": 1},
        }
    )
    with request_context("request-1"), open_store(settings) as store:
        store.add(1, [1.0, 0.0, 0.0], {"text": "private-payload"})
        store.update(1, [0.0, 1.0, 0.0], {"text": "private-update"})
        assert store.get(1)
        assert store.search([0.0, 1.0, 0.0])
        store.scroll()
        store.delete(1)
        with pytest.raises(KeyError):
            store.update(1, [0.0, 1.0, 0.0], {})

        embeddings = DeterministicFakeEmbedding(size=3)
        store.as_langchain(embeddings).add_documents(
            [Document(page_content="private-doc"), Document(page_content="private-other")]
        )
        hits = store.as_retriever(embeddings).invoke("private-query")
        assert len(hits) == 1
        with pytest.raises(ValueError):
            store.as_retriever(DeterministicFakeEmbedding(size=2)).invoke("private-query")
    output = log_file.read_text("utf-8")
    assert "private" not in output and str(log_file.parent) not in output
    assert output.count("查询向量完成") == 1
    assert output.count("ERROR") == 1
    assert "WARNING" in output and "更新向量失败" in output
    for action in ["新增向量", "更新向量", "删除向量", "分页查询", "向量检索", "文档检索"]:
        assert f"{action}完成" in output
    assert "文档检索完成 | 命中数=1" in output
    assert "文档检索失败" in output
    assert all("request_id=request-1" in line for line in output.splitlines() if " | " in line)
