"""可选在线 badcase 检测：参数注入、监控投影与执行期增量采集。"""

import json
import uuid
from collections import deque
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from autoeval.evaluation.task_monitor import normalize, safe_task
from autoeval.planning.schemas import TaskInput
from autoeval_runtime.planning_runtime import OnlineBadcaseObserver


def task_payload(dataset="GPQA"):
    return {
        "task_id": dataset.replace("-", "_"),
        "dataset": dataset,
        "compilation_id": str(uuid.uuid4()),
        "manifest_id": str(uuid.uuid4()),
    }


def test_task_input_hides_disabled_switch():
    body = task_payload()
    assert "online_badcase" not in TaskInput(**body).model_dump(mode="json")
    enabled = TaskInput(**body, online_badcase=True).model_dump(mode="json")
    assert enabled["online_badcase"] is True


def compiled(subcommand="llm_accuracy", params=None, locked=None):
    return {
        "input_ready": True,
        "adaptor_revision": "955089ab32ef696c231d628f5ad0d9da28f430c4",
        "credential_binding": {"target_id": None},
        "config": {
            "tool": "ais_bench",
            "subcommand": subcommand,
            "params": params
            if params is not None
            else {"datasets": ["gpqa"], "batch_size": 1, "model_type": "vllm_api_general_chat"},
        },
        "locked_fields": {"params.batch_size": 1, **(locked or {})},
        "runtime_config": {},
    }


class Session:
    """Return one compilation payload per task, keyed by compilation id."""

    def __init__(self, payloads, profiles=None, benchmarks=None, assets=None):
        self.payloads = payloads
        self.profiles = deque(profiles or [])
        self.benchmarks = benchmarks or {}
        self.assets = assets or {}

    async def get(self, model, key):
        name = model.__name__
        if name == "StandardInputCompilation":
            return SimpleNamespace(payload=self.payloads[key], input_id=key, sha256="b" * 64)
        if name == "DatasetManifest":
            return SimpleNamespace(
                id=key,
                dataset_version_id=key,
                scope="full",
                sha256="c" * 64,
                sample_count=2,
            )
        if name == "AssetVersion":
            return SimpleNamespace(asset_id=key)
        if name == "Asset":
            return SimpleNamespace(asset_key=self.assets[key])
        if name == "StandardInputVersion":
            return SimpleNamespace(
                benchmark=self.benchmarks[key],
                source_model="fixture",
                revision="r",
                repository="repo",
                payload={},
            )
        return None

    async def scalar(self, query):
        return self.profiles.popleft() if self.profiles else None


def profile():
    return SimpleNamespace(
        full_manifest_id=uuid.uuid4(),
        lite_manifest_id=uuid.uuid4(),
        sha256="d" * 64,
        contract={"family": "ais_bench", "revision": "r"},
    )


async def resolve_tasks(monkeypatch, tasks, *, compiled_pin=None, current_pin=None):
    """Run resolve_inputs over one request; returns inputs or the HTTPException."""
    from fastapi import HTTPException

    from autoeval.planning import PlanInput, resolve_inputs

    payloads = {}
    benchmarks = {}
    assets = {}
    request_tasks = []
    profiles = []
    for dataset, payload, online_badcase in tasks:
        compilation_id = uuid.uuid4()
        manifest_id = uuid.uuid4()
        payload["credential_binding"] = {"target_id": None}
        payloads[compilation_id] = payload
        benchmarks[compilation_id] = "GPQA_Diamond" if dataset == "GPQA" else dataset
        assets[manifest_id] = "GPQA" if dataset == "GPQA" else dataset
        profiles.append(profile())
        request_tasks.append(
            {
                "task_id": dataset.replace("-", "_"),
                "dataset": dataset,
                "compilation_id": str(compilation_id),
                "manifest_id": str(manifest_id),
                "online_badcase": online_badcase,
            }
        )

    body = PlanInput(
        target_id=str(uuid.uuid4()),
        resource_id=str(uuid.uuid4()),
        resource_kind="customer_ssh",
        tasks=request_tasks,
    )
    for payload in payloads.values():
        payload["credential_binding"] = {"target_id": str(body.target_id), **(compiled_pin or {})}

    async def target(*args):
        return {"model": "FIXTURE", "base_url": "https://fixture.invalid", **(current_pin or {})}

    monkeypatch.setattr("autoeval.evaluation.inputs.target_data", target)
    monkeypatch.setattr(
        "autoeval.evaluation.inputs.read_manifest",
        lambda settings, manifest: {
            "samples": [{"sample_id": "s0", "sha256": "1"}, {"sample_id": "s1", "sha256": "2"}]
        },
    )
    monkeypatch.setattr(
        "autoeval.planning.planning_transport.select_execution_template",
        lambda *args, **kwargs: (str(body.resource_id), {}),
    )
    try:
        return await resolve_inputs(
            Session(payloads, profiles, benchmarks, assets),
            SimpleNamespace(archived_manifest_ids=[]),
            body,
        )
    except HTTPException as exc:
        return exc


