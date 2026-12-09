"""Input-only contracts: no model calls and no Docker creation."""

import asyncio
import copy
import io
import json
import os
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from autoeval.catalog.adaptor_versions import CURRENT_ADAPTOR, DEEPSWE_ADAPTOR
from autoeval.catalog.import_standard_inputs import read_directory
from autoeval.catalog.standard_inputs import (
    ADAPTOR_REVISION,
    Bundle,
    CompileInput,
    compile_config,
    digest,
    discover,
    merge,
    parse_archive,
    repository_body,
    repository_bundle,
)
from autoeval.entrypoints.api import create_app
from autoeval.infrastructure.config import Settings

FIXTURE = Path(__file__).parent / "fixtures/standard_inputs/upstream.json"


def bundle():
    return Bundle.model_validate_json(FIXTURE.read_bytes())


@pytest.mark.parametrize("limit_on_tree", [False, True])
async def test_rate_limited_preview_uses_official_archive(limit_on_tree):
    expected = bundle()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as source:
        source.comment = expected.revision.encode()
        for path, raw in expected.files.items():
            source.writestr("repo-main/" + path, raw)
        source.writestr("repo-main/README.md", "ignored")

    def respond(request):
        if request.url.host == "api.github.com":
            if limit_on_tree and "/commits/" in request.url.path:
                return httpx.Response(200, json={"sha": expected.revision})
            return httpx.Response(403, headers={"x-ratelimit-remaining": "0"})
        ref = expected.revision if limit_on_tree else "main"
        assert str(request.url) == f"https://codeload.github.com/SJTUyh/AutoEval-Standard/zip/{ref}"
        return httpx.Response(200, content=archive.getvalue())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await repository_bundle(client, "main") == expected


