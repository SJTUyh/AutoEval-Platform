import copy
import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from autoeval_runtime import native_predictions, planning_runtime


@pytest.mark.parametrize(
    ("dataset", "agent", "import_path", "endpoint", "offline"),
    [
        ("harbor_deepswe-v1.1", "mini-swe-agent", None, "http://10.0.0.1:8000/v1", True),
        ("harbor_deepswe-v1.1", "mini-swe-agent", None, "http://model.internal:8000/v1", True),
        ("harbor_deepswe-v1.1", "mini-swe-agent", None, "https://model.example/v1", True),
        ("harbor_deepswe-v1.1", "mini-swe-agent", None, None, False),
        (
            "harbor_deepswe-v1.1",
            "mini-swe-agent",
            "custom:Agent",
            "https://model.example/v1",
            False,
        ),
        ("harbor_deepswe-v1.1", "other", None, "https://model.example/v1", False),
        ("automationbench", "mini-swe-agent", None, "https://model.example/v1", False),
    ],
)
@pytest.mark.parametrize("revision", planning_runtime.EXECUTION_ADAPTORS)
@pytest.mark.skipif(
    not hasattr(os, "fwalk"),
    reason="harbor_details indexes the output tree with POSIX fwalk/dir_fd",
)
def test_harbor_adaptor_receives_model_and_offline_env(
    tmp_path, monkeypatch, dataset, agent, import_path, endpoint, offline, revision
):
    names = ["deepseek-flash", "/mnt/weights/served", "openai/custom", "anthropic/claude"]
    inline = {"agent": {"step_limit": 500}, "model": {"model_kwargs": {"top_p": 1.0}}}
    config_files = []
    params = {
        "dataset_abbr": dataset,
        "agent_name": agent,
        "ais_bench_root": str(tmp_path),
        "model_names": names,
        "agent_kwargs": {"config": inline, "runtime_constraints": "deepseek-v4.1-flash+deepswe"},
        "agent_env": {"EXISTING": "value"},
        "n_concurrent_trials": 24,
        "llm_kwargs": {"max_tokens": 384000},
    }
    if endpoint:
        params["api_base"] = endpoint
    if import_path:
        params["agent_import_path"] = import_path
    config = {"subcommand": "harbor_agent", "params": params}
    frozen = copy.deepcopy(config)
    (tmp_path / "credential.json").write_text('{"value":"fixture-only"}')
    monkeypatch.setitem(sys.modules, "native_predictions", native_predictions)
    monkeypatch.delenv("LITELLM_LOCAL_MODEL_COST_MAP", raising=False)
    monkeypatch.setattr(planning_runtime, "verify_tool", lambda _: None)
    monkeypatch.setattr(planning_runtime, "package_available", lambda _: True)
    monkeypatch.setattr(planning_runtime, "tool_available", lambda _: (None, [], []))
    monkeypatch.setattr(
        planning_runtime, "installed_revision", lambda _: revision
    )
    monkeypatch.setattr(planning_runtime, "scope_harbor_compose", lambda *_: None)

    def launch(command, *, env, **kwargs):
        assert command[:2] == ["autoeval-adaptor", "--config"]
        actual = json.loads(Path(command[2]).read_text())["params"]
        kwargs = actual["agent_kwargs"]
        if (
            revision == planning_runtime.DEEPSWE_ADAPTOR
            and dataset == "harbor_deepswe-v1.1"
            and agent == "mini-swe-agent"
            and not import_path
        ):
            path = Path(kwargs["config_file"])
            assert path.parent == tmp_path and path.stat().st_mode & 0o077 == 0
            assert json.loads(path.read_text()) == inline and kwargs["config"] is None
            assert kwargs["runtime_constraints"] == params["agent_kwargs"]["runtime_constraints"]
            config_files.append(path)
        else:
            assert kwargs == params["agent_kwargs"]
        expected_names = ["openai/deepseek-flash", "openai//mnt/weights/served", *names[2:]] if offline else names
        assert actual["model_names"] == expected_names
        assert actual.get("api_base") == endpoint
        assert actual["api_key"] == "fixture-only"
        assert actual["agent_env"]["EXISTING"] == "value"
        assert actual["llm_kwargs"] == params["llm_kwargs"]
        assert actual["n_concurrent_trials"] == 24
        for environment in [env, actual["agent_env"]]:
            assert environment.get("LITELLM_LOCAL_MODEL_COST_MAP") == ("True" if offline else None)
        if endpoint and endpoint.startswith("http:"):
            from urllib.parse import urlsplit
            assert urlsplit(endpoint).hostname in actual["agent_env"]["NO_PROXY"].split(",")
        (tmp_path / "output" / "unified_result.json").write_text('{"cases":[]}')
        return Mock(returncode=0, poll=lambda: 0)

    monkeypatch.setattr(planning_runtime.subprocess, "Popen", launch)
    result = planning_runtime.execute(
        tmp_path,
        {
            "kind": "adaptor",
            "credential": "runtime-only",
            **({"http_endpoint": endpoint} if endpoint and "model.internal" in endpoint else {}),
            "tool": {},
            "compilation": {
                "adaptor_revision": revision,
                "config": config,
            },
        },
    )
    assert result["tool_exit_code"] == 0
    assert config == frozen
    assert not any(path.exists() for path in config_files)
    assert not (tmp_path / "private-config.json").exists()


