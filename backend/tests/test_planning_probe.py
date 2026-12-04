"""Actual HTTP/SSE against a local artificial server; no paid endpoints."""

import hashlib
import json
import threading
import time
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import autoeval_planner.probe as planner_probe
import pytest
from autoeval_planner.errors import ProbeError

from autoeval.planning import planning_worker
from autoeval_runtime.planning_runtime import (
    ADAPTOR_REVISION,
    PLANNER_REVISION,
    controlled_failure_reason,
    execute,
    inspect_dataset,
    installed_tool_versions,
)


def test_installed_tool_versions_records_expected_and_actual(monkeypatch):
    monkeypatch.setattr(
        "autoeval_runtime.planning_runtime.installed_revision",
        lambda name: PLANNER_REVISION if name == "autoeval-task-planner" else ADAPTOR_REVISION,
    )
    versions = installed_tool_versions()
    assert versions["planner"]["actual"] == PLANNER_REVISION
    assert versions["adaptor"]["actual"] == ADAPTOR_REVISION


def test_preflight_passes_when_tool_and_scorer_revision_differ(tmp_path, monkeypatch):
    root = tmp_path / "tool"
    root.mkdir()
    scorer = root / "scorer.py"
    scorer.write_text("VALUE = 1\n")
    task = {
        "task_id": "gpqa",
        "dataset": "GPQA",
        "compilation": {
            "config": {"subcommand": "llm_accuracy", "params": {"ais_bench_root": str(root)}},
            "runtime_config": {"datasets_dir": str(tmp_path)},
        },
        "tool": {
            "revision": "a" * 40,
            "scorer_reference": "scorer.py",
            "scorer_sha256": hashlib.sha256(scorer.read_bytes()).hexdigest(),
        },
    }
    monkeypatch.setattr("autoeval_runtime.planning_runtime._git_revision", lambda _: "b" * 40)
    monkeypatch.setattr("autoeval_runtime.planning_runtime._module_importable", lambda *_: True)

    checked = inspect_dataset(task, networks=None, validated={"GPQA"})
    assert checked["blocking_reasons"] == []
    assert checked["blocking_details"] == []
    assert checked["tool_revision"] == "b" * 40
    assert "tool_version_differs" in checked["warnings"]

    task["tool"]["scorer_sha256"] = "0" * 64
    checked = inspect_dataset(task, networks=None, validated={"GPQA"})
    assert checked["blocking_reasons"] == []
    assert "scorer_hash_differs" in checked["warnings"]

    first_use = inspect_dataset(task, networks=None, validated=set())
    assert first_use["blocking_reasons"] == []
    assert "dataset_not_validated" in first_use["warnings"]


def test_preflight_blocks_when_tool_scorer_or_dataset_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("autoeval_runtime.planning_runtime._git_revision", lambda _: None)
    monkeypatch.setattr("autoeval_runtime.planning_runtime._module_importable", lambda *_: True)
    missing_root = tmp_path / "missing"
    task = {
        "task_id": "gpqa",
        "dataset": "GPQA",
        "compilation": {
            "config": {
                "subcommand": "llm_accuracy",
                "params": {"ais_bench_root": str(missing_root)},
            },
            "runtime_config": {"datasets_dir": str(tmp_path)},
        },
        "tool": {"revision": "a" * 40, "scorer_reference": "scorer.py", "scorer_sha256": "0" * 64},
    }
    missing = inspect_dataset(task, networks=None, validated={"GPQA"})
    assert missing["blocking_reasons"] == ["tool_root_unavailable"]
    assert str(missing_root) in missing["blocking_details"][0]["detail"]
    assert missing["blocking_details"][0]["title"]
    assert missing["blocking_details"][0]["action"]

    root = tmp_path / "tool"
    root.mkdir()
    task["compilation"]["config"]["params"]["ais_bench_root"] = str(root)
    scorer_missing = inspect_dataset(task, networks=None, validated={"GPQA"})
    assert scorer_missing["blocking_reasons"] == ["scorer_unavailable"]
    assert str(root / "scorer.py") in scorer_missing["blocking_details"][0]["detail"]

    (root / "scorer.py").write_text("VALUE = 1\n")
    task["tool"]["scorer_sha256"] = hashlib.sha256((root / "scorer.py").read_bytes()).hexdigest()
    data_missing = tmp_path / "data-missing"
    task["compilation"]["runtime_config"]["datasets_dir"] = str(data_missing)
    checked = inspect_dataset(task, networks=None, validated={"GPQA"})
    assert "dataset_path_unavailable" in checked["blocking_reasons"]
    detail = next(
        item for item in checked["blocking_details"] if item["code"] == "dataset_path_unavailable"
    )
    assert str(data_missing) in detail["detail"]


