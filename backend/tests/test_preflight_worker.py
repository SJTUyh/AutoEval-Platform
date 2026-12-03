"""Worker checkpoints and cleanup when an isolated preflight has to yield."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from autoeval.planning import planning_worker as worker
from autoeval.planning.preflight_slots import PreflightDeferred


@pytest.mark.parametrize("shared_block", [False, True])
async def test_preflight_resumes_at_waiting_dataset(monkeypatch, shared_block):
    resource = str(uuid4())
    tasks = [
        {
            "dataset": name,
            "task_id": name,
            "assigned_resource_id": resource,
            "execution_template": {"image_id": "image"},
            "tool": {"revision": "fixed"},
            "compilation": {},
        }
        for name in ["first", "second"]
    ]
    row = SimpleNamespace(
        kind="preflight",
        state="pending",
        started_at=None,
        cancel_requested=False,
        result={},
        payload={"tasks": tasks},
    )
    db = AsyncMock()
    db.get.return_value = row
    db.scalar.return_value = False

    @asynccontextmanager
    async def transaction():
        yield

    @asynccontextmanager
    async def sessions():
        yield db

    db.begin = transaction
    blocked = True
    inspected = []

    async def check(sessions, settings, job, item, check, report, run):
        if blocked and item["dataset"] == "second":
            raise PreflightDeferred("host_capacity", resource)
        inspected.append(item["dataset"])
        if shared_block and item["dataset"] == "second":
            return {
                "dataset_checks": [],
                "supported_datasets": [],
                "execution_ready": False,
                "blocking_reasons": ["node_unavailable"],
            }, True
        await report("preparing", item)
        return {
            "dataset_checks": [],
            "supported_datasets": [item["dataset"]],
            "execution_ready": True,
            "blocking_reasons": [],
            "preflight_evidence": {"checked_at": datetime.now(UTC).isoformat()},
        }, False

    async def save_job(_sessions, _identifier, **values):
        row.state = values.get("state", row.state)
        row.result = {**row.result, **values.get("result", {})}

    async def save_artifact(_session, _settings, _kind, payload):
        return SimpleNamespace(id=uuid4(), payload=payload)

    monkeypatch.setattr(worker, "set_job", save_job)
    monkeypatch.setattr(worker, "cached_isolated_check", check)
    monkeypatch.setattr(worker, "artifact", save_artifact)
    job_id = uuid4()
    with pytest.raises(PreflightDeferred) as first:
        await worker.execute_job(sessions, None, job_id)
    assert first.value.task_id == "second"
    assert list(row.result["task_resources"]) == ["first"]
    blocked = False
    await worker.execute_job(sessions, None, job_id)
    assert row.state == "completed"
    assert inspected == ["first", "second"]
    assert list(row.result["task_resources"]) == inspected
    stages = [event["stage"] for event in row.result["preflight_progress"]["events"]]
    assert stages == ["started", "preparing", "passed"] + (
        ["blocked"] if shared_block else ["preparing", "passed"]
    )
    assert row.result["execution_ready"] is not shared_block


@pytest.mark.parametrize("outcome", [False, OSError("unreachable")])
async def test_cleanup_uncertainty_defers_instead_of_failing(monkeypatch, outcome):
    resource_id = str(uuid4())
    item = {
        "task_id": "check",
        "assigned_resource_id": resource_id,
        "execution_template": {"image_id": "pinned"},
    }
    adapter = AsyncMock()
    adapter.preflight.return_value = {"dataset_checks": []}
    if isinstance(outcome, BaseException):
        adapter.remove.side_effect = outcome
    else:
        adapter.remove.return_value = outcome

    @asynccontextmanager
    async def sessions():
        yield None

    monkeypatch.setattr(worker, "execution_template", lambda *_: item["execution_template"])
    monkeypatch.setattr(worker, "isolated_transport", AsyncMock(return_value=adapter))
    saved = []

    async def checkpoint(result):
        saved.append(result)
        adapter.remove.assert_not_called()

    with pytest.raises(PreflightDeferred) as deferred:
        await worker.preflight_isolated_task(
            sessions, None, uuid4(), item, {}, AsyncMock(), checkpoint=checkpoint
        )
    assert saved[0]["preflight_evidence"]["container_id"] == adapter.ensure.return_value
    assert deferred.value.reason == "cleanup_pending"
    assert deferred.value.resource_id == resource_id