async def test_preview_preserves_access_denied():
    def respond(request):
        assert request.url.host == "api.github.com"
        return httpx.Response(403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await repository_bundle(client, "main")


def alpha5_bundle():
    raw = (FIXTURE.parent / "deepseek_flash_deepswe_alpha5.json").read_bytes().decode()
    return Bundle(revision="87ce00512fd838cc6e6cd279d6e3a8fe45401463",
                  files={"DeepSeek-V4.1-Flash-1017/DeepSWE/standard_config.json": raw})


def target():
    return SimpleNamespace(
        id=uuid.uuid4(), remote_model="fixture-model", base_url="https://example.com/v1"
    )


def test_six_pinned_standard_pairs_and_baselines_are_preserved():
    source = bundle()
    entries = discover(source)
    assert len(entries) == 6
    assert {row["mapping"]["dataset"] for row in entries} == {"GPQA", "MMMU-Pro", "DeepSWE"}
    for entry in entries:
        assert entry["startup_missing"]
        for item in entry["files"].values():
            assert source.files[item["path"]] == item["raw"]


@pytest.mark.parametrize("index", range(6))
def test_compile_full_inputs_without_activating_execution(index):
    entry = discover(bundle())[index]
    result = compile_config(
        entry,
        CompileInput(
            model_id=uuid.uuid4(),
            template={"params": {"max_num_workers": 1}},
            tool_root="/benchmark",
            datasets_dir="/data",
            task_path="/data/deep-swe/tasks" if entry["benchmark"] == "DeepSWE" else None,
        ),
        target(),
    )
    assert result["input_ready"]
    assert not result["execution_enabled"]
    assert result["approval_status"] == "not_required"
    assert result["cli_flags"] == []
    assert "api_key" not in result["config"]["params"]
    assert result["runtime_config"]["execution"] == "docker"
    if entry["benchmark"] == "DeepSWE":
        assert result["adaptor_revision"] == DEEPSWE_ADAPTOR
    else:
        assert result["adaptor_revision"] == CURRENT_ADAPTOR


def test_deepswe_preview_preserves_revision_when_submitted_as_json():
    entry = next(e for e in discover(bundle()) if e["benchmark"] == "DeepSWE")
    preview = repository_body(entry, CompileInput())
    saved = compile_config(entry, CompileInput.model_validate(preview.model_dump(mode="json")))
    assert saved["adaptor_revision"] == DEEPSWE_ADAPTOR
    pinned = compile_config(entry, CompileInput(adaptor_revision=CURRENT_ADAPTOR))
    assert pinned["adaptor_revision"] == CURRENT_ADAPTOR


def test_recompiling_after_key_rotation_freezes_new_version_with_same_service_id():
    from autoeval.resources.models import TargetBinding

    service, successor = uuid.uuid4(), uuid.uuid4()
    entry = discover(bundle())[0]
    body = CompileInput(target_id=service)
    endpoint = {"base_url": "https://fixture.invalid", "remote_model": "fixture"}
    old = compile_config(entry, body, TargetBinding(id=service, **endpoint))
    new = compile_config(entry, body, TargetBinding(id=successor, service_id=service, **endpoint))
    assert old["credential_binding"] == {"target_id": str(service), "injection": "runtime-only"}
    assert new["credential_binding"] == {**old["credential_binding"], "target_version_id": str(successor)}
    assert new["sha256"] != old["sha256"]


def test_compile_freezes_allowed_ssh_resources():
    entry = discover(bundle())[0]
    first, second = uuid.uuid4(), uuid.uuid4()
    body = CompileInput(resource_ids=[first, second])
    compiled = compile_config(entry, body)
    assert compiled["runtime_config"]["resource_ids"] == [str(first), str(second)]
    assert "resource_ids" not in compiled["config"]["params"]
    assert compiled["sha256"] != compile_config(entry, CompileInput())["sha256"]

    legacy_body = CompileInput(
        tool_root="/benchmark", adaptor_revision=CURRENT_ADAPTOR
    )
    legacy_hash = digest(
        {"entry": entry, "body": legacy_body.model_dump(mode="json", exclude={"resource_ids"})}
    )[:32]
    legacy = compile_config(entry, legacy_body)
    assert legacy["config"]["params"]["work_dir"] == f"/work/autoeval/inputs/{legacy_hash}"


@pytest.mark.parametrize(
    "hosts,expected",
    [([], ["model.internal"]), (["proxy"], ["proxy", "model.internal"]),
     (["MODEL.INTERNAL"], ["MODEL.INTERNAL"])],
)
def test_harbor_compilation_allows_model_hostname(hosts, expected):
    entry = next(row for row in discover(bundle()) if row["benchmark"] == "DeepSWE")
    endpoint = target()
    endpoint.base_url = "https://model.internal:8443/v1"
    body = CompileInput(adjustments={"params": {"extra_allowed_hosts": hosts}})
    result = compile_config(entry, body, endpoint)
    assert result["config"]["params"]["extra_allowed_hosts"] == expected


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("http://10.10.22.22:1234/v1", ["10.10.22.22"]),
        ("https://api.deepseek.com/v1", ["api.deepseek.com"]),
    ],
)
def test_execution_config_allowlist_follows_registered_target(base_url, expected):
    entry = next(row for row in discover(bundle()) if row["benchmark"] == "DeepSWE")
    endpoint = target()
    endpoint.base_url = base_url
    result = compile_config(entry, CompileInput(), endpoint)
    assert result["config"]["params"]["extra_allowed_hosts"] == expected


@pytest.mark.parametrize("index", range(6))
def test_missing_startup_requires_platform_template(index):
    entry = discover(bundle())[index]
    result = compile_config(
        entry,
        CompileInput(
            model_id=uuid.uuid4(),
            adjustments={"params": {"max_num_workers": 1}},
            tool_root="/benchmark",
            datasets_dir="/data",
            task_path="/data/deep-swe/tasks" if entry["benchmark"] == "DeepSWE" else None,
        ),
        target(),
    )
    assert not result["input_ready"]
    assert "startup_template_required" in result["blocking_reasons"]
    assert not result["execution_enabled"]