def test_preflight_passes_when_harbor_revision_differs(tmp_path, monkeypatch):
    task = {
        "task_id": "deepswe",
        "dataset": "DeepSWE",
        "tool": {"revision": "a" * 40},
        "compilation": {
            "config": {
                "subcommand": "harbor_agent",
                "params": {"ais_bench_root": str(tmp_path), "path": str(tmp_path)},
            }
        },
    }
    monkeypatch.setattr("autoeval_runtime.planning_runtime.harbor_available", lambda _: True)
    monkeypatch.setattr(
        "autoeval_runtime.planning_runtime.harbor_actual_revision", lambda _: "b" * 40
    )
    monkeypatch.setattr(
        "autoeval_runtime.planning_runtime.check_tool_environment", lambda config: True
    )
    monkeypatch.setattr(
        "autoeval_runtime.planning_runtime.check_task_selection", lambda config, mounts: True
    )

    checked = inspect_dataset(task, networks=1, validated={"DeepSWE"})
    assert checked["blocking_reasons"] == []
    assert checked["tool_revision"] == "b" * 40
    assert "harbor_version_differs" in checked["warnings"]

    blocked = inspect_dataset(task, networks=None, validated={"DeepSWE"})
    assert "harbor_network_unavailable" in blocked["blocking_reasons"]


@pytest.mark.parametrize("networks", [1, None])
def test_harbor_preflight_reports_invalid_selection_before_acceptance(tmp_path, monkeypatch, networks):
    monkeypatch.setattr("autoeval_runtime.planning_runtime.harbor_available", lambda _: True)
    monkeypatch.setattr(
        "autoeval_runtime.planning_runtime.harbor_actual_revision", lambda _: None
    )
    monkeypatch.setattr(
        "autoeval_runtime.planning_runtime.check_tool_environment", lambda config: True
    )
    monkeypatch.setattr(
        "autoeval_runtime.planning_runtime.check_task_selection", lambda config, mounts: False
    )
    task = {
        "task_id": "deepswe",
        "dataset": "DeepSWE",
        "tool": {"revision": "a" * 40},
        "compilation": {
            "config": {
                "subcommand": "harbor_agent",
                "params": {"ais_bench_root": str(tmp_path), "path": str(tmp_path)},
            },
        },
    }

    checked = inspect_dataset(task, networks=networks, validated=set())

    assert checked["warnings"] == ["dataset_not_validated"]
    assert checked["blocking_reasons"] == [
        "task_selection_preflight_failed",
        *([] if networks else ["harbor_network_unavailable"]),
    ]
    assert checked["blocking_details"][0]["code"] == "task_selection_preflight_failed"


def test_controlled_failure_reason_maps_capability_errors_without_third_party_text():
    assert (
        controlled_failure_reason({"kind": "adaptor"}, ValueError("Tool unavailable: scorer_unavailable"))
        == "tool_unavailable"
    )
    assert (
        controlled_failure_reason({"kind": "adaptor"}, ValueError("Adaptor unavailable"))
        == "adaptor_unavailable"
    )
    assert (
        controlled_failure_reason({"kind": "adaptor"}, ValueError("Planner unavailable"))
        == "planner_unavailable"
    )
    assert (
        controlled_failure_reason({"kind": "adaptor"}, ValueError("third-party secret text"))
        == "controlled_job_failed"
    )


def test_blocked_dataset_includes_read_only_blocking_details():
    item = {
        "task_id": "gpqa",
        "dataset": "GPQA",
        "assigned_resource_id": "node",
        "execution_template": {"image_id": "sha256:" + "a" * 64},
        "tool": {"revision": "b" * 40},
        "compilation": {"config": {"subcommand": "llm_accuracy", "params": {}}},
    }
    blocked = planning_worker.blocked_dataset(item, "ssh_execution_template_changed")
    detail = blocked["blocking_details"][0]
    assert detail["code"] == "ssh_execution_template_changed"
    assert detail["title"] and detail["detail"] and detail["action"]
    assert blocked["dataset_checks"][0]["blocking_details"][0]["code"] == detail["code"]


