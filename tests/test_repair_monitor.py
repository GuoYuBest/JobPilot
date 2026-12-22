"""在隔离 HTTP 请求中核对修复关联的只读展示。"""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from workbench.agents import ROLE_REGISTRY, Role
from workbench.monitor.backend import case_api, monitor_api, task_api
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.intent.intent_recognition import IntentDecision, Target
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.task_store import DevelopmentTask, RepairOrigin, repair_task_id

_ORIGIN = "http://127.0.0.1:8765"
_HEADERS = {"Origin": _ORIGIN, "Sec-Fetch-Site": "same-origin"}
_SOURCE = "a" * 32
_CASE = "b" * 32
_VERSION = "c" * 64
_DETAIL = {"id": _CASE, "origin": "workbench", "request_id": _SOURCE, "version": _VERSION}


@pytest.fixture
def linked() -> DevelopmentTask:
    role = Role.BACKEND_DEVELOPER
    return DevelopmentTask(
        request_id=repair_task_id(_SOURCE),
        revision=1,
        request=ChatRequest(text="模拟的本机修复范围"),
        source="manual",
        state=TaskState(
            dispatch_runs=(),
            decision=IntentDecision(
                intent="execution",
                summary="修复工作台开工签收缺口",
                targets=[
                    Target(role=role, capability=ROLE_REGISTRY[role].capability, optional=False)
                ],
            ),
        ),
        repair_origin=RepairOrigin(
            request_id=_SOURCE,
            revision=6,
            case_id=_CASE,
            case_version=_VERSION,
            scope="frontend_preflight",
        ),
    )


@pytest.fixture
def browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(monitor_api, "get_llm_log_directory", lambda _: tmp_path)
    with TestClient(monitor_api.create_app(), base_url=_ORIGIN, headers=_HEADERS) as client:
        yield client


def test_task_link_displays_source_without_exposing_binding_metadata(
    browser: TestClient, linked: DevelopmentTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = DevelopmentTask(
        request_id=_SOURCE, revision=6, request=ChatRequest(text="模拟原任务"), source="manual"
    )
    tasks = {linked.request_id: linked, _SOURCE: legacy}
    monkeypatch.setattr(task_api, "get_development_task", tasks.get)
    start = Mock(side_effect=AssertionError("只读任务详情不能调度角色"))
    monkeypatch.setattr(task_api, "decide_development_task", start)
    response = browser.get(f"/api/tasks/{linked.request_id}")
    assert response.status_code == 200
    view = response.json()
    assert view["repair_source_request_id"] == _SOURCE
    assert view["status"] == "ready" and view["actions"] == ["confirm", "cancel"]
    assert not view["requires_execution_authorization"] and view["tasks"] == []
    assert "repair_origin" not in view and _VERSION not in response.text
    original = browser.get(f"/api/tasks/{_SOURCE}")
    assert original.status_code == 200 and "repair_source_request_id" not in original.json()
    start.assert_not_called()


def test_case_links_only_the_matching_saved_workbench_case(
    browser: TestClient, linked: DevelopmentTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookup = Mock(return_value=linked)
    monkeypatch.setattr(case_api, "read_repair_task", lookup)
    failure = Mock(side_effect=AssertionError("读取关联不可写入案例"))
    monkeypatch.setattr(case_api, "process_case", failure)
    data = _DETAIL.copy()
    history = {"items": [data], "invalid": 0}
    monkeypatch.setattr(
        case_api, "read_history", lambda _, case_id, **__: data if case_id else history
    )
    payload = {"id": _CASE}
    response = browser.post("/api/cases/detail", json=payload)
    assert response.status_code == 200
    assert response.json() == {**_DETAIL, "repair_request_id": linked.request_id}
    assert data == _DETAIL
    lookup.assert_called_once_with(_SOURCE)
    assert browser.get("/api/cases").json() == history
    lookup.assert_called_once_with(_SOURCE)

    data["id"] = "d" * 32
    other_case = browser.post("/api/cases/detail", json={"id": data["id"]})
    assert "repair_request_id" not in other_case.json()
    lookup.reset_mock()
    data.update(id=_CASE, origin="desktop")
    desktop = browser.post("/api/cases/detail", json=payload)
    assert "repair_request_id" not in desktop.json()
    lookup.assert_not_called()

    data.update(origin="workbench")
    lookup.side_effect = OSError("模拟关联快照临时不可用")
    unavailable = browser.post("/api/cases/detail", json=payload)
    assert unavailable.status_code == 200 and unavailable.json() == _DETAIL
    failure.assert_not_called()