def test_nested_merge_arrays_and_locked_precedence():
    assert merge({"a": {"b": 1, "c": [1]}}, {"a": {"c": [2, 3]}}) == {"a": {"b": 1, "c": [2, 3]}}
    entry = next(row for row in discover(bundle()) if row["benchmark"] == "GPQA_Diamond")
    result = compile_config(
        entry,
        CompileInput(
            adjustments={
                "params": {"generation_kwargs": {"temperature": 0}, "datasets": ["changed"]}
            }
        ),
    )
    assert result["config"]["params"]["datasets"] == ["gpqa_gen_0_shot_cot_chat_prompt"]
    assert result["config"]["params"]["generation_kwargs"]["temperature"] == 1
    assert result["overrides"]
    assert "model_mapping_missing" in result["blocking_reasons"]
    assert "target_missing" in result["blocking_reasons"]


@pytest.mark.parametrize(
    "params",
    [
        {"unknown": 1},
        {"model_overrides": {"max_out_len": 1}},
        {"extra_cli_args": ["--reuse", "old"]},
        {"max_out_len": "wrong"},
        {"datasets": [1]},
        {"model_type": False},
        {"batch_size": 0},
        {"work_dir": "/foreign"},
        {"api_key": "do-not-store"},
    ],
)
def test_invalid_parameters_and_bypasses_are_rejected(params):
    entry = discover(bundle())[0]
    with pytest.raises(ValueError):
        compile_config(entry, CompileInput(adjustments={"params": params}))


def test_repository_agent_config_preserves_source_and_locks_compiled_values():
    source = bundle()
    path = next(path for path in source.files if path.endswith("/DeepSWE/standard_config.json"))
    value = json.loads(source.files[path])
    config = {"agent": {"step_limit": 500}, "model": {"model_kwargs": {"temperature": 1.0}}}
    args = ["--ak", "config=" + json.dumps(config)]
    value["params"]["extra_cli_args"] = args
    source.files[path] = raw = json.dumps(value)
    entry = next(
        row for row in discover(source) if path == row["files"]["standard_config.json"]["path"]
    )
    assert entry["files"]["standard_config.json"]["raw"] == raw
    assert entry["locked_fields"]["params.agent_kwargs.config.agent.step_limit"] == 500
    result = compile_config(
        entry,
        CompileInput(
            adjustments={"params": {"agent_kwargs": {"config": {"agent": {"step_limit": 1}}}}}
        ),
    )
    assert result["config"]["params"]["agent_kwargs"]["config"] == config
    assert "extra_cli_args" not in result["config"]["params"]
    with pytest.raises(ValueError, match="can bypass"):
        compile_config(entry, CompileInput(adjustments={"params": {"extra_cli_args": args}}))


@pytest.mark.parametrize(
    "args, kwargs",
    [
        (["--ak", "config={}", "--reuse"], {}),
        (["--ak", "config=[]"], {}),
        (["--ak", "config={"], {}),
        (["--ak", 'config={"api_key":"secret"}'], {}),
        (["--ak", "config={}"], {"config": {"agent": {}}}),
    ],
)
def test_repository_agent_config_rejects_invalid_input_with_path(args, kwargs):
    source = bundle()
    path = next(path for path in source.files if path.endswith("/DeepSWE/standard_config.json"))
    value = json.loads(source.files[path])
    value["params"].update(extra_cli_args=args, agent_kwargs=kwargs)
    source.files[path] = json.dumps(value)
    with pytest.raises(ValueError) as error:
        discover(source)
    assert path in str(error.value)


def test_environment_cannot_override_locked_task_path():
    entry = next(row for row in discover(bundle()) if row["benchmark"] == "DeepSWE")
    result = compile_config(entry, CompileInput(task_path="/different"))
    assert not result["input_ready"]
    assert "environment_conflicts_with_standard:path" in result["blocking_reasons"]
    assert result["config"]["params"]["path"] == "/data/deep-swe/tasks"