@pytest.mark.parametrize("fault", ["harbor_evidence", "output_previews", "missing_result", "unapproved_http"])
def test_terminal_collection_preserves_valid_scores_only(tmp_path, monkeypatch, fault):
    rt = planning_runtime
    (tmp_path / "credential.json").write_text('{"value":"fixture-only"}')
    monkeypatch.setitem(sys.modules, "native_predictions", native_predictions)
    monkeypatch.setattr(rt, "verify_tool", lambda _: None)
    monkeypatch.setattr(rt, "package_available", lambda _: True)
    monkeypatch.setattr(rt, "tool_available", lambda _: (None, [], []))
    monkeypatch.setattr(rt, "installed_revision", lambda _: rt.ADAPTOR_REVISION)
    monkeypatch.setattr(rt, "scope_harbor_compose", lambda *_: None)
    params = {"ais_bench_root": str(tmp_path), "api_base": "http://model.invalid:8000/v1",
              "extra_allowed_hosts": ["model.invalid"]}
    spec = {"kind": "adaptor", "credential": "runtime-only", "tool": {},
            "compilation": {"adaptor_revision": rt.ADAPTOR_REVISION,
                            "config": {"subcommand": "harbor_agent", "params": params}}}
    if fault != "unapproved_http":
        spec["http_endpoint"] = params["api_base"]

    def launch(*args, **kwargs):
        assert fault != "unapproved_http"
        if fault != "missing_result":
            (tmp_path / "output/unified_result.json").write_text('{"cases":[],"total_score":0}')
        return Mock(returncode=0, poll=lambda: 0)

    monkeypatch.setattr(rt.subprocess, "Popen", launch)
    if fault in {"missing_result", "unapproved_http"}:
        with pytest.raises(ValueError) as exc:
            rt.execute(tmp_path, spec)
        if fault == "missing_result":
            assert rt.controlled_failure_reason(spec, exc.value) == "native_unified_result_missing_or_ambiguous"
        else:
            assert "approved local model endpoint" in str(exc.value)
    else:
        step, warning = {
            "harbor_evidence": ("attach_harbor_evidence", "harbor_evidence_unavailable"),
            "output_previews": ("job_outputs", "job_output_previews_unavailable"),
        }[fault]
        monkeypatch.setattr(rt, step, Mock(side_effect=OSError("fixture read error")))
        result = rt.execute(tmp_path, spec)
        assert result["tool_exit_code"] == 0
        assert result["unified_result"]["total_score"] == 0
        assert result["collection_errors"] == [warning]
    assert not (tmp_path / "private-config.json").exists()