async def resolve(monkeypatch, payload, online_badcase, dataset="GPQA"):
    return await resolve_tasks(monkeypatch, [(dataset, payload, online_badcase)])


def generation_kwargs(inputs, index=0):
    return inputs["tasks"][index]["compilation"]["config"]["params"].get("generation_kwargs") or {}


async def test_key_rotation_requires_current_compilation(monkeypatch):
    current = {"target_version_id": str(uuid.uuid4())}
    for old in ({}, {"target_version_id": str(uuid.uuid4())}):
        error = await resolve_tasks(monkeypatch, [("GPQA", compiled(), False)],
                                    compiled_pin=old, current_pin=current)
        assert error.status_code == 409 and "重新编译" in error.detail
    inputs = await resolve_tasks(monkeypatch, [("GPQA", compiled(), False)],
                                 compiled_pin=current, current_pin=current)
    assert inputs["target_version_id"] == current["target_version_id"]


async def test_resolve_inputs_injects_tag_only_detector(monkeypatch):
    inputs = await resolve(monkeypatch, compiled(), True)
    assert generation_kwargs(inputs)["online_badcase"] == {"abort": False}
    assert inputs["tasks"][0]["compilation"]["config"]["params"]["dump_eval_details"] is True
    assert inputs["tasks"][0]["online_badcase"] is True


async def test_resolve_inputs_keeps_detection_off_by_default(monkeypatch):
    inputs = await resolve(monkeypatch, compiled(), False)
    assert "online_badcase" not in generation_kwargs(inputs)


async def test_resolve_inputs_strips_preset_detection_when_switch_is_off(monkeypatch):
    """A submitted template may preset abort=true; the off switch must remove it."""
    preset = {
        "datasets": ["gpqa"],
        "batch_size": 1,
        "model_type": "vllm_api_general_chat",
        "generation_kwargs": {
            "temperature": 0,
            "online_badcase": {"abort": True, "min_chars": 120},
        },
    }
    locked = {"params.generation_kwargs.online_badcase.abort": True}
    inputs = await resolve(monkeypatch, compiled(params=preset, locked=locked), False)
    assert "online_badcase" not in generation_kwargs(inputs)
    assert generation_kwargs(inputs)["temperature"] == 0
    assert "params.generation_kwargs.online_badcase.abort" not in inputs["tasks"][0][
        "compilation"
    ]["locked_fields"]


async def test_resolve_inputs_overrides_preset_abort_when_switch_is_on(monkeypatch):
    preset = {
        "datasets": ["gpqa"],
        "batch_size": 1,
        "model_type": "vllm_api_general_chat",
        "generation_kwargs": {"online_badcase": {"abort": True, "min_chars": 120}},
    }
    inputs = await resolve(monkeypatch, compiled(params=preset), True)
    assert generation_kwargs(inputs)["online_badcase"] == {"abort": False, "min_chars": 120}


