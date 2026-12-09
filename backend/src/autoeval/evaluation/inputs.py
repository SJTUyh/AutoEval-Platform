import asyncio
import copy

from fastapi import HTTPException

from autoeval.catalog.datasets import DatasetManifest, read_manifest
from autoeval.catalog.standard_inputs import StandardInputCompilation, StandardInputVersion
from autoeval.planning.planning_engine import PLANNER_REVISION, apply_concurrency, selected_samples
from autoeval.resources.node_inventory import checked_aliases, planning_config
from autoeval.resources.target_versions import (
    current_target,
    frozen_version_id,
    snapshot_pin,
    version_pin,
)
from autoeval_runtime.native_predictions import supports_online_badcase


async def target_data(session, target_id):
    target = await current_target(session, target_id)
    if target is None:
        raise HTTPException(404, "Target not found")
    return {"base_url": target.base_url, "model": target.remote_model, **version_pin(target)}


def manifest_dataset_matches(dataset, asset_key):
    aliases = {"GPQA": {"GPQA", "GPQA_Diamond", "gpqa-diamond"}}
    return asset_key in aliases.get(dataset, {dataset})


def configure_online_badcase(params, locks, parent, enabled):
    kwargs = params.get("generation_kwargs")
    path = parent + ".online_badcase"
    if enabled:
        if kwargs is None:
            kwargs = params["generation_kwargs"] = {}
        if not isinstance(kwargs, dict):
            raise HTTPException(422, "generation_kwargs 必须是对象才能启用在线 badcase 检测")
        preset = kwargs.get("online_badcase")
        kwargs["online_badcase"] = {**(preset if isinstance(preset, dict) else {}), "abort": False}
        # Empty objects are represented as single leaves in a compiled template.
        abort_path = path + ".abort"
        if any(key in locks for key in (parent, path, abort_path)):
            locks.pop(parent, None)
            locks.pop(path, None)
            locks[abort_path] = False
    elif isinstance(kwargs, dict) and "online_badcase" in kwargs:
        del kwargs["online_badcase"]
        for key in list(locks):
            if key == path or key.startswith(path + "."):
                del locks[key]