def test_selected_server_overrides_locked_task_path_and_records_override():
    entry = next(row for row in discover(bundle()) if row["benchmark"] == "DeepSWE")
    result = compile_config(
        entry,
        CompileInput(
            task_path="/different",
            tool_root="/benchmark",
            resource_ids=[uuid.uuid4()],
        ),
    )
    assert "environment_conflicts_with_standard:path" not in result["blocking_reasons"]
    assert "standard_lock_conflict:params.path" not in result["blocking_reasons"]
    assert result["config"]["params"]["path"] == "/different"
    assert "params.path" not in result["locked_fields"]
    assert result["field_sources"]["params.path"] == "platform-environment"
    override = next(item for item in result["overrides"] if item["field"] == "params.path")
    assert override["before"] == "/data/deep-swe/tasks"
    assert override["after"] == "/different"


@pytest.mark.parametrize("raw", ['{"x":1,"x":2}', '{"x":NaN}', '{"api_key":"secret"}'])
def test_source_invalid_json_and_credentials_rejected(raw):
    with pytest.raises(ValidationError):
        Bundle(revision="a" * 40, files={"M/DeepSWE/standard_config.json": raw})


def test_offline_bundle_rejects_symlink_and_preserves_bytes(tmp_path):
    source = bundle()
    for path, raw in source.files.items():
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(raw.encode())
    assert read_directory(tmp_path, source.revision).files == source.files