async def test_resolve_inputs_rejects_agent_dataset(monkeypatch):
    from fastapi import HTTPException

    exc = await resolve(monkeypatch, compiled("harbor_agent"), True, dataset="DeepSWE")
    assert isinstance(exc, HTTPException) and exc.status_code == 422


async def test_mixed_dataset_keeps_agent_task_without_detection(monkeypatch):
    """GPQA on + DeepSWE off must submit as one accepted request."""
    agent_params = {
        "batch_size": 1,
        "n_concurrent_trials": 1,
        "agent_name": "fixture",
        "path": "/tmp/tasks",
        "model_names": ["fixture"],
        "api_base": "https://fixture.invalid",
    }
    inputs = await resolve_tasks(
        monkeypatch,
        [
            ("GPQA", compiled(), True),
            ("DeepSWE", compiled("harbor_agent", params=agent_params), False),
        ],
    )
    assert isinstance(inputs, dict), inputs
    assert inputs["tasks"][0]["online_badcase"] is True
    assert generation_kwargs(inputs, 0)["online_badcase"] == {"abort": False}
    assert inputs["tasks"][1].get("online_badcase") is None
    assert "online_badcase" not in generation_kwargs(inputs, 1)


def contract(case_ids=("0", "1"), slice_map=None, dataset_abbr="GPQA_diamond"):
    return {
        "model_abbr": "fixture",
        "dataset_abbr": dataset_abbr,
        "case_ids": list(case_ids),
        "sample_ids": {case_id: f"gpqa_diamond:{case_id}" for case_id in case_ids},
        "dataset": "GPQA",
        **({"slice_index_to_tool_id": slice_map} if slice_map else {}),
    }


def observation(hits=2):
    return {
        "enabled": True,
        "hits": hits,
        "aborted": -1,
        "max_out_len_hits": 1,
        "wasted_chars": 128,
        "wasted_ms": 456,
        "details": [
            {
                "case_id": "c" * 100,
                "reason": "short_cycle",
                "detected_at_chars": 200,
                "total_chars": 320,
                "wasted_ms": 10,
                "aborted": True,
                "max_out_len_hit": "not-a-bool",
                "prediction": "secret model text",
            }
        ]
        * 30,
    }


def test_monitor_projection_bounds_online_badcase():
    stamp = datetime.now(UTC).isoformat()
    task = {
        "task_name": "fixture",
        "status": "running",
        "observed_at": stamp,
        "online_badcase": observation(),
    }
    projection = normalize(task, {"task_name": "fixture"}, "aisbench_native_predictions", stamp)
    value = projection["online_badcase"]
    assert value["enabled"] is True and value["hits"] == 2
    assert value["aborted"] is None and value["max_out_len_hits"] == 1
    assert len(value["details"]) == 20
    detail = value["details"][0]
    assert len(detail["case_id"]) == 64
    assert detail["max_out_len_hit"] is None
    assert "prediction" not in detail
    archived = safe_task(task)["online_badcase"]
    assert archived == value


def test_monitor_projection_keeps_missing_duration_absent():
    stamp = datetime.now(UTC).isoformat()
    task = {
        "task_name": "fixture",
        "status": "running",
        "observed_at": stamp,
        "online_badcase": {"enabled": True, "hits": 3, "wasted_ms": None, "wasted_ms_samples": 0},
    }
    projection = normalize(task, {"task_name": "fixture"}, "aisbench_native_predictions", stamp)
    value = projection["online_badcase"]
    assert value["hits"] == 3 and value["wasted_ms"] is None
    assert value["wasted_ms_samples"] == 0


def test_monitor_projection_ignores_invalid_payload():
    stamp = datetime.now(UTC).isoformat()
    task = {"task_name": "fixture", "status": "running", "online_badcase": "raw"}
    projection = normalize(task, {"task_name": "fixture"}, "aisbench_native_predictions", stamp)
    assert projection["online_badcase"] is None


