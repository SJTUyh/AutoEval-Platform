"""Input-only completion preserves constraints and never invents environment values."""

import copy
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoeval.catalog.standard_inputs import (
    Bundle,
    CompileInput,
    autocomplete_template,
    compile_config,
    digest,
    discover,
)


@pytest.mark.parametrize("filename", ["upstream.json", "minimax.json"])
def test_completion_uses_pinned_constraints_and_preserves_original(filename):
    bundle = Bundle.model_validate_json(
        (Path(__file__).parent / "fixtures/standard_inputs" / filename).read_bytes()
    )
    for entry in discover(bundle):
        original = copy.deepcopy(entry)
        template = autocomplete_template(entry)
        assert template["subcommand"] == entry["mapping"]["subcommand"]
        assert template["params"]["max_num_workers"] == 1
        assert digest(template) == digest(autocomplete_template(entry))
        result = compile_config(entry, CompileInput(input_policy="repository"))
        assert "startup_template_required" not in result["blocking_reasons"]
        assert "model_mapping_missing" in result["blocking_reasons"]
        assert "tool_root_missing" in result["blocking_reasons"]
        assert not result["input_ready"] and not result["execution_enabled"]
        assert result["approval_status"] == "not_required"
        assert entry == original
        assert "api_key" not in str(result)


def test_repository_readiness_does_not_require_runtime_or_accept_fabricated_template():
    from autoeval.catalog.standard_inputs import input_readiness

    bundle = Bundle.model_validate_json(
        (Path(__file__).parent / "fixtures/standard_inputs/upstream.json").read_bytes()
    )
    entry = discover(bundle)[0]
    result = compile_config(
        entry,
        CompileInput(input_policy="repository", template={"params": {"max_num_workers": 234}}),
    )
    assert "startup_template_required" not in result["blocking_reasons"]
    assert result["config"]["params"]["max_num_workers"] != 234
    assert input_readiness(entry)["standard_config_status"] == "missing"
    entry["files"]["benchmark_config.json"] = entry["files"]["standard_config.json"]
    assert input_readiness(entry)["standard_config_status"] == "complete"
    assert input_readiness(entry)["environment_status"] == "not_verified"


def test_registered_paths_require_unique_directory(tmp_path, monkeypatch):
    from autoeval.catalog.standard_environment import repository_environment

    entry = next(
        row
        for row in discover(
            Bundle.model_validate_json(
                (Path(__file__).parent / "fixtures/standard_inputs/upstream.json").read_bytes()
            )
        )
        if row["benchmark"] == "GPQA_Diamond"
    )
    nodes = [uuid.uuid4(), uuid.uuid4()]
    image = {
        "version": "test",
        "image_id": "sha256:" + "9" * 64,
        "aisbench_revision": "1" * 40,
        "harbor_revision": "2" * 40,
        "tool_root": "/benchmark",
    }
    path = tmp_path / "inventory.json"
    path.write_text(
        json.dumps(
            {
                "aisbench_runtime": image,
                str(nodes[0]): {"datasets": {"GPQA": ["/one"]}},
                str(nodes[1]): {"datasets": {"GPQA": ["/two"]}},
            }
        )
    )
    monkeypatch.setenv("AE_PLANNING_CONTAINER_CONFIG", str(path))
    body = CompileInput(input_policy="repository")
    settings = SimpleNamespace()
    with pytest.raises(ValueError, match="多个数据目录"):
        repository_environment(entry, body, settings, nodes)
    only = repository_environment(entry, body, settings, nodes[:1])
    assert only.datasets_dir == "/one" and only.tool_root == "/benchmark"
    empty = repository_environment(entry, body, settings, [])
    assert {"datasets_dir_missing", "tool_root_missing"} <= set(
        compile_config(entry, empty)["blocking_reasons"]
    )


def test_selected_shared_image_prefers_server_tool_root_and_mount(tmp_path, monkeypatch):
    from autoeval.catalog.standard_environment import repository_environment

    entry = next(
        row
        for row in discover(
            Bundle.model_validate_json(
                (Path(__file__).parent / "fixtures/standard_inputs/upstream.json").read_bytes()
            )
        )
        if row["benchmark"] == "DeepSWE"
    )
    node = uuid.uuid4()
    image = {
        "version": "test",
        "image_id": "sha256:" + "9" * 64,
        "aisbench_revision": "1" * 40,
        "harbor_revision": "2" * 40,
        "tool_root": "/server-benchmark",
    }
    mount = {"source": "/host/tasks", "target": "/benchmark/ais_bench/datasets/deep-swe"}
    path = tmp_path / "inventory.json"
    path.write_text(
        json.dumps(
            {"aisbench_runtime": image, str(node): {"datasets": {"DeepSWE": [mount]}}}
        )
    )
    monkeypatch.setenv("AE_PLANNING_CONTAINER_CONFIG", str(path))
    body = CompileInput(input_policy="repository", resource_ids=[node])
    resolved = repository_environment(entry, body, SimpleNamespace(), [node])
    assert resolved.tool_root == "/server-benchmark"
    assert resolved.task_path == "/benchmark/ais_bench/datasets/deep-swe"


def test_supplied_startup_takes_precedence_over_platform_defaults():
    from autoeval.catalog.standard_inputs import read_repository_config

    path = Path(__file__).parent / "fixtures/standard_inputs/upstream.json"
    source = Bundle.model_validate_json(path.read_bytes())
    path = next(p for p in source.files if p.endswith("DeepSWE/standard_config.json"))
    source.files[path.replace("standard_config", "benchmark_config")] = json.dumps(
        {
            "tool": "ais_bench",
            "subcommand": "harbor_agent",
            "params": {"n_concurrent_trials": 7, "agent_name": "replaced-by-standard"},
        }
    )
    entry = next(e for e in discover(source) if not e["startup_missing"])
    result = compile_config(entry, CompileInput(input_policy="repository"))
    expected = read_repository_config(entry["files"]["standard_config.json"])["params"].get(
        "n_concurrent_trials", 7
    )
    assert result["config"]["params"]["n_concurrent_trials"] == expected
    assert result["field_sources"]["params.agent_name"] == "standard-lock"