async def resolve_inputs(session, settings, body, *, preflight=False, preview=False):
    from autoeval.catalog.profiles import resolve_profile
    from autoeval.catalog.registry import Asset, AssetVersion

    target = await target_data(session, body.target_id)
    pin = snapshot_pin(target)
    target.pop("target_version_id", None)
    from autoeval.planning.schemas import PerformanceTask

    if isinstance(body, PerformanceTask):
        from autoeval.evaluation.performance import performance_inputs

        return {**performance_inputs(settings, body, target), **pin}
    try:
        inventory = planning_config(settings)
        aliases = await checked_aliases(session, inventory)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise HTTPException(503, "SSH 节点登记配置无效，请检查旧节点映射") from exc
    tasks = []
    for spec in body.tasks:
        if spec.compilation_id in getattr(settings, "archived_compilation_ids", []):
            raise HTTPException(409, "该执行配置已归档，请选择新版配置")
        if spec.manifest_id in settings.archived_manifest_ids:
            raise HTTPException(409, "该样本清单已归档，请重新选择可用清单")
        compilation = await session.get(StandardInputCompilation, spec.compilation_id)
        manifest = await session.get(DatasetManifest, spec.manifest_id)
        if not compilation or not manifest:
            raise HTTPException(
                404,
                "Compilation or manifest not found. "
                "请先为该数据集登记样本清单与评分规则后再提交。",
            )
        version = await session.get(AssetVersion, manifest.dataset_version_id)
        asset_row = await session.get(Asset, version.asset_id)
        if not manifest_dataset_matches(spec.dataset, asset_row.asset_key):
            raise HTTPException(422, "Manifest dataset identity mismatch")
        profile = await resolve_profile(session, spec.dataset, manifest.id, spec.compilation_id)
        if not profile:
            raise HTTPException(
                422,
                "Versioned tool/scorer profile required for selected manifest. "
                "请先为该数据集登记评分规则（Profile）后再提交。",
            )
        compiled = copy.deepcopy(compilation.payload)
        resource_ids = compiled.get("runtime_config", {}).get("resource_ids")
        from autoeval.evaluation.resource_allocation import allocate_resource

        candidates = body.resource_ids or [body.resource_id]
        if resource_ids is not None:
            resource_ids = list(
                dict.fromkeys([*resource_ids, *(aliases[i] for i in resource_ids if i in aliases)])
            )
            if not (preflight or preview):
                allocate_resource(candidates, resource_ids)
        if not compiled.get("input_ready"):
            raise HTTPException(422, "Compilation is blocked or incomplete")
        if not compiled.get("adaptor_revision"):
            raise HTTPException(
                422,
                "Compilation is missing its adaptor revision. 请重新生成该数据集的执行配置。",
            )
        binding = compiled.get("credential_binding") or {}
        if binding.get("target_id") != str(body.target_id):
            raise HTTPException(422, "Compilation belongs to another target")
        if frozen_version_id(binding) != pin.get("target_version_id", str(body.target_id)):
            raise HTTPException(409, "模型服务配置已更新，请重新编译执行配置")
        source_input = await session.get(StandardInputVersion, compilation.input_id)
        if source_input.benchmark != ("GPQA_Diamond" if spec.dataset == "GPQA" else spec.dataset):
            raise HTTPException(422, "Compilation dataset identity mismatch")
        if spec.concurrency is not None:
            try:
                compiled = apply_concurrency(compiled, spec.concurrency)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        config = compiled["config"]
        params = config["params"]
        if spec.online_badcase and config["subcommand"] != "llm_accuracy":
            raise HTTPException(422, "在线 badcase 检测仅支持精度测评数据集")
        if config["subcommand"] == "llm_accuracy":
            if params.get("dump_eval_details") is False:
                raise HTTPException(
                    422, "Per-case scoring details are required for report evidence"
                )
            params["dump_eval_details"] = True
            if spec.online_badcase and not supports_online_badcase(profile.contract, config):
                raise HTTPException(
                    422, "当前 AISBench 版本或模型配置尚未验证支持在线 badcase 检测"
                )
            locks = compiled.setdefault("locked_fields", {})
            overrides = params.get("model_overrides") or {}
            overridden = "generation_kwargs" in overrides
            configure_online_badcase(
                params, locks, "params.generation_kwargs", spec.online_badcase and not overridden
            )
            if overridden:
                configure_online_badcase(
                    overrides,
                    locks,
                    "params.model_overrides.generation_kwargs",
                    spec.online_badcase,
                )
        if config["subcommand"] == "llm_accuracy" and len(params.get("datasets", [])) != 1:
            raise HTTPException(422, "Each compilation must select exactly one dataset")
        if (spec.dataset in {"DeepSWE", "AutomationBench"}) != (
            config["subcommand"] == "harbor_agent"
        ):
            raise HTTPException(422, "Dataset tool family mismatch")
        from autoeval.planning.planning_transport import select_execution_template

        assignment = select_execution_template(
            settings,
            candidates,
            resource_ids,
            {"dataset": spec.dataset, "compilation": compiled, "tool": profile.contract},
        )
        resolution_error = None
        if assignment is None and (preflight or preview):
            eligible = [
                str(i) for i in candidates if resource_ids is None or str(i) in resource_ids
            ]
            unified = [i for i in eligible if "datasets" in inventory.get(i, {})]
            if not eligible:
                resolution_error = "dataset_resource_mismatch"
                assignment = str(candidates[0]), None
            elif unified:
                assigned = next(
                    (i for i in unified if spec.dataset in inventory[i]["datasets"]), unified[0]
                )
                resolution_error = (
                    "dataset_mount_missing"
                    if spec.dataset not in inventory[assigned]["datasets"]
                    else "dataset_execution_config_mismatch"
                )
                assignment = assigned, None
        if assignment is None:
            raise HTTPException(
                422,
                f"所选 SSH 节点缺少 {spec.dataset} 的执行模板"
                f"（{profile.contract['family']} / {profile.contract['revision'][:12]}）。"
                "请配置节点的工具版本、镜像和数据挂载。模板匹配后，平台会自动创建独立容器。",
            )
        assigned_resource, template = assignment
        if preview:
            tasks.append(
                {
                    "dataset": spec.dataset,
                    "assigned_resource_id": assigned_resource,
                    "execution_mode": config["subcommand"],
                    "image_id": template["image_id"] if template else None,
                    "readonly_mounts": template["readonly_mounts"] if template else [],
                    "blocking_reasons": [resolution_error] if resolution_error else [],
                }
            )
            continue
        full = await session.get(DatasetManifest, profile.full_manifest_id)
        source = await asyncio.to_thread(read_manifest, settings, full)
        samples = [
            dict(
                sample,
                tool_case_id=str(i)
                if spec.dataset not in {"DeepSWE", "AutomationBench"}
                else sample["sample_id"],
            )
            for i, sample in enumerate(source["samples"])
        ]
        if manifest.scope == "lite":
            lite = await asyncio.to_thread(read_manifest, settings, manifest)
            wanted = {s["sample_id"]: s["sha256"] for s in lite["samples"]}
            if any(
                wanted.get(s["sample_id"]) != s["sha256"]
                for s in samples
                if s["sample_id"] in wanted
            ):
                raise HTTPException(422, "Lite manifest differs from full manifest")
            # Accuracy Lite selections must map to a contiguous tool range.
            positions = [i for i, s in enumerate(samples) if s["sample_id"] in wanted]
            if len(positions) != len(wanted):
                raise HTTPException(422, "Lite samples missing from full manifest")
            if config["subcommand"] == "llm_accuracy":
                if positions != list(range(positions[0], positions[-1] + 1)):
                    raise HTTPException(
                        422,
                        "Non-contiguous accuracy Lite selection is not supported by this adaptor",
                    )
                params["dataset_test_range"] = f"[{positions[0]}:{positions[-1] + 1}]"
            else:
                params["task_names"] = list(wanted)
        chosen = selected_samples(config, samples)
        if config["subcommand"] == "llm_accuracy":
            # AISBench dataset slicing is authoritative; num_prompts is not consistently
            # honored across supported versions. Freeze the exact effective tool range.
            params["dataset_test_range"] = (
                f"[{chosen[0]['tool_case_id']}:{int(chosen[-1]['tool_case_id']) + 1}]"
            )
        from autoeval.evaluation.tool_dispatch import tool_for

        field = tool_for({"compilation": compiled}).concurrency_field
        attempts = (
            int(params.get("n_attempts", 1))
            if spec.dataset in {"DeepSWE", "AutomationBench"}
            else 1
        )
        concurrency = int(params.get(field, 1))
        if not 1 <= concurrency <= 256 or not 1 <= attempts <= 100:
            raise HTTPException(422, "Invalid concurrency or attempts")
        tasks.append(
            {
                **spec.model_dump(mode="json"),
                "assigned_resource_id": assigned_resource,
                "assigned_resource_kind": body.resource_kind,
                "execution_template": template,
                **({"resolution_error": resolution_error} if resolution_error else {}),
                "compilation": compiled,
                "compilation_sha256": compilation.sha256,
                "standard_baseline_source": {
                    "source_model": source_input.source_model,
                    "revision": source_input.revision,
                    "repository": source_input.repository,
                    "benchmark": source_input.benchmark,
                    "file": copy.deepcopy(
                        source_input.payload.get("files", {}).get("baseline.json")
                    ),
                },
                "manifest_sha256": manifest.sha256,
                "profile_sha256": profile.sha256,
                "tool": profile.contract,
                "samples": chosen,
                "dataset_samples": full.sample_count,
                "subset_scope": manifest.scope,
                "attempts": attempts,
                "concurrency": concurrency,
            }
        )
    return {
        **body.model_dump(mode="json"),
        **pin,
        "target": target,
        "tasks": tasks,
        "planner_revision": PLANNER_REVISION,
    }


def preflight_task_identity(task):
    # The registered compilation hash precedes runtime concurrency overrides.
    return {
        key: task.get(key)
        for key in (
            "task_id",
            "dataset",
            "compilation_id",
            "compilation_sha256",
            "manifest_id",
            "manifest_sha256",
            "profile_sha256",
            "tool",
            "assigned_resource_id",
            "assigned_resource_kind",
            "execution_template",
        )
    }


def selection_identity(inputs):
    return sorted(
        (preflight_task_identity(task) for task in inputs.get("tasks", [])),
        key=lambda task: task["task_id"],
    )