async def test_publish_forwards_online_badcase(monkeypatch):
    from autoeval.planning import planning_observations

    captured = {}

    async def save(sessions, settings, binding_id, task, source, observed_at, kind="live"):
        captured.update(task)

    class SessionContext:
        async def __aenter__(self):
            class Inner:
                async def scalar(self, query):
                    return SimpleNamespace(id=uuid.uuid4(), latest={"finish_count": 1})

            return Inner()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(planning_observations, "save_observation", save)
    child_id = uuid.uuid4()
    child = SimpleNamespace(id=child_id, payload={"samples": [{"sample_id": "s0"}]})
    progress = {
        "source": "aisbench_native_predictions",
        "job_id": str(child_id),
        "finish_count": 2,
        "total_count": 4,
        "observed_at": datetime.now(UTC).isoformat(),
        "online_badcase": observation(3),
    }
    await planning_observations.publish(
        SessionContext, SimpleNamespace(), uuid.uuid4(), child, progress
    )
    assert captured["online_badcase"]["hits"] == 3


def write_records(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def hit(case_id, **badcase):
    payload = {"reason": "short_cycle", "detected_at_chars": 200, "total_chars": 320, "wasted_ms": 10}
    payload.update(badcase)
    return {
        "data_abbr": "GPQA_diamond",
        "id": int(case_id) if str(case_id).isdigit() else case_id,
        "online_badcase": payload,
    }


def test_observer_reads_incrementally_and_dedupes(tmp_path):
    output = tmp_path / "output"
    predictions = output / "20261123_080000" / "predictions" / "fixture" / "gpqa.jsonl"
    write_records(predictions, [hit("0"), {"data_abbr": "GPQA_diamond", "id": 1, "success": True}])
    observer = OnlineBadcaseObserver(output, contract(("0", "1", "2")))
    first = observer.poll()
    assert first["hits"] == 1
    assert first["wasted_chars"] == 120 and first["wasted_ms"] == 10
    assert first["wasted_ms_samples"] == 1
    write_records(
        predictions,
        [hit("0"), hit("2", reason="long_segment", repeat_chars=64, max_out_len_hit=True)],
    )
    second = observer.poll()
    assert second["hits"] == 2 and second["max_out_len_hits"] == 1
    assert second["wasted_chars"] == 240
    assert [row["case_id"] for row in second["details"]] == [
        "gpqa_diamond:0",
        "gpqa_diamond:2",
    ]


def test_observer_maps_slice_indices_to_frozen_samples(tmp_path):
    """A [4:6] slice reports the manifest samples, not the tool-local indices."""
    output = tmp_path / "output"
    predictions = output / "20261123_080000" / "predictions" / "fixture" / "gpqa.jsonl"
    observations = contract(("4", "5"), slice_map={"0": "4", "1": "5"})
    observations["sample_ids"] = {"4": "gpqa_diamond:4", "5": "gpqa_diamond:5"}
    write_records(predictions, [hit("0"), hit("1")])
    value = OnlineBadcaseObserver(output, observations).poll()
    assert [row["case_id"] for row in value["details"]] == [
        "gpqa_diamond:4",
        "gpqa_diamond:5",
    ]
    assert [row["native_case_id"] for row in value["details"]] == ["0", "1"]


def test_case_contract_publishes_slice_mapping():
    from autoeval.planning.planning_observations import case_contract

    task = {
        "dataset": "GPQA",
        "compilation": {
            "config": {
                "params": {
                    "abbr": "fixture",
                    "datasets": ["gpqa"],
                    "dataset_test_range": "[4:6]",
                }
            }
        },
        "samples": [
            {"sample_id": "gpqa_diamond:4", "tool_case_id": "4"},
            {"sample_id": "gpqa_diamond:5", "tool_case_id": "5"},
        ],
    }
    value = case_contract(task)
    assert value["slice_index_to_tool_id"] == {"0": "4", "1": "5"}
    assert value["sample_ids"] == {"4": "gpqa_diamond:4", "5": "gpqa_diamond:5"}


def test_observer_ignores_other_datasets_and_unfrozen_cases(tmp_path):
    output = tmp_path / "output"
    predictions = output / "20261123_080000" / "predictions" / "fixture" / "gpqa.jsonl"
    rows = [
        {**hit("0"), "data_abbr": "mmmu_pro"},
        hit("9"),
        hit("0"),
    ]
    write_records(predictions, rows)
    value = OnlineBadcaseObserver(output, contract(("0", "1"))).poll()
    assert value["hits"] == 1
    assert [row["case_id"] for row in value["details"]] == ["gpqa_diamond:0"]


def test_observer_reports_duration_coverage(tmp_path):
    output = tmp_path / "output"
    predictions = output / "20261123_080000" / "predictions" / "fixture" / "gpqa.jsonl"
    write_records(predictions, [hit("0", wasted_ms=None), hit("1", wasted_ms=0)])
    value = OnlineBadcaseObserver(output, contract(("0", "1"))).poll()
    assert value["hits"] == 2
    assert value["wasted_ms"] == 0 and value["wasted_ms_samples"] == 1

    missing = tmp_path / "missing"
    other = missing / "20261123_080000" / "predictions" / "fixture" / "gpqa.jsonl"
    write_records(other, [hit("0", wasted_ms=None)])
    absent = OnlineBadcaseObserver(missing, contract(("0", "1"))).poll()
    assert absent["wasted_ms"] is None and absent["wasted_ms_samples"] == 0


def test_observer_bounds_details_and_resets_rewritten_file(tmp_path):
    output = tmp_path / "output"
    predictions = output / "20261123_080000" / "predictions" / "fixture" / "gpqa.jsonl"
    case_ids = tuple(str(i) for i in range(25))
    write_records(predictions, [hit(case_id, wasted_ms=None) for case_id in case_ids])
    observer = OnlineBadcaseObserver(output, contract(case_ids))
    value = observer.poll()
    assert value["hits"] == 25 and len(value["details"]) == 20
    # A rewritten file must not keep stale offsets or duplicate counters.
    predictions.write_text(json.dumps(hit("0", wasted_ms=None)) + "\n", encoding="utf-8")
    reset = observer.poll()
    assert reset["hits"] == 1
    assert [row["case_id"] for row in reset["details"]] == ["gpqa_diamond:0"]


def test_observer_is_noop_without_predictions(tmp_path):
    value = OnlineBadcaseObserver(tmp_path / "output", contract()).poll()
    assert value == {
        "enabled": True,
        "hits": 0,
        "aborted": 0,
        "max_out_len_hits": 0,
        "wasted_chars": 0,
        "wasted_ms": None,
        "wasted_ms_samples": 0,
        "details": [],
    }


def test_observer_tolerates_partial_records(tmp_path):
    output = tmp_path / "output"
    predictions = output / "predictions" / "fixture" / "gpqa.jsonl"
    predictions.parent.mkdir(parents=True)
    predictions.write_text(
        '{"data_abbr": "GPQA_diamond", "id": 0, "online_badcase": {"reason": "short',
        encoding="utf-8",
    )
    observer = OnlineBadcaseObserver(output, contract())
    assert observer.poll()["hits"] == 0
    with predictions.open("a", encoding="utf-8") as handle:
        handle.write('_cycle"}}\n')
    assert observer.poll()["hits"] == 1


@pytest.mark.parametrize("value", [None, [], {"enabled": True}])
def test_monitor_projection_handles_missing_counters(value):
    stamp = datetime.now(UTC).isoformat()
    task = {"task_name": "fixture", "status": "running", "online_badcase": value}
    projection = normalize(task, {"task_name": "fixture"}, "aisbench_native_predictions", stamp)
    assert projection["online_badcase"] is None or projection["online_badcase"]["hits"] is None