@pytest.mark.skipif(
    not os.getenv("AE_ADAPTOR_SOURCE"), reason="Requires pinned upstream adaptor checkout"
)
def test_pinned_adaptor_prepare_all_six_without_execution(tmp_path, monkeypatch):
    root = Path(os.environ["AE_ADAPTOR_SOURCE"])
    pinned = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    assert pinned in {ADAPTOR_REVISION, CURRENT_ADAPTOR, DEEPSWE_ADAPTOR}
    sys.path.insert(0, str(root / "src"))
    try:
        from autoeval_adaptor.registry import get_adapter

        benchmark = tmp_path / "benchmark"
        marker = benchmark / "ais_bench/benchmark/cli/main.py"
        marker.parent.mkdir(parents=True)
        marker.write_text("# fixture only", encoding="utf-8")
        for path, content in {
            "configs/models/vllm_api/vllm_api_general_chat.py": "models = []",
            "configs/datasets/gpqa_gen_0_shot_cot_chat_prompt.py": "gpqa_datasets = []",
            "configs/datasets/mmmu_pro_options10_gen.py": "mmmu_datasets = []",
        }.items():
            file = benchmark / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content, encoding="utf-8")
        monkeypatch.setattr(
            subprocess, "Popen", lambda *a, **k: pytest.fail("Must not launch a process")
        )
        entries = discover(bundle())
        if pinned in {CURRENT_ADAPTOR, DEEPSWE_ADAPTOR}:
            entries += discover(alpha5_bundle())
        for entry in entries:
            params = compile_config(
                entry,
                CompileInput(
                    model_id=uuid.uuid4(),
                    input_policy="repository", adaptor_revision=pinned,
                    tool_root=str(benchmark).replace("\\", "/")
                    if os.name != "nt"
                    else "/benchmark",
                    datasets_dir="/data",
                ),
                target(),
            )["config"]["params"]
            params["ais_bench_root"] = str(benchmark)
            prepared = get_adapter("ais_bench", entry["mapping"]["subcommand"]).prepare(params)
            assert prepared.config_content
            assert prepared.command
            assert not prepared.config_path.exists()
    finally:
        sys.path.remove(str(root / "src"))


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("AE_INFRA_TEST") != "1", reason="Requires real PostgreSQL")
async def test_postgres_concurrent_import_conflict_and_immutable_history():
    app = create_app(Settings(environment="test"))
    source = bundle().model_dump()
    source["revision"] = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    source["files"] = {"TEST-" + path: value for path, value in source["files"].items()}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = "/api/autoeval/v1/standard-inputs"
            preview = await client.post(base + "/preview", json=source)
            assert preview.status_code == 200, preview.text
            body = {"bundle": source, "expected_sha256": digest(source)}
            a, b = await asyncio.gather(
                client.post(base + "/import", json=body), client.post(base + "/import", json=body)
            )
            assert a.status_code == b.status_code == 201, (a.text, b.text)
            assert [r["id"] for r in a.json()["data"]] == [r["id"] for r in b.json()["data"]]
            params = {"include_test": "true", "revision": source["revision"]}
            for benchmarks in (["DeepSWE"], ["DeepSWE", "GPQA_Diamond"]):
                result = await client.get(base, params={**params, "dataset": benchmarks})
                assert result.status_code == 200, result.text
                assert {row["benchmark"] for row in result.json()["data"]} == set(benchmarks)
            identifier = a.json()["data"][0]["id"]
            changed = copy.deepcopy(source)
            first = next(iter(changed["files"]))
            changed["files"][first] += "\n"
            conflict = await client.post(
                base + "/import", json={"bundle": changed, "expected_sha256": digest(changed)}
            )
            assert conflict.status_code == 409
            suggestion = await client.post(base + f"/{identifier}/autocomplete", json={})
            assert suggestion.status_code == 200, suggestion.text
            assert suggestion.json()["data"]["requires_confirmation"]
            before = (await client.get(base + f"/{identifier}")).json()["data"]
            assert before["compilations"] == []
            from autoeval.catalog.registry import Asset

            source_name = before["source_model"]
            async with app.state.sessions() as session, session.begin():
                matched_model = Asset(
                    asset_key=source_name.swapcase(), kind="model", name="Case fixture"
                )
                session.add(matched_model)
                await session.flush()
                matched_id = matched_model.id
            try:
                matched = await client.post(base + f"/{identifier}/autocomplete", json={})
                assert matched.status_code == 200, matched.text
                assert matched.json()["data"]["candidate"]["model_id"] == str(matched_id)
                async with app.state.sessions() as session, session.begin():
                    ambiguous_model = Asset(
                        asset_key=source_name, kind="model", name="Ambiguous fixture"
                    )
                    session.add(ambiguous_model)
                    await session.flush()
                    ambiguous_id = ambiguous_model.id
                try:
                    ambiguous = await client.post(base + f"/{identifier}/autocomplete", json={})
                    assert ambiguous.json()["data"]["candidate"]["model_id"] is None
                finally:
                    async with app.state.sessions() as session, session.begin():
                        await session.delete(await session.get(Asset, ambiguous_id))
            finally:
                async with app.state.sessions() as session, session.begin():
                    await session.delete(await session.get(Asset, matched_id))

            assert not suggestion.json()["data"]["preview"]["execution_enabled"]
            compiled = await client.post(base + f"/{identifier}/compile", json={})
            assert compiled.status_code == 200, compiled.text
            assert not compiled.json()["data"]["execution_enabled"]
            assert (await client.post(base + f"/{identifier}/compile", json={})).json()["data"][
                "sha256"
            ] == compiled.json()["data"]["sha256"]
            altered = await client.post(
                base + f"/{identifier}/compile", json={"template": {"params": {"debug": True}}}
            )
            assert altered.status_code == 409
            detail = (await client.get(base + f"/{identifier}")).json()["data"]
            assert len(detail["compilations"]) == 1
        async with app.state.sessions() as session:
            with pytest.raises(DBAPIError):
                await session.execute(
                    text("UPDATE standard_input_version SET source_model = 'changed' WHERE id=:id"),
                    {"id": uuid.UUID(identifier)},
                )
            await session.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize(("revision", "tool_root"), [
    (None, "/benchmark"),
    (CURRENT_ADAPTOR, "/opt/autoeval-cache/pier"),
    (DEEPSWE_ADAPTOR, "/benchmark"),
])
async def test_batch_configures_alpha5_and_reuses_named_snapshot(
    isolated_database_url, tmp_path, monkeypatch, revision, tool_root
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from autoeval.catalog.registry import Asset, AssetVersion
    from autoeval.catalog.standard_inputs import CompilationDisplayName, StandardInputCompilation
    from autoeval.resources.models import ResourceProvider, SSHResourceBinding, TargetBinding

    source = alpha5_bundle()
    node_id = uuid.uuid4()
    shared = {
        "version": "fixture",
        "image_id": "sha256:" + "9" * 64,
        "aisbench_revision": "a" * 40,
        "harbor_revision": "b" * 40,
        "tool_root": tool_root,
    }
    if revision:
        shared["adaptor_revision"] = revision
    inventory = tmp_path / "nodes.json"
    inventory.write_text(
        json.dumps(
            {
                "aisbench_runtime": shared,
                str(node_id): {"datasets": {"DeepSWE": ["/data/deep-swe/tasks"]}},
            }
        )
    )
    monkeypatch.setenv("AE_PLANNING_CONTAINER_CONFIG", str(inventory))

    async def tags():
        return {
            "tags": [{"name": "2026-RP0-alpha5", "revision": source.revision}],
            "status": "available",
        }

    monkeypatch.setattr("autoeval.catalog.standard_inputs.fetch_repository_tags", tags)
    app = create_app(
        Settings(environment="test", auth_mode="local", database_url=isolated_database_url)
    )
    async with app.router.lifespan_context(app), app.state.engine.connect() as connection:
        transaction = await connection.begin()
        app.state.sessions = async_sessionmaker(
            connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        async with app.state.sessions() as session, session.begin():
            model = Asset(kind="model", asset_key=uuid.uuid4().hex, name="deepseek-flash")
            session.add(model)
            await session.flush()
            ver = AssetVersion(asset_id=model.id, version="fixture", metadata_json={})
            provider = ResourceProvider(name=uuid.uuid4().hex, kind="customer_ssh")
            session.add_all([ver, provider])
            await session.flush()
            endpoint = TargetBinding(
                model_version_id=ver.id,
                remote_model="deepseek-flash",
                base_url="https://fixture.invalid/v1",
                credential_ref="fixture",
            )
            session.add_all(
                [
                    endpoint,
                    SSHResourceBinding(
                        id=node_id,
                        binding_key=uuid.uuid4().hex,
                        version=1,
                        provider_id=provider.id,
                        host="node.invalid",
                        port=22,
                        username="fixture",
                        fingerprint="fixture",
                        workdir="/tmp/fixture",
                        auth_kind="key",
                        credential_ref="fixture",
                    ),
                ]
            )
            await session.flush()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = "/api/autoeval/v1/standard-inputs"
            raw = source.model_dump()
            imported = await client.post(
                base + "/import", json={"bundle": raw, "expected_sha256": digest(raw)}
            )
            assert imported.status_code == 201, imported.text
            entry_id = imported.json()["data"][0]["id"]
            body = {
                "datasets": ["GPQA", "DeepSWE"],
                "target_id": str(endpoint.id),
                "resource_ids": [str(node_id)],
            }
            response = await client.post("/api/autoeval/v1/planning/batch-configure", json=body)
            assert response.status_code == 200, response.text
            failed, ready = response.json()["data"]
            assert failed["blocking_reasons"] and not failed["compilation_id"]
            assert ready["display_name"] == "2026-RP0-alpha5" and not ready["blocking_reasons"]
            identifier = uuid.UUID(ready["compilation_id"])
            async with app.state.sessions() as session, session.begin():
                saved = await session.get(StandardInputCompilation, identifier)
                assert saved.payload["source_revision"] == source.revision
                assert saved.payload["adaptor_revision"] == (revision or DEEPSWE_ADAPTOR)
                assert saved.payload["config"]["params"]["ais_bench_root"] == tool_root
                assert saved.payload["config"]["params"]["agent_name"] == "mini-swe-agent"
                config = saved.payload["config"]["params"]["agent_kwargs"]["config"]
                assert config["agent"]["step_limit"] == 500
                assert config["model"]["model_kwargs"]["temperature"] == 1
                session.add(CompilationDisplayName(compilation_id=identifier, name="我的配置"))
            app.state.standard_tags_cache = (float("inf"), {"tags": [], "status": "unavailable"})
            repeated = (
                await client.post("/api/autoeval/v1/planning/batch-configure", json=body)
            ).json()["data"][1]
            assert (
                repeated["compilation_id"] == str(identifier)
                and repeated["display_name"] == "我的配置"
            )
            draft = {
                "model_id": str(model.id),
                "target_id": str(endpoint.id),
                "resource_ids": [str(node_id)],
                "input_policy": "repository",
            }
            preview = (await client.post(base + f"/{entry_id}/autocomplete", json=draft)).json()[
                "data"
            ]
            assert preview["preview"]["input_ready"]
            assert preview["candidate"]["adaptor_revision"] == (revision or DEEPSWE_ADAPTOR)
            assert preview["candidate"]["tool_root"] == tool_root
            if revision:
                for override in [
                    {"adaptor_revision": DEEPSWE_ADAPTOR if revision == CURRENT_ADAPTOR else CURRENT_ADAPTOR},
                    {"tool_root": "/wrong-root"},
                ]:
                    rejected = await client.post(base + f"/{entry_id}/compile", json={**draft, **override})
                    assert rejected.status_code == 422
            else:
                override = await client.post(base + f"/{entry_id}/autocomplete", json={
                    **draft, "adaptor_revision": CURRENT_ADAPTOR,
                })
                assert override.json()["data"]["candidate"]["adaptor_revision"] == CURRENT_ADAPTOR
            manual = (await client.post(base + f"/{entry_id}/compile", json=draft)).json()["data"]
            assert manual["id"] == str(identifier)
            assert (
                len((await client.get(base + f"/{entry_id}")).json()["data"]["compilations"]) == 1
            )
            legacy = await client.post(base + f"/{entry_id}/compile", json={
                **draft, "input_policy": "legacy", "tool_root": tool_root,
            })
            assert legacy.status_code == 200, legacy.text
            assert legacy.json()["data"]["adaptor_revision"] == (revision or DEEPSWE_ADAPTOR)
            adjusted = await client.post(
                base + f"/{entry_id}/compile",
                json={
                    **draft,
                    "adjustments": {"params": {"max_num_workers": 2}},
                },
            )
            assert adjusted.json()["data"]["standard_version_name"] == source.revision[:12]
        await transaction.rollback()

@pytest.mark.parametrize("case", ["revision", "duplicate", "utf8", "empty", "corrupt"])
def test_offline_archive_rejects_invalid_sources(case):
    archive = io.BytesIO()
    path = "model/GPQA_Diamond/standard_config.json"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.comment = b"a" * 40
        if case != "empty":
            zipped.writestr(path, b"\xff" if case == "utf8" else b"{}")
        if case == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate"):
                zipped.writestr(path, b"{}")
    if case == "corrupt":
        archive = io.BytesIO(b"invalid")
    with pytest.raises(ValueError) as error:
        parse_archive(archive, "b" * 40 if case == "revision" else None)
    if case in {"duplicate", "utf8"}:
        assert path in str(error.value)

@pytest.mark.asyncio
async def test_standard_configs_lists_revisions_and_input_ids_selects_exact_input(
    isolated_database_url, tmp_path, monkeypatch
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from autoeval.catalog.registry import Asset, AssetVersion
    from autoeval.catalog.standard_inputs import StandardInputCompilation
    from autoeval.resources.models import ResourceProvider, SSHResourceBinding, TargetBinding

    source = bundle()
    revisions = ["a" * 40, "b" * 40]
    node_id = uuid.uuid4()
    shared = {
        "version": "fixture",
        "image_id": "sha256:" + "9" * 64,
        "aisbench_revision": "a" * 40,
        "harbor_revision": "b" * 40,
        "tool_root": "/benchmark",
    }
    inventory = tmp_path / "nodes.json"
    inventory.write_text(
        json.dumps(
            {
                "aisbench_runtime": shared,
                str(node_id): {"datasets": {"DeepSWE": ["/data/deep-swe/tasks"]}},
            }
        )
    )
    monkeypatch.setenv("AE_PLANNING_CONTAINER_CONFIG", str(inventory))

    async def tags():
        return {
            "tags": [
                {"name": "r1-tag", "revision": revisions[0]},
                {"name": "r2-tag", "revision": revisions[1]},
            ],
            "status": "available",
        }

    monkeypatch.setattr("autoeval.catalog.standard_inputs.fetch_repository_tags", tags)
    app = create_app(
        Settings(environment="test", auth_mode="local", database_url=isolated_database_url)
    )
    async with app.router.lifespan_context(app), app.state.engine.connect() as connection:
        transaction = await connection.begin()
        app.state.sessions = async_sessionmaker(
            connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        async with app.state.sessions() as session, session.begin():
            model = Asset(kind="model", asset_key=uuid.uuid4().hex, name="deepseek-flash")
            session.add(model)
            await session.flush()
            ver = AssetVersion(asset_id=model.id, version="fixture", metadata_json={})
            provider = ResourceProvider(name=uuid.uuid4().hex, kind="customer_ssh")
            session.add_all([ver, provider])
            await session.flush()
            endpoint = TargetBinding(
                model_version_id=ver.id,
                remote_model="deepseek-flash",
                base_url="https://fixture.invalid/v1",
                credential_ref="fixture",
            )
            session.add_all(
                [
                    endpoint,
                    SSHResourceBinding(
                        id=node_id,
                        binding_key=uuid.uuid4().hex,
                        version=1,
                        provider_id=provider.id,
                        host="node.invalid",
                        port=22,
                        username="fixture",
                        fingerprint="fixture",
                        workdir="/tmp/fixture",
                        auth_kind="key",
                        credential_ref="fixture",
                    ),
                ]
            )
            await session.flush()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = "/api/autoeval/v1/standard-inputs"
            for revision in revisions:
                raw = source.model_dump()
                raw["revision"] = revision
                imported = await client.post(
                    base + "/import", json={"bundle": raw, "expected_sha256": digest(raw)}
                )
                assert imported.status_code == 201, imported.text
            options = (
                await client.get(
                    "/api/autoeval/v1/planning/standard-configs",
                    params={"target_id": str(endpoint.id), "dataset": "DeepSWE"},
                )
            )
            assert options.status_code == 200, options.text
            listed = options.json()["data"]
            assert {row["revision"] for row in listed} == set(revisions)
            for row in listed:
                assert row["benchmark"] == "DeepSWE" and row["dataset"] == "DeepSWE"
                assert row["has_standard_config"] is True
                assert row["version_name"] in {"r1-tag", "r2-tag"}
            selected = next(row for row in listed if row["revision"] == revisions[0])
            body = {
                "target_id": str(endpoint.id),
                "datasets": ["DeepSWE"],
                "resource_ids": [str(node_id)],
                "input_ids": {"DeepSWE": selected["input_id"]},
            }
            configured = await client.post(
                "/api/autoeval/v1/planning/batch-configure", json=body
            )
            assert configured.status_code == 200, configured.text
            item = configured.json()["data"][0]
            assert not item["blocking_reasons"], item
            identifier = uuid.UUID(item["compilation_id"])
            async with app.state.sessions() as session:
                saved = await session.get(StandardInputCompilation, identifier)
                assert saved.payload["source_revision"] == revisions[0]
            missing = await client.post(
                "/api/autoeval/v1/planning/batch-configure",
                json={**body, "input_ids": {"DeepSWE": str(uuid.uuid4())}},
            )
            assert missing.json()["data"][0]["blocking_reasons"]
        await transaction.rollback()
