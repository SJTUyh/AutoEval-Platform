"""Resolve standard input paths from the registered execution environment."""

from pathlib import PurePosixPath

from autoeval.catalog.standard_compilation import BENCHMARKS, leaves, read_repository_config
from autoeval.resources.node_inventory import SharedImage, planning_config


def image_adaptor(image, body):
    revision = image.adaptor_revision
    if revision and "adaptor_revision" in body.model_fields_set and body.adaptor_revision != revision:
        raise ValueError("所选适配器版本与镜像登记不一致，请核对执行镜像")
    return {"adaptor_revision": revision} if revision else {}


def repository_environment(entry, body, settings, registered, history=(), *, automatic=False):
    from autoeval.planning.planning_transport import readonly_mount_paths

    config = planning_config(settings)
    dataset, _, subcommand = BENCHMARKS[entry["benchmark"]]
    agent = subcommand == "harbor_agent"
    family = "harbor" if agent else "aisbench"
    path_key = "path" if agent else "datasets_dir"
    field = "task_path" if agent else "datasets_dir"
    source = entry["files"].get("benchmark_config.json")
    params = read_repository_config(source)["params"] if source else {}
    locked = entry.get("locked_fields") or leaves(read_repository_config(entry["files"]["standard_config.json"]))
    locked_root = locked.get("params.ais_bench_root")
    root = body.tool_root or locked_root
    image = None
    directory = getattr(body, field) or locked.get("params." + path_key) or params.get(path_key)
    roots = set()
    mounts = set()
    selected_nodes = []
    legacy = set()
    for resource_id in body.resource_ids or registered:
        node = config.get(str(resource_id), {})
        if "datasets" in node:
            if body.execution != "docker" or dataset not in node["datasets"]:
                continue
            image = SharedImage.model_validate(config["aisbench_runtime"])
            roots.add(image.tool_root)
            targets = [readonly_mount_paths(m)[1] for m in node["datasets"][dataset]]
            mounts.update(targets)
            selected_nodes.append((image.tool_root, targets))
            if any(path and path != image.tool_root for path in (body.tool_root, locked_root)):
                raise ValueError("标准或手选源码目录与已登记镜像不一致")
        else:
            executors = node.get("executors", {})
            if any(
                key.split("@")[0] == family and value.get("image_id")
                for key, value in executors.items()
            ):
                legacy.add(str(resource_id))
    if not image and not root:
        root = params.get("ais_bench_root")
    execution = body.execution
    bindings = []
    matched_ids = set()
    for saved in history:
        runtime = saved.get("runtime_config") or {}
        ids = set(runtime.get("resource_ids", []))
        if ids & legacy:
            matched_ids.update(ids & legacy)
            bindings.append({**saved["config"]["params"], **runtime})
    using_legacy = False
    if automatic:
        # Automatic resolution always prefers the newest Docker binding and ignores
        # historical local or other execution modes.
        bindings = [binding for binding in bindings if binding.get("execution") == "docker"][:1]
    else:
        modes = {binding.get("execution") for binding in bindings}
        using_legacy = not roots and bool(bindings)
        if using_legacy and len(modes) > 1:
            raise ValueError("已绑定资源有多种运行方式，请在配置详情选择运行方式")
        if using_legacy and len(modes) == 1:
            execution = next(iter(modes))
    for binding in bindings:
        if binding.get("execution") == execution:
            if binding.get("ais_bench_root"):
                roots.add(binding["ais_bench_root"])
            if binding.get(path_key):
                mounts.add(binding[path_key])
    if body.resource_ids and selected_nodes:
        # Selected shared-image nodes own the executable source and dataset roots.
        image_roots = {node_root for node_root, _ in selected_nodes}
        if len(image_roots) > 1:
            raise ValueError("候选资源使用不同的 AISBench 源码目录，请选择资源或指定目录")
        candidates = []
        for _, targets in selected_nodes:
            for target in targets:
                if target not in candidates:
                    candidates.append(target)
        if directory:
            if not any(PurePosixPath(directory).is_relative_to(target) for target in candidates):
                if len(candidates) == 1:
                    directory = candidates[0]
                elif candidates:
                    raise ValueError(
                        "候选资源登记了多个数据目录，请选择资源或在配置详情指定目录："
                        + ", ".join(candidates)
                    )
        elif len(candidates) > 1:
            raise ValueError(
                "候选资源登记了多个数据目录，请选择资源或在配置详情指定目录："
                + ", ".join(candidates)
            )
        root = next(iter(image_roots))
        mounts = set(candidates)
    else:
        if not directory and len(mounts) > 1:
            raise ValueError("候选资源登记了多个数据目录，请选择资源或在配置详情指定目录")
        if not root and len(roots) > 1:
            raise ValueError("候选资源使用不同的 AISBench 源码目录，请选择资源或指定目录")
    if body.resource_ids and not (root or roots):
        family = "Harbor" if agent else "AISBench"
        raise ValueError(
            f"所选服务器没有登记 {dataset} 的 {family} 执行模板或源码目录；"
            "请在 SSH 资源池补充对应工具模板后重试。"
        )
    updates = {
        **(image_adaptor(image, body) if image else {}),
        "execution": execution,
        "tool_root": root or next(iter(roots), None),
        field: directory or next(iter(mounts), None),
    }
    if using_legacy and not body.resource_ids:
        updates["resource_ids"] = sorted(matched_ids)
    return type(body).model_validate({**body.model_dump(exclude_unset=True), **updates})