async def test_blocking_details_reach_job_result_but_not_resource_artifact(monkeypatch):
    inputs = {
        "resource_id": "node",
        "resource_kind": "customer_ssh",
        "tasks": [
            {
                "task_id": "gpqa",
                "dataset": "GPQA",
                "assigned_resource_id": "node",
                "compilation": {
                    "config": {"subcommand": "llm_accuracy", "params": {"ais_bench_root": "/benchmark"}}
                },
                "tool": {"revision": "a" * 40},
            }
        ],
    }
    row = SimpleNamespace(payload=inputs, state="pending", kind="preflight", cancel_requested=False)

    @asynccontextmanager
    async def begin():
        yield

    session = MagicMock()
    session.get = AsyncMock(return_value=row)
    session.begin.return_value = begin()

    @asynccontextmanager
    async def sessions():
        yield session

    detail = {
        "code": "tool_root_unavailable",
        "title": "工具目录不可用",
        "detail": "AISBench 工具根目录不存在或不是目录：/benchmark",
        "action": "登记该服务器实际的 AISBench 源码目录",
    }
    adapter = AsyncMock()
    adapter.preflight.return_value = {
        "execution_ready": False,
        "planner_ready": True,
        "supported_datasets": [],
        "blocking_reasons": ["tool_root_unavailable"],
        "blocking_details": [detail],
        "dataset_checks": [
            {
                "task_id": "gpqa",
                "blocking_reasons": ["tool_root_unavailable"],
                "blocking_details": [detail],
            }
        ],
    }
    monkeypatch.setattr(planning_worker, "transport", AsyncMock(return_value=adapter))
    saved_payloads = []

    async def fake_artifact(active_session, settings, kind, payload):
        saved_payloads.append(payload)
        return SimpleNamespace(id=uuid4(), payload=payload)

    completed = {}

    async def fake_set_job(active_sessions, identifier, **values):
        completed.update(values)

    monkeypatch.setattr(planning_worker, "artifact", fake_artifact)
    monkeypatch.setattr(planning_worker, "set_job", fake_set_job)

    await planning_worker.execute_job(sessions, None, uuid4())

    assert "blocking_details" not in json.dumps(saved_payloads[0])
    result = completed["result"]
    assert result["blocking_details"] == [detail]
    assert result["dataset_checks"][0]["blocking_details"] == [detail]


@pytest.mark.parametrize(
    "mode",
    ["sse", "fallback", "missing_usage", "rate_limit", "auth", "timeout", "incompatible"],
)
def test_probe_sse_fallback_missing_usage_and_failure(tmp_path, monkeypatch, mode):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            assert self.headers["Authorization"] == "Bearer TEST-only"
            if mode == "timeout":
                time.sleep(0.2)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if (
                mode in {"rate_limit", "auth", "incompatible"}
                or mode == "fallback"
                and body.get("stream")
            ):
                status = {"rate_limit": 429, "auth": 401}.get(mode, 400)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b"TEST-failure")
                return
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [{"choices": [{"delta": {"content": "TEST artificial response"}}]}]
                if mode != "missing_usage":
                    chunks.append({"choices": [], "usage": {"completion_tokens": 8}})
                for chunk in chunks:
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "choices": [{"message": {"content": "TEST artificial"}}],
                            "usage": {"completion_tokens": 8},
                        }
                    ).encode()
                )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    spec = {
        "kind": "planner_probe",
        "credential": "runtime-only",
        "options": {
            "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            "model": "TEST-local-only",
            "concurrency_levels": [1],
            "requests_per_level": 1,
            "prompt_tokens": 8,
            "max_tokens": 16,
        },
    }
    (tmp_path / "credential.json").write_text('{"value":"TEST-only"}')
    monkeypatch.setattr(
        "autoeval_runtime.planning_runtime.installed_revision",
        lambda name: "0ee9abf49a57c5accc62df8900693cdcea88ea9a",
    )
    if mode == "timeout":
        original = planner_probe.run_probe
        monkeypatch.setattr(
            planner_probe,
            "run_probe",
            lambda **kwargs: original(**{**kwargs, "timeout": 0.05}),
        )
    try:
        if mode in {"rate_limit", "auth", "timeout", "incompatible"}:
            with pytest.raises(ProbeError) as error:
                execute(tmp_path, spec)
            expected = {
                "rate_limit": "probe_rate_limited",
                "auth": "probe_authentication_failed",
                "timeout": "probe_timeout",
                "incompatible": "probe_protocol_incompatible",
            }[mode]
            assert controlled_failure_reason(spec, error.value) == expected
        else:
            result = execute(tmp_path, spec)
            assert result["curve"]["levels"][0]["decode_tps"] > 0
            assert result["curve"]["levels"][0]["usage_estimated"] == (mode == "missing_usage")
            assert "TEST-only" not in json.dumps(result)
        assert len(requests) == (2 if mode in {"fallback", "incompatible"} else 1)
        assert not (tmp_path / "credential.json").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


async def test_real_docker_controlled_runtime_without_generation():
    import asyncio
    import os
    import uuid

    from autoeval.planning.planning_transport import PlanningDocker
    from autoeval.resources import inspect_executor

    if os.getenv("AE_PLANNING_DOCKER_TEST") != "1":
        pytest.skip("Explicit Docker flag required")
    observed = inspect_executor("docker", "autoeval-demo-executor-1")
    adapter = PlanningDocker("docker", observed["container_id"], observed["image_id"])
    snapshot = await adapter.preflight()
    assert snapshot["cpu_cores"] > 0
    assert snapshot["mem_mb"] > 0
    assert snapshot["node_id"]
    key = str(uuid.uuid4())
    spec = {"kind": "framework_smoke", "duration_seconds": 0}
    job = await adapter.submit(spec, key)
    await adapter.submit(spec, key)
    for _ in range(20):
        status = await adapter.status(job)
        if status.state == "succeeded":
            break
        await asyncio.sleep(0.1)
    assert status.state == "succeeded"
    assert (await adapter.collect(job))["result"]["model_called"] is False
    assert (await adapter.cleanup(job))["cleaned"]
