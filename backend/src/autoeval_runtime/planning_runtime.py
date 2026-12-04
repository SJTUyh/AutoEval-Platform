"""Standalone Linux runtime copied beside job_runtime; never accepts shell commands."""

import hashlib
import importlib.metadata
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

PLANNER_REVISION = "0ee9abf49a57c5accc62df8900693cdcea88ea9a"
ADAPTOR_REVISION = "955089ab32ef696c231d628f5ad0d9da28f430c4"
DEEPSWE_ADAPTOR = "db6bf10c61d28d37da32b1b122ba2c216bc8c3b7"
EXECUTION_ADAPTORS = (ADAPTOR_REVISION, DEEPSWE_ADAPTOR)
PACKAGE_MODULES = {
    "autoeval-task-planner": "autoeval_planner",
    "autoeval-benchmark-adaptor": "autoeval_adaptor",
}


if __package__:
    from . import performance_adapter
else:
    import performance_adapter


def installed_revision(distribution):
    try:
        package = importlib.metadata.distribution(distribution)
        direct = json.loads(package.read_text("direct_url.json") or "{}")
        revision = direct.get("vcs_info", {}).get("commit_id")
        if revision:
            return revision
        if distribution != "autoeval-task-planner":
            return None
        lock_path = Path(__file__).with_name("planner-package.json")
        if not lock_path.exists():
            lock_path = Path(__file__).resolve().parents[2] / "tool-locks" / "planner-package.json"
        lock = json.loads(lock_path.read_text())
        root = Path(package.locate_file("autoeval_planner"))
        actual = {"autoeval_planner/" + p.relative_to(root).as_posix() for p in root.rglob("*.py")}
        if actual != set(lock["files"]):
            return None
        for path, expected_hash in lock["files"].items():
            source = package.locate_file(path).read_bytes()
            if hashlib.sha256(source).hexdigest() == expected_hash:
                continue
            # The offline lock was generated from a checkout with CRLF line endings.
            crlf_source = source.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            if hashlib.sha256(crlf_source).hexdigest() != expected_hash:
                return None
        return lock["revision"]
    except (importlib.metadata.PackageNotFoundError, ValueError, OSError, TypeError):
        return None


def installed_tool_versions():
    planner = installed_revision("autoeval-task-planner")
    adaptor = installed_revision("autoeval-benchmark-adaptor")
    return {
        "planner": {"expected": PLANNER_REVISION, "actual": planner},
        "adaptor": {"expected": ADAPTOR_REVISION, "actual": adaptor},
    }


def package_available(distribution):
    """True when the distribution is installed and its module can be imported."""
    try:
        package = importlib.metadata.distribution(distribution)
    except (importlib.metadata.PackageNotFoundError, ValueError, OSError, TypeError):
        return False
    module = PACKAGE_MODULES.get(distribution)
    if module is None:
        try:
            names = (package.read_text("top_level.txt") or "").split()
        except (OSError, ValueError):
            names = []
        module = names[0] if names else None
    if not module:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, OSError):
        return False


def performance_adapter_available():
    try:
        performance_adapter.adapter_digest()
    except (OSError, ValueError):
        return False
    return True


def _git_revision(root):
    try:
        return subprocess.run(
            ["git", "-c", f"safe.directory={root}", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _module_importable(params, module, root=None):
    executable = params.get("python_executable") or sys.executable
    script = f"import sys; sys.path.insert(0, sys.argv[1]); import {module}"
    arguments = [executable, "-c", script, str(root) if root is not None else ""]
    try:
        return subprocess.run(
            arguments, capture_output=True, check=False, timeout=10
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def harbor_available(params):
    return _module_importable(params, "harbor")


def harbor_actual_revision(params):
    script = """
import importlib.metadata as md, json, pathlib, subprocess, sys
import harbor
module = pathlib.Path(harbor.__file__).resolve()
checkout = next((p for p in module.parents if (p / ".git").exists()), None)
git = ["git", "-c", "safe.directory=" + str(checkout), "-C", str(checkout)]
if checkout and subprocess.run(git + ["ls-files", "--error-unmatch", str(module.relative_to(checkout))],
                               capture_output=True).returncode == 0:
    print(subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip())
else:
    package = md.distribution("harbor")
    value = json.loads(package.read_text("direct_url.json") or "{}").get("vcs_info", {}).get("commit_id")
    print(value or "")
"""
    try:
        completed = subprocess.run(
            [params.get("python_executable") or sys.executable, "-c", script],
            capture_output=True,
            timeout=10,
            check=False,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    revision = next(
        (line.strip() for line in reversed(completed.stdout.splitlines()) if line.strip()), ""
    )
    return revision if completed.returncode == 0 and revision else None


def scorer_path(spec):
    params = spec["compilation"]["config"].get("params", {})
    reference = spec.get("tool", {}).get("scorer_reference")
    root_value = params.get("ais_bench_root")
    if not reference or not isinstance(root_value, str) or not root_value:
        return None
    root = Path(root_value).resolve()
    try:
        path = (root / reference).resolve()
        path.relative_to(root)
    except (OSError, ValueError):
        return None
    return path


def tool_available(spec):
    """Capability check: tool files exist and the entry can be imported.

    Version and scorer hash differences are reported as warnings; only missing
    executables, sources or scorers block. Returns ``(revision, reasons, warnings)``.
    """
    config = spec["compilation"]["config"]
    params = config.get("params", {})
    tool = spec.get("tool", {})
    reasons, warnings = [], []
    root_value = params.get("ais_bench_root")
    root = Path(root_value) if isinstance(root_value, str) and root_value else None
    if root is None or not root.is_dir():
        return None, ["tool_root_unavailable"], warnings
    expected = tool.get("revision")
    if config.get("subcommand") == "harbor_agent":
        if not harbor_available(params):
            return None, ["harbor_unavailable"], warnings
        revision = harbor_actual_revision(params)
        if revision and expected and revision != expected:
            warnings.append("harbor_version_differs")
        return revision, reasons, warnings
    revision = _git_revision(root)
    if revision and expected and revision != expected:
        warnings.append("tool_version_differs")
    if not _module_importable(params, "ais_bench", root):
        reasons.append("ais_bench_entry_unavailable")
    scorer = scorer_path(spec)
    if scorer is None:
        reasons.append("scorer_reference_missing")
    elif not scorer.is_file() or not os.access(scorer, os.R_OK):
        reasons.append("scorer_unavailable")
    elif tool.get("scorer_sha256"):
        try:
            digest = hashlib.sha256(scorer.read_bytes()).hexdigest()
        except OSError:
            digest = None
        if digest and digest != tool["scorer_sha256"]:
            warnings.append("scorer_hash_differs")
    return revision, reasons, warnings



def check_tool_environment(config):
    """Run the pinned adaptor's dependency checks without inference or real credentials."""
    value = json.loads(json.dumps(config))
    with tempfile.TemporaryDirectory(prefix="autoeval-preflight-") as directory:
        value["params"]["work_dir"] = directory
        value["params"]["api_key"] = "non-generating-preflight-placeholder"
        path = Path(directory) / "config.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        path.chmod(0o600)
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from autoeval_adaptor.cli import main; raise SystemExit(main())",
                "--config",
                str(path),
                "--preflight-only",
                *(["--local"] if installed_revision("autoeval-benchmark-adaptor") == DEEPSWE_ADAPTOR else []),
            ],
            capture_output=True,
            check=False,
            timeout=10,
        )
        return result.returncode == 0


def check_task_selection(config, mount_targets=()):
    params = config["params"]
    selection = {
        key: params[key]
        for key in ("task_names", "exclude_task_names", "n_tasks")
        if params.get(key) is not None
    }
    selection["path"] = params["path"]
    code = (
        "import asyncio,json,sys; from pathlib import Path; "
        "from harbor.models.job.config import DatasetConfig; "
        "d=json.loads(sys.argv[1]);d['path']=Path(d['path']); "
        "tasks=asyncio.run(DatasetConfig(**d).get_task_configs(disable_verification=False)); "
        "assert tasks, 'No tasks selected'; "
        "roots=[Path(p).resolve(strict=True) for p in json.loads(sys.argv[2])]; "
        "assert not roots or all(any(Path(t.path).resolve(strict=True).is_relative_to(r) "
        "for r in roots) for t in tasks), 'Task outside registered mounts'"
    )
    return (
        subprocess.run(
            [params.get("python_executable") or sys.executable, "-c", code,
             json.dumps(selection), json.dumps(mount_targets)],
            capture_output=True,
            check=False,
            timeout=5,
        ).returncode
        == 0
    )


def check_accuracy_mounts(params, targets):
    """Read the data file selected by the locked AISBench config inside a declared mount."""
    from autoeval_adaptor.discovery import resolve_dataset
    from autoeval_adaptor.errors import DiscoveryError

    root = Path(params["ais_bench_root"])
    try:
        refs = [resolve_dataset(root, name) for name in params["datasets"]]
    except DiscoveryError:
        return False
    code = r"""
import csv, importlib, itertools, json, pathlib, re, sys
root, refs, mounts, selection = json.loads(sys.argv[1])
sys.path.insert(0, root)
from ais_bench.benchmark.datasets.utils.datasets import get_data_path
last = re.fullmatch(r"\[\d+:(\d+)\]", selection or "")
required = int(last.group(1)) if last else 1
csv.field_size_limit(2**31 - 1)
for module, variable in refs:
    rows = getattr(importlib.import_module(module), variable)
    if not rows:
        sys.exit(1)
    for row in rows:
        path = pathlib.Path(get_data_path(row["path"]))
        if path.is_dir() and row.get("name"):
            path = path / row["name"]
        path = path.resolve(strict=True)
        if not any(path.is_relative_to(pathlib.Path(m).resolve()) for m in mounts):
            sys.exit(1)
        with path.open(encoding="utf-8-sig", newline="") as source:
            records = csv.reader(source, delimiter="\t" if path.suffix.lower() == ".tsv" else ",")
            next(records, None)
            if sum(1 for _ in itertools.islice(records, required)) != required:
                sys.exit(1)
"""
    inputs = [str(root), [(ref.module, ref.variable) for ref in refs], targets,
              params.get("dataset_test_range")]
    return subprocess.run(
        [params.get("python_executable") or sys.executable, "-c", code, json.dumps(inputs)],
        capture_output=True, check=False, timeout=40,
    ).returncode == 0


def harbor_revision_matches(params, expected):
    # Resolve the module using the interpreter actually selected for the Agent task.
    script = """
import importlib.metadata as md, json, pathlib, subprocess, sys
import harbor
module = pathlib.Path(harbor.__file__).resolve()
checkout = next((p for p in module.parents if (p / ".git").exists()), None)
git = ["git", "-c", "safe.directory=" + str(checkout), "-C", str(checkout)]
if checkout and subprocess.run(git + ["ls-files", "--error-unmatch", str(module.relative_to(checkout))],
                               capture_output=True).returncode == 0:
    actual = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
else:
    package = md.distribution("harbor")
    assert module.parent == pathlib.Path(package.locate_file("harbor")).resolve()
    actual = json.loads(package.read_text("direct_url.json") or "{}").get("vcs_info", {}).get("commit_id")
sys.exit(0 if actual == sys.argv[1] else 1)
"""
    return subprocess.run(
        [params.get("python_executable") or sys.executable, "-c", script, expected],
        capture_output=True, timeout=10, check=False,
    ).returncode == 0


def blocking_detail(code, context):
    """Explain one blocking reason with the observed value and a fix action."""
    data_path = context.get("data_path")
    tool_root = context.get("tool_root")
    scorer = context.get("scorer")
    python = context.get("python")
    dataset = context.get("dataset")
    image_id = context.get("image_id")
    resource_id = context.get("resource_id")
    actual = context.get("actual_tool_revision")
    if code == "dataset_path_missing":
        return {
            "code": code,
            "title": "数据路径未配置",
            "detail": f"数据集 {dataset} 没有可用的数据路径。",
            "action": "在标准配置或服务器资源中登记数据集目录后重新预检。",
        }
    if code == "dataset_path_unavailable":
        return {
            "code": code,
            "title": "数据目录不可用",
            "detail": f"数据集 {dataset} 的目录不存在或不可访问：{data_path}",
            "action": "确认目录已挂载到执行环境并具备读取权限后重新预检。",
        }
    if code == "dataset_mount_content_mismatch":
        return {
            "code": code,
            "title": "数据集挂载内容不符",
            "detail": f"数据文件不在登记挂载内或无法按切片读取：{data_path}",
            "action": "核对挂载目标是否覆盖数据文件，并检查数据集切片范围。",
        }
    if code == "tool_root_unavailable":
        return {
            "code": code,
            "title": "工具目录不可用",
            "detail": f"AISBench 工具根目录不存在或不是目录：{tool_root}",
            "action": "登记该服务器实际的 AISBench 源码目录，或修正标准配置中的工具根路径。",
        }
    if code == "ais_bench_entry_unavailable":
        return {
            "code": code,
            "title": "AISBench 入口不可导入",
            "detail": f"在 {tool_root} 下用 {python} 无法导入 ais_bench。",
            "action": "确认工具根目录包含 ais_bench 包及其依赖，并检查 python_executable。",
        }
    if code == "scorer_reference_missing":
        return {
            "code": code,
            "title": "评分文件未登记",
            "detail": f"工具档案缺少评分文件引用（工具根 {tool_root}）。",
            "action": "重新生成或同步标准配置，使评分文件引用与工具版本一致。",
        }
    if code == "scorer_unavailable":
        return {
            "code": code,
            "title": "评分文件不可读",
            "detail": f"评分文件不存在或不可读：{scorer}",
            "action": "恢复评分文件，或更新标准配置中的评分文件路径。",
        }
    if code == "harbor_unavailable":
        return {
            "code": code,
            "title": "Harbor 组件不可导入",
            "detail": f"用 {python} 无法导入 harbor（工具根 {tool_root}）。",
            "action": "在镜像或工具根目录安装 Harbor，并检查 python_executable。",
        }
    if code == "tool_environment_preflight_failed":
        return {
            "code": code,
            "title": "工具依赖预检失败",
            "detail": f"数据集 {dataset} 的 Harbor 工具依赖预检未通过。",
            "action": "检查镜像内 Harbor、Agent 依赖和挂载后重新预检。",
        }
    if code == "tool_environment_preflight_unavailable":
        return {
            "code": code,
            "title": "工具依赖预检不可用",
            "detail": f"数据集 {dataset} 的 Harbor 依赖预检无法执行（工具根 {tool_root}）。",
            "action": "确认执行环境的 Python 与 Harbor 依赖可启动后重新预检。",
        }
    if code == "task_selection_preflight_failed":
        return {
            "code": code,
            "title": "任务选择不可用",
            "detail": f"数据集 {dataset} 所选任务无法在登记挂载内解析。",
            "action": "检查 task_names、任务路径和登记挂载后重新预检。",
        }
    if code == "harbor_network_unavailable":
        return {
            "code": code,
            "title": "Harbor 网络容量不足",
            "detail": f"数据集 {dataset} 需要可用的 Harbor 网络，但当前未检测到可用网络。",
            "action": "释放 Docker 网络或调整网络容量预算后重新预检。",
        }
    if code == "performance_environment_unavailable":
        return {
            "code": code,
            "title": "性能测评环境不可用",
            "detail": f"数据集 {dataset} 的 tokenizer 或语料路径无法加载：{data_path}",
            "action": "检查 tokenizer 挂载、语料路径和依赖后重新预检。",
        }
    if code == "tool_check_unavailable":
        return {
            "code": code,
            "title": "工具能力检查失败",
            "detail": f"无法检查数据集 {dataset} 的工具目录 {tool_root}。",
            "action": "确认工具目录可访问后重新预检。",
        }
    if code == "ssh_execution_template_changed":
        return {
            "code": code,
            "title": "执行模板已变更",
            "detail": f"数据集 {dataset} 的执行模板与冻结值不一致（镜像 {image_id}）。",
            "action": "重新检查环境，或重新配置该数据集的执行模板后再提交。",
        }
    if code == "dataset_mount_missing":
        return {
            "code": code,
            "title": "数据集挂载缺失",
            "detail": f"资源 {resource_id} 未登记数据集 {dataset} 的挂载。",
            "action": "在服务器资源中为该数据集登记挂载目录后重新预检。",
        }
    if code == "dataset_execution_config_mismatch":
        return {
            "code": code,
            "title": "执行配置不匹配",
            "detail": f"资源 {resource_id} 已登记数据集 {dataset} 的挂载，但没有可用的执行模板。",
            "action": "核对工具版本、镜像与挂载，使模板与标准配置匹配后重新预检。",
        }
    if code == "dataset_resource_mismatch":
        return {
            "code": code,
            "title": "执行资源不匹配",
            "detail": f"数据集 {dataset} 没有可用的 SSH 执行资源。",
            "action": "选择已登记且可执行的服务器资源后重新预检。",
        }
    if code == "dataset_mount_unavailable":
        return {
            "code": code,
            "title": "数据集挂载不可用",
            "detail": f"数据集 {dataset} 的挂载源在服务器上不存在：{data_path}",
            "action": "恢复挂载源目录或更新资源登记后重新预检。",
        }
    if code == "shared_image_unavailable":
        return {
            "code": code,
            "title": "共享镜像不可用",
            "detail": f"资源 {resource_id} 上找不到执行模板镜像 {image_id}。",
            "action": "在服务器上加载登记镜像，或更新资源登记后重新预检。",
        }
    if code in {
        "output_directory_unavailable",
        "output_directory_not_writable",
        "output_directory_ownership_conflict",
        "output_mount_mismatch",
    }:
        return {
            "code": code,
            "title": "输出目录不可用",
            "detail": f"数据集 {dataset} 的输出目录无法挂载或写入（资源 {resource_id}）。",
            "action": "检查输出目录的挂载、归属与写权限后重新预检。",
        }
    if code == "harbor_private_daemon_unavailable":
        return {
            "code": code,
            "title": "Harbor 私有 Docker 不可用",
            "detail": f"数据集 {dataset} 的私有 Docker 守护进程未就绪（资源 {resource_id}）。",
            "action": "检查私有 Docker 服务与 socket 权限后重新预检。",
        }
    if code in {
        "deepswe_host_images_unavailable",
        "harbor_private_daemon_image_import_failed",
    }:
        return {
            "code": code,
            "title": "Harbor 私有镜像不可用",
            "detail": f"Harbor 私有 Docker 无法导入或访问任务镜像（资源 {resource_id}）。",
            "action": "检查私有 Docker 的镜像导入权限与磁盘空间后重新预检。",
        }
    if code == "debug_storage_unavailable":
        return {
            "code": code,
            "title": "持久化挂载不可用",
            "detail": f"执行器 {resource_id} 缺少可写持久挂载。",
            "action": "为规划容器登记可写持久卷后重新预检。",
        }
    if code == "adaptor_unavailable":
        return {
            "code": code,
            "title": "Adaptor 不可导入",
            "detail": f"实际版本 {actual} 的执行 Adaptor 无法导入。",
            "action": "在规划容器内安装或修复 autoeval-benchmark-adaptor 后重新预检。",
        }
    if code == "planner_unavailable":
        return {
            "code": code,
            "title": "Planner 不可导入",
            "detail": f"实际版本 {actual} 的规划器无法导入。",
            "action": "在规划容器内安装或修复 autoeval-task-planner 后重新预检。",
        }
    return {
        "code": code,
        "title": "环境检查未通过",
        "detail": f"检查项 {code} 未通过（数据集 {dataset}）。",
        "action": "检查执行资源与工具配置后重新预检。",
    }


def inspect_dataset(task, *, networks, validated):
    config = task["compilation"]["config"]
    params = config["params"]
    runtime = task["compilation"].get("runtime_config", {})
    expected = task.get("tool", {}).get("revision")
    scorer = scorer_path(task)
    context = {
        "dataset": task["dataset"],
        "tool_root": params.get("ais_bench_root"),
        "scorer": str(scorer) if scorer else task.get("tool", {}).get("scorer_reference"),
        "python": params.get("python_executable") or sys.executable,
        "expected_tool_revision": expected,
    }
    if config["subcommand"] in {"llm_perf", "agentx"} and params.get("kind") in {"agentx", "inference"}:
        data_path = params.get("corpus_path", params.get("tokenizer_path"))
        reasons, warnings = [], []
        revision = None
        try:
            revision, reasons, warnings = tool_available(task)
        except (KeyError, OSError, ValueError, subprocess.SubprocessError):
            reasons.append("tool_check_unavailable")
        try:
            performance_adapter.check_environment(params)
        except (ValueError, ImportError, OSError, subprocess.SubprocessError):
            reasons.append("performance_environment_unavailable")
        context.update(data_path=data_path, actual_tool_revision=revision)
        return {
            "task_id": task["task_id"], "dataset": task["dataset"],
            "tool_root": params.get("ais_bench_root"), "data_path": data_path,
            "tool_revision": revision, "expected_tool_revision": expected,
            "blocking_reasons": reasons, "warnings": warnings,
            "blocking_details": [blocking_detail(reason, context) for reason in reasons],
        }
    data_path = (
        runtime.get("datasets_dir")
        if config["subcommand"] == "llm_accuracy"
        else params.get("path")
    )
    reasons, warnings = [], []
    if not data_path:
        reasons.append("dataset_path_missing")
    elif not Path(data_path).is_dir():
        reasons.append("dataset_path_unavailable")
    tool_revision = None
    try:
        tool_revision, tool_reasons, warnings = tool_available(task)
        reasons.extend(tool_reasons)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        reasons.append("tool_check_unavailable")
    if not reasons and task.get("accuracy_mounts"):
        try:
            if not check_accuracy_mounts(params, task["accuracy_mounts"]):
                reasons.append("dataset_mount_content_mismatch")
        except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            reasons.append("dataset_mount_content_mismatch")
    if not reasons and config.get("subcommand") == "harbor_agent":
        try:
            if not check_tool_environment(config):
                reasons.append("tool_environment_preflight_failed")
            elif not check_task_selection(config, task.get("harbor_mounts", ())):
                reasons.append("task_selection_preflight_failed")
        except (OSError, ValueError, subprocess.SubprocessError):
            reasons.append("tool_environment_preflight_unavailable")
    if task["dataset"] in {"DeepSWE", "AutomationBench"} and not networks:
        reasons.append("harbor_network_unavailable")
    if task["dataset"] not in validated:
        warnings.append("dataset_not_validated")
    context.update(data_path=data_path, actual_tool_revision=tool_revision)
    return {
        "task_id": task["task_id"],
        "dataset": task["dataset"],
        "data_path": data_path,
        "tool_root": params.get("ais_bench_root"),
        "tool_revision": tool_revision,
        "expected_tool_revision": expected,
        "blocking_reasons": reasons,
        "warnings": warnings,
        "blocking_details": [blocking_detail(reason, context) for reason in reasons],
    }



def preflight(tasks=None):
    import resource

    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        mem[key] = int(value.strip().split()[0])
    networks = None
    if shutil.which("docker"):
        response = subprocess.run(
            ["docker", "network", "ls", "-q"], capture_output=True, timeout=10, check=False
        )
        if response.returncode == 0:
            # Exhaustion cannot be inferred from network count; explicit pool budget required.
            configured = os.environ.get("AE_HARBOR_NETWORK_CAPACITY")
            if configured:
                networks = max(0, int(configured) - len(response.stdout.splitlines()))
    cpu = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    versions = installed_tool_versions()
    planner_ready = package_available("autoeval-task-planner")
    adaptor_ready = package_available("autoeval-benchmark-adaptor")
    if tasks:
        expected = {task["compilation"].get("adaptor_revision", ADAPTOR_REVISION) for task in tasks}
        if len(expected) == 1:
            versions["adaptor"]["expected"] = next(iter(expected))
    # Respect container cgroup limits rather than treating the host as available capacity.
    cpu_max = Path("/sys/fs/cgroup/cpu.max")
    if cpu_max.exists():
        quota, period = cpu_max.read_text().split()
        if quota != "max":
            cpu = min(cpu, int(quota) / int(period))
    available_mem = mem["MemAvailable"] // 1024
    memory_max = Path("/sys/fs/cgroup/memory.max")
    if memory_max.exists() and memory_max.read_text().strip() != "max":
        available_mem = min(
            available_mem,
            max(
                0,
                (
                    int(memory_max.read_text())
                    - int(Path("/sys/fs/cgroup/memory.current").read_text())
                )
                // 1024**2,
            ),
        )
    validated = {name.strip() for name in os.environ.get("AE_VALIDATED_DATASETS", "").split(",")}
    checks = (
        [inspect_dataset(task, networks=networks, validated=validated) for task in tasks]
        if tasks is not None
        else []
    )
    if tasks is None:
        # A probe without a task selection reports only previously declared capabilities.
        supported = [
            d
            for d in ["GPQA", "MMMU-Pro", "DeepSWE"]
            if d in validated and (d != "DeepSWE" or networks)
        ]
    else:
        supported = sorted({c["dataset"] for c in checks if not c["blocking_reasons"]})
    blockers = []
    if tasks and all(t["compilation"]["config"]["params"].get("kind") in {"agentx", "inference"} for t in tasks):
        adaptor_ready = performance_adapter_available()
        versions["adaptor"] = {
            "actual": performance_adapter.adapter_digest(),
            "expected": tasks[0]["compilation"]["adaptor_revision"],
        }
    if not adaptor_ready:
        blockers.append("adaptor_unavailable")
    selection_ready = bool(supported) and all(not check["blocking_reasons"] for check in checks)
    if not selection_ready:
        blockers.append("no_supported_datasets")
    return {
        "cpu_cores": cpu,
        "mem_mb": available_mem,
        "disk_gb": shutil.disk_usage(Path.cwd()).free / 1024**3,
        "network_available": networks,
        "captured_at": datetime.now(UTC).isoformat(),
        "planner_ready": planner_ready,
        "adaptor_ready": adaptor_ready,
        "tool_versions": versions,
        "dataset_checks": checks,
        "blocking_reasons": blockers,
        "blocking_details": [d for check in checks for d in check.get("blocking_details", [])],
        "execution_ready": adaptor_ready and selection_ready,
        "supported_datasets": supported,
        "max_probe_concurrency": int(os.environ.get("AE_MAX_PROBE_CONCURRENCY", "8")),
        "node_id": hashlib.sha256(Path("/proc/sys/kernel/random/boot_id").read_bytes()).hexdigest(),
        "process_limit": resource.getrlimit(resource.RLIMIT_NPROC)[0],
    }


def validate_spec(spec):
    if spec.get("kind") not in {"planner_probe", "planner_plan", "adaptor"}:
        raise ValueError("Unsupported controlled job")
    if spec["kind"] == "planner_plan":
        if set(spec) != {"kind", "credential", "inputs", "curve", "resource", "history"}:
            raise ValueError("Unknown plan fields")
        if len(json.dumps(spec)) > 8 * 1024 * 1024:
            raise ValueError("Plan input too large")
        return
    if spec["kind"] == "planner_probe":
        if set(spec) - {"kind", "options", "credential"}:
            raise ValueError("Unknown probe fields")
        options = spec["options"]
        if set(options) != {
            "base_url",
            "model",
            "concurrency_levels",
            "requests_per_level",
            "prompt_tokens",
            "max_tokens",
        }:
            raise ValueError("Unsupported probe options")
        if any(type(n) is not int or not 1 <= n <= 64 for n in options["concurrency_levels"]):
            raise ValueError("Invalid concurrency")
        if (
            not 1 <= options["requests_per_level"] <= 64
            or not 1 <= options["max_tokens"] <= 4096
            or not 1 <= options["prompt_tokens"] <= 4096
        ):
            raise ValueError("Invalid probe budget")
    else:
        if set(spec) - {
            "kind",
            "compilation",
            "tool",
            "credential",
            "case_contract",
            "harbor_dispatch_contract",
            "skip_aisbench_warmup",
        } or not {
            "kind",
            "compilation",
            "tool",
            "credential",
        }.issubset(spec):
            raise ValueError("Unknown adaptor fields")
        config = spec["compilation"].get("config", {})
        perf = config.get("subcommand") in {"agentx", "llm_perf"} and config.get("params", {}).get("kind") in {"agentx", "inference"}
        allowed_revisions = (performance_adapter.adapter_digest(),) if perf else EXECUTION_ADAPTORS
        if spec["compilation"]["adaptor_revision"] not in allowed_revisions:
            raise ValueError("Unpinned adaptor")
        if "skip_aisbench_warmup" in spec and (
            spec["skip_aisbench_warmup"] is not True
            or spec["compilation"]["config"]["subcommand"] != "llm_accuracy"
        ):
            raise ValueError("Warmup control requires AISBench accuracy")


def aisbench_without_warmup(folder, executable):
    wrapper = folder / "aisbench-python-no-warmup"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-m" ] && [ "$2" = "ais_bench.benchmark.cli.main" ]; then\n'
        '  set -- "$@" --num-warmups 0\n'
        "fi\n"
        f'exec {shlex.quote(executable)} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    return str(wrapper)


def verify_tool(spec):
    config = spec["compilation"]["config"]
    root = Path(config["params"]["ais_bench_root"])
    if not root.is_absolute():
        raise ValueError("Absolute tool root required")
    revision = (
        subprocess.run(
            ["git", "-c", f"safe.directory={root}", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            timeout=10,
        )
        .stdout.decode()
        .strip()
    )
    if revision != spec["tool"]["revision"]:
        raise ValueError("Tool revision mismatch")
    scorer = (root / spec["tool"]["scorer_reference"]).resolve()
    if (
        not scorer.is_relative_to(root.resolve())
        or hashlib.sha256(scorer.read_bytes()).hexdigest() != spec["tool"]["scorer_sha256"]
    ):
        raise ValueError("Scorer identity mismatch")
    return revision


def controlled_failure_reason(spec, exc):
    if spec.get("kind") != "planner_probe":
        if isinstance(exc, ValueError):
            message = str(exc)
            if message == "Exactly one unified_result.json required":
                return "native_unified_result_missing_or_ambiguous"
            safe = {
                "Planner unavailable": "planner_unavailable",
                "Adaptor unavailable": "adaptor_unavailable",
                "Performance adapter unavailable": "performance_environment_unavailable",
                "Dataset directory missing in execution environment": "dataset_path_unavailable",
            }
            if message in safe:
                return safe[message]
            if message.startswith("Tool unavailable"):
                return "tool_unavailable"
        return "controlled_job_failed"
    from autoeval_planner.errors import ProbeError

    if isinstance(exc, TimeoutError):
        return "probe_timeout"
    if isinstance(exc, OSError) and not isinstance(exc, ProbeError):
        return "probe_connection_failed"
    if not isinstance(exc, ProbeError):
        return "remote_probe_failed"
    message = str(exc).lower()
    if any(value in message for value in ("timed out", "timeout", "http 408", "http 504")):
        return "probe_timeout"
    if "http 401" in message or "http 403" in message:
        return "probe_authentication_failed"
    if "http 429" in message:
        return "probe_rate_limited"
    if any(
        value in message
        for value in ("http 400", "http 404", "http 405", "http 415", "http 422", "json")
    ):
        return "probe_protocol_incompatible"
    if "璇锋眰澶辫触" in message:
        return "probe_connection_failed"
    return "remote_probe_failed"


def read_unified_result(output, credential):
    candidates = list(output.rglob("unified_result.json"))
    if len(candidates) != 1 or candidates[0].is_symlink() or not candidates[0].is_file():
        raise ValueError("Exactly one regular unified_result.json required")
    with candidates[0].open("rb") as stream:
        raw = stream.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("Unified result too large")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise TypeError("Unified result must be an object")
    if credential and credential in json.dumps(result, ensure_ascii=False):
        raise ValueError("Credential present in result")
    return result, len(raw)


def restore_accuracy_indices(result, contract):
    mapping = (contract or {}).get("slice_index_to_tool_id")
    if mapping is None:
        return
    for case in result.get("cases", []):
        index = str(case.get("case_id"))
        if index not in mapping:
            raise ValueError("Unified output exceeds frozen accuracy slice")
        case["native_case_id"] = index
        case["case_id"] = mapping[index]


def collect_terminal_harbor_trials(output, credential):
    """Preserve terminal native scoring files without guessing unified sample scores."""
    candidates = []
    root = output.resolve()
    for path in sorted(output.rglob("result.json")):
        if (
            path.is_symlink()
            or not path.is_file()
            or not path.resolve().is_relative_to(root)
            or path.stat().st_size > 8 * 1024 * 1024
        ):
            continue
        try:
            with path.open("rb") as stream:
                raw = stream.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024 or (credential and credential.encode() in raw):
                continue
            result = json.loads(raw)
        except (OSError, ValueError):
            continue
        if (
            isinstance(result, dict)
            and result.get("trial_name") == path.parent.name
            and isinstance(result.get("task_name"), str)
            and result.get("finished_at")
        ):
            candidates.append({"trial_dir": path.parent.name})
    if not candidates:
        return []
    attach_harbor_evidence(
        output, {"cases": candidates}, 8 * 1024 * 1024, credential, include_trajectories=False
    )
    return [case["harbor_artifact"] for case in candidates]


def job_outputs(folder, credential):
    """Capture bounded previews of the tool's two output trees before cleanup."""
    import codecs
    import stat

    if __package__:
        from .debug_files import AUTH, LIMIT, OUTPUT_ROOTS, permitted, text_preview
    else:
        from debug_files import AUTH, LIMIT, OUTPUT_ROOTS, permitted, text_preview

    entries = []
    budget = 1024 * 1024
    secret = credential.encode() if credential else b""
    if not hasattr(os, "fwalk"):
        return entries

    def walk():
        for root in OUTPUT_ROOTS:
            output = performance_adapter.job_output_dir(folder) if root == "output" else folder / root
            if output.is_dir() and not output.is_symlink():
                for directory, dirs, names, parent in os.fwalk(output, follow_symlinks=False):
                    yield Path(root) / Path(directory).relative_to(output), dirs, names, parent

    for relative, dirs, names, parent in walk():
        dirs.sort()
        for name in sorted(names):
            path = (relative / name).as_posix()
            if (credential and credential in path) or AUTH.search(path):
                continue
            if any(ord(c) < 32 or c == chr(92) for c in path):
                continue
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                entry = {"path": path, "size": info.st_size}
                entries.append(entry)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or not all(permitted(part) for part in (relative / name).parts)):
                    entry["state"] = "protected"
                    continue
                if budget <= 2:
                    entry["state"] = "separate"
                    continue
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(fd)
                    if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                        continue
                    limit = min(LIMIT, opened.st_size)
                    raw = stream.read(limit + len(secret))
                if len(raw) < limit:
                    continue
                visible = raw[:limit]
                if secret:
                    split = raw.find(secret, max(0, limit - len(secret) + 1))
                    if 0 <= split < limit:
                        visible = raw[:split] + b"[REDACTED]"
                    visible = visible.replace(secret, b"[REDACTED]")
                if any(ch < 32 and ch not in b"\t\r\n" for ch in visible):
                    entry["state"] = "binary"
                    continue
                decoder = codecs.getincrementaldecoder("utf8")()
                text = decoder.decode(visible, final=limit == opened.st_size)
                end = limit - len(decoder.getstate()[0])
                preview = text_preview(text, 0, end, opened.st_size)
                if preview["state"] == "text":
                    cost = len(json.dumps(preview["content"]).encode())
                    if cost <= budget:
                        entry["content"] = preview["content"]
                        entry["end"] = end
                        budget -= cost
                    else:
                        entry["state"] = "separate"
                else:
                    entry["state"] = preview["state"]
            except UnicodeError:
                entry["state"] = "binary"
            except OSError:
                continue
    return entries


def attach_harbor_evidence(output, result, budget, credential=None, *, include_trajectories=True):
    """Keep scoring for every case before spending the remainder on trajectories."""
    root = output.resolve()
    directories = {}
    for path in output.rglob("*"):
        if path.is_dir() and not path.is_symlink():
            directories.setdefault(path.name, []).append(path)
    trails = []

    def content(path):
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
            return None
        if path.stat().st_size > 8 * 1024 * 1024:
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None
        if len(text.encode()) > 8 * 1024 * 1024 or (credential and credential in text):
            return None
        return text

    for case in result.get("cases", []):
        name = case.get("trial_dir", "")
        paths = directories.get(name, []) if name and Path(name).name == name else []
        if len(paths) > 1:
            raise ValueError("Ambiguous native trial directory")
        files = {}
        if len(paths) == 1:
            for relative in (
                "result.json",
                "verifier/reward.txt",
                "verifier/reward.json",
                "verifier/reward-details.json",
            ):
                value = content(paths[0] / relative)
                if value is not None:
                    files[relative] = value
        artifact = {"trial_name": name, "files": files}
        size = len(json.dumps(artifact).encode())
        if size > min(10 * 1024 * 1024, budget):
            raise ValueError("Scoring evidence exceeds collection budget; preserve remote output")
        budget -= size
        case["harbor_artifact"] = artifact
        if len(paths) == 1 and include_trajectories:
            trails.append((case, paths[0] / "agent/trajectory.json"))
    for case, path in trails:
        value = content(path)
        if value is None:
            continue
        artifact = case["harbor_artifact"]
        enriched = {**artifact, "files": {**artifact["files"], "agent/trajectory.json": value}}
        extra = len(json.dumps(enriched).encode()) - len(json.dumps(artifact).encode())
        if extra <= budget:
            case["harbor_artifact"] = enriched
            budget -= extra
        else:
            case["trajectory_evidence"] = {
                "status": "retained_remote",
                "relative_path": str(path.relative_to(output)),
                "sha256": hashlib.sha256(value.encode()).hexdigest(),
            }


def scope_harbor_compose(folder, environment):
    """Prefix pinned Harbor's Compose project names and journal them before Docker I/O."""
    import uuid

    docker = shutil.which("docker", path=environment.get("PATH"))
    if not docker:
        return
    try:
        daemon = subprocess.check_output(
            [docker, "info", "--format", "{{.ID}}"],
            env=environment,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return
    if not daemon:
        return
    owner = uuid.UUID(environment.get("AE_HOST_DOCKER_OWNER", folder.name)).hex
    journal = folder / "compose-projects"
    journal.mkdir(mode=0o700, exist_ok=True)
    wrapper_dir = folder / "compose-bin"
    wrapper_dir.mkdir(mode=0o700, exist_ok=True)
    wrapper = wrapper_dir / "docker"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['compose'] and '--project-name' in args:\n"
        "    index = args.index('--project-name') + 1\n"
        "    digest = hashlib.sha256(args[index].encode()).hexdigest()[:16]\n"
        f"    project = 'ae-{owner}-' + digest\n"
        f"    (Path({str(journal)!r}) / project).touch(mode=0o600, exist_ok=True)\n"
        "    args[index] = project\n"
        f"os.execv({docker!r}, [{docker!r}, *args])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    (journal / "daemon.json").write_text(json.dumps({"id": daemon}), encoding="utf-8")
    environment["PATH"] = str(wrapper_dir) + os.pathsep + environment.get("PATH", "")


class OnlineBadcaseObserver:
    """Incrementally read ``online_badcase`` tags for the frozen accuracy slice.

    Only records from the contracted dataset and the frozen tool cases are
    counted: native slice indices are mapped back to the frozen sample
    identifiers, so a ``[4:6]`` slice reports the same samples as the manifest.
    The observer is read-only and bounded: it never raises into the execution
    loop, never touches model requests, and keeps only the most recent hits.
    """

    DETAIL_LIMIT = 20
    DETAIL_FIELDS = (
        "reason",
        "period",
        "detected_at_chars",
        "total_chars",
        "repeat_chars",
        "wasted_ms",
        "aborted",
        "max_out_len_hit",
    )

    def __init__(self, output, contract):
        self.output = Path(output)
        self.model_abbr = str(contract["model_abbr"])
        self.dataset_abbr = str(contract["dataset_abbr"])
        self.sample_ids = dict(contract["sample_ids"])
        # Native index -> frozen tool case id; absent when the slice starts at 0.
        self.slice_map = dict(contract.get("slice_index_to_tool_id") or {})
        self._files = {}
        self._seen = set()
        self._details = deque(maxlen=self.DETAIL_LIMIT)

    def poll(self):
        # AISBench writes into a timestamped run directory below the work dir.
        directories = sorted(
            path
            for path in self.output.rglob(self.model_abbr)
            if path.is_dir() and path.parent.name == "predictions"
        )
        for directory in directories:
            for path in sorted(directory.glob("*.jsonl")):
                if path.is_symlink() or not path.is_file():
                    continue
                self._read(path)
        totals = {
            "hits": 0,
            "aborted": 0,
            "max_out_len_hits": 0,
            "wasted_chars": 0,
            "wasted_ms": 0,
            "wasted_ms_samples": 0,
        }
        for state in self._files.values():
            for key in totals:
                totals[key] += state[key]
        if not totals["wasted_ms_samples"]:
            # No record carried a duration; report absence instead of a fake zero.
            totals["wasted_ms"] = None
        else:
            totals["wasted_ms"] = round(totals["wasted_ms"], 1)
        return {
            "enabled": True,
            **totals,
            "details": list(self._details),
        }

    def _new_state(self):
        return {
            "offset": 0,
            "hits": 0,
            "aborted": 0,
            "max_out_len_hits": 0,
            "wasted_chars": 0,
            "wasted_ms": 0,
            "wasted_ms_samples": 0,
        }

    def _reset(self):
        """A rewritten predictions file invalidates offsets and dedupe state."""
        self._files = {}
        self._seen = set()
        self._details.clear()

    def _read(self, path):
        key = str(path)
        try:
            size = path.stat().st_size
        except OSError:
            return
        state = self._files.setdefault(key, self._new_state())
        offset = state["offset"]
        if size < offset:
            self._reset()
            state = self._files.setdefault(key, self._new_state())
            offset = 0
        if size == offset:
            return
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                raw = handle.read(size - offset)
        except OSError:
            return
        # Keep a trailing partial record for the next poll.
        cut = raw.rfind(b"\n")
        if cut < 0:
            return
        state["offset"] = offset + cut + 1
        for line in raw[: cut + 1].splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(row, dict):
                continue
            badcase = row.get("online_badcase")
            if not isinstance(badcase, dict):
                continue
            if row.get("data_abbr") != self.dataset_abbr:
                continue
            native_id = str(row.get("id"))
            sample_id = self.sample_ids.get(self.slice_map.get(native_id, native_id))
            if sample_id is None:
                continue
            if sample_id in self._seen:
                continue
            self._seen.add(sample_id)
            state["hits"] += 1
            if badcase.get("aborted") is True:
                state["aborted"] += 1
            if badcase.get("max_out_len_hit") is True:
                state["max_out_len_hits"] += 1
            state["wasted_chars"] += self._wasted_chars(badcase)
            wasted_ms = badcase.get("wasted_ms")
            if isinstance(wasted_ms, (int, float)) and not isinstance(wasted_ms, bool):
                state["wasted_ms"] += max(0, wasted_ms)
                state["wasted_ms_samples"] += 1
            self._details.append(self._detail(sample_id, native_id, badcase))

    @staticmethod
    def _wasted_chars(badcase):
        total = badcase.get("total_chars")
        detected = badcase.get("detected_at_chars")
        if (
            isinstance(total, int)
            and not isinstance(total, bool)
            and isinstance(detected, int)
            and not isinstance(detected, bool)
        ):
            return max(0, total - detected)
        repeat = badcase.get("repeat_chars")
        return repeat if isinstance(repeat, int) and not isinstance(repeat, bool) else 0

    def _detail(self, sample_id, native_id, badcase):
        detail = {"case_id": sample_id[:64]}
        if native_id != sample_id:
            detail["native_case_id"] = native_id[:64]
        for key in self.DETAIL_FIELDS:
            value = badcase.get(key)
            if key in {"aborted", "max_out_len_hit"}:
                if isinstance(value, bool):
                    detail[key] = value
            elif isinstance(value, bool):
                continue
            elif isinstance(value, int) or (key == "wasted_ms" and isinstance(value, float)):
                detail[key] = value
            elif isinstance(value, str):
                detail[key] = value[:64]
        return detail


def capture_tool_log(proc, log, credential, publish):
    """Drain combined tool output while publishing progress on a two-second cadence."""
    import selectors
    import time

    pending = b""
    key = credential.encode()
    due = time.monotonic()
    with proc.stdout as stream, selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            if now >= due:
                publish()
                due = now + 2
            if not selector.select(max(0, due - now)):
                if proc.poll() is not None:
                    break
                continue
            chunk = os.read(stream.fileno(), 65536)
            if not chunk:
                break
            data = pending + chunk
            pieces = data.split(key) if key else [data]
            if len(pieces) > 1:
                log.write(b"[REDACTED]".join(pieces[:-1]) + b"[REDACTED]")
            tail = pieces[-1]
            # Keep only a suffix which could complete the credential on the next read.
            i = tail.find(key[:1], max(0, len(tail) - len(key) + 1)) if key else -1
            while i >= 0 and not key.startswith(tail[i:]):
                i = tail.find(key[:1], i + 1)
            cut = len(tail) if i < 0 else i
            log.write(tail[:cut])
            log.flush()
            pending = tail[cut:]
        if pending:
            log.write(b"[REDACTED]")
        while proc.poll() is None:
            publish()
            time.sleep(2)


def execute(folder, spec):
    validate_spec(spec)
    private = folder
    if str(folder.parent) in {"/var/lib/autoeval/artifacts", os.getenv("AE_RETAINED_JOB_ROOT")}:
        private = Path("/tmp") / ("autoeval-private-" + folder.name)
    agent_config_path = None
    secret_path = private / "credential.json"
    key = json.loads(secret_path.read_text())["value"]
    try:
        if spec["kind"] == "planner_plan":
            if not package_available("autoeval-task-planner"):
                raise ValueError("Planner unavailable")
            from planning_calculation import calculate

            work = folder / "calculation"
            work.mkdir(exist_ok=True)
            return {
                "report": calculate(
                    spec["inputs"],
                    spec["curve"],
                    spec["resource"],
                    spec["history"],
                    str(work),
                    recommend=spec["inputs"].get("recommend", True),
                )
            }
        if spec["kind"] == "planner_probe":
            if not package_available("autoeval-task-planner"):
                raise ValueError("Planner unavailable")
            import urllib.request

            from autoeval_planner.probe import run_probe

            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            urllib.request.install_opener(urllib.request.build_opener(NoRedirect()))

            import time

            import autoeval_planner.probe as probe_module

            completed_levels = set()
            original_level = probe_module._run_level
            started = time.monotonic()
            progress_path = folder / "progress.json"

            def publish(stage, concurrency=None):
                value = {
                    "job_id": folder.name,
                    "stage": stage,
                    "current_concurrency": concurrency,
                    "completed_levels": len(completed_levels),
                    "total_levels": len(spec["options"]["concurrency_levels"]),
                    "observed_at": datetime.now(UTC).isoformat(),
                    "elapsed_sec": round(time.monotonic() - started, 3),
                }
                temporary = progress_path.with_suffix(".tmp")
                temporary.write_text(json.dumps(value))
                # Windows scanners can briefly hold the previous progress file.
                for attempt in range(5):
                    try:
                        temporary.replace(progress_path)
                        break
                    except PermissionError:
                        if attempt == 4:
                            raise
                        time.sleep(0.02)

            def observed_level(**kwargs):
                concurrency = kwargs["concurrency"]
                completed_levels.discard(concurrency)
                publish("probing", concurrency)
                result = original_level(**kwargs)
                completed_levels.add(concurrency)
                publish("level_completed", concurrency)
                return result

            probe_module._run_level = observed_level
            publish("preparing")
            # Retries disabled; budget includes a full non-stream fallback per level.
            try:
                profile = run_probe(
                    api_key=key, **spec["options"], retries=0, timeout=120, stream=True
                )
                publish("archiving")
                return {
                    "curve": profile.to_dict(),
                    "progress": json.loads(progress_path.read_text()),
                }
            finally:
                probe_module._run_level = original_level
        config = spec["compilation"]["config"]
        # Keep the public directory entry in the ephemeral job tree. The browser
        # opens the verified bind source for this entry when a mount is recorded.
        (folder / "output").mkdir(exist_ok=True)
        if config["subcommand"] in {"agentx", "llm_perf"} and config["params"].get("kind") in {"agentx", "inference"}:
            if not performance_adapter_available():
                raise ValueError("Performance adapter unavailable")
            _, reasons, _ = tool_available(spec)
            if reasons:
                raise ValueError("Tool unavailable: " + reasons[0])
            return performance_adapter.execute(config["params"], folder, key)
        if not package_available("autoeval-benchmark-adaptor"):
            raise ValueError("Adaptor unavailable")
        _, reasons, _ = tool_available(spec)
        if reasons:
            raise ValueError("Tool unavailable: " + reasons[0])
        config = json.loads(json.dumps(spec["compilation"]["config"]))
        config["params"]["api_key"] = key
        if spec.get("skip_aisbench_warmup"):
            executable = config["params"].get("python_executable") or sys.executable
            config["params"]["python_executable"] = aisbench_without_warmup(folder, executable)
        output = performance_adapter.job_output_dir(folder)
        output.mkdir(exist_ok=True)
        config["params"]["work_dir"] = str(output)
        config_path = private / "private-config.json"
        command = ["autoeval-adaptor", "--config", str(config_path)]
        if spec["compilation"]["adaptor_revision"] == DEEPSWE_ADAPTOR:
            command.append("--local")
        runtime = spec["compilation"].get("runtime_config", {})
        if set(runtime) - {"execution", "datasets_dir", "container_name"}:
            raise ValueError("Unsupported nested runtime settings")
        # The selected Docker container / SSH host is already the execution environment.
        # No nested container launch is inferred from compiler UI defaults.
        if runtime.get("datasets_dir") and not Path(runtime["datasets_dir"]).is_dir():
            raise ValueError("Dataset directory missing in execution environment")
        # Keep upstream/scorer source immutable. MMEngine must not serialize imported
        # Python modules as literal configuration values (e.g. copy=<module ...>).
        compatibility = folder / "config-compatibility"
        compatibility.mkdir(exist_ok=True)
        (compatibility / "sitecustomize.py").write_text(
            "import types\nfrom mmengine.config import Config\n"
            "_dump = Config.dump\n"
            "def _safe_dump(self, *args, **kwargs):\n"
            "    for name in list(self.keys()):\n"
            "        if isinstance(self[name], types.ModuleType): self.pop(name)\n"
            "    return _dump(self, *args, **kwargs)\n"
            "Config.dump = _safe_dump\n"
        )
        environment = dict(os.environ)
        contract = spec.get("case_contract")
        tool_root = config["params"]["ais_bench_root"]
        if config.get("subcommand") == "llm_accuracy" and contract:
            with (compatibility / "sitecustomize.py").open("a", encoding="utf-8") as stream:
                stream.write(
                    "from sample_dispatch import install, is_task_process\n"
                    f"if is_task_process({tool_root!r}, 'llm_accuracy'):\n"
                    "    from ais_bench.benchmark.openicl.icl_inferencer.icl_gen_inferencer "
                    "import GenInferencer\n"
                    f"    install(GenInferencer, {str(folder / 'sample-dispatch')!r}, {contract!r})\n"
                )
        if config.get("subcommand") == "harbor_agent":
            params = config["params"]
            if (
                params.get("agent_name") == "mini-swe-agent"
                and not params.get("agent_import_path")
                and params.get("dataset_abbr") == "harbor_deepswe-v1.1"
                and params.get("api_base")
            ):
                # Harbor also consumes the model name before constructing the installed agent.
                if params.get("model_names"):
                    params["model_names"] = [
                        f"openai/{name}" if name and "/" not in name else name
                        for name in params["model_names"]
                    ]
                environment["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
                params["agent_env"] = {
                    **(params.get("agent_env") or {}),
                    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                }
            kwargs = params.get("agent_kwargs") or {}
            if (
                spec["compilation"]["adaptor_revision"] == DEEPSWE_ADAPTOR
                and params.get("agent_name") == "mini-swe-agent"
                and not params.get("agent_import_path")
                and params.get("dataset_abbr") == "harbor_deepswe-v1.1"
                and kwargs.get("config") is not None
            ):
                inline = kwargs["config"]
                if not isinstance(inline, dict) or kwargs.get("config_file") is not None:
                    raise ValueError("Expected one inline MiniSweAgent configuration mapping")
                # MMEngine wraps inline mappings in ConfigDict, which Harbor's YAML
                # dumper cannot serialize. Harbor accepts the same JSON via config_file.
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=private, suffix=".json", delete=False
                ) as agent_config:
                    agent_config_path = Path(agent_config.name)
                    json.dump(inline, agent_config, ensure_ascii=False, allow_nan=False)
                # An absent key makes AISBench inject its default inline config.
                kwargs.update(config=None, config_file=str(agent_config_path))
            harbor_contract = spec.get("harbor_dispatch_contract")
            if harbor_contract:
                with (compatibility / "sitecustomize.py").open("a", encoding="utf-8") as stream:
                    stream.write(
                        "from sample_dispatch import install_harbor, is_task_process\n"
                        f"if is_task_process({tool_root!r}, 'harbor_agent'):\n"
                        "    from harbor.trial.trial import Trial\n"
                        f"    install_harbor(Trial, {str(folder / 'sample-dispatch')!r}, "
                        f"{harbor_contract['aliases']!r})\n"
                    )
            scope_harbor_compose(folder, environment)
        from urllib.parse import urlsplit

        endpoint = config["params"].get("url") or config["params"].get("api_base") or ""
        if endpoint.startswith("http://"):
            hostname = urlsplit(endpoint).hostname
            import ipaddress

            if not hostname or not ipaddress.ip_address(hostname).is_private:
                raise ValueError("Plain HTTP is limited to the private budget proxy")
            bypass = ",".join(filter(None, [environment.get("NO_PROXY", ""), hostname]))
            environment["NO_PROXY"] = environment["no_proxy"] = bypass
            if config.get("subcommand") == "harbor_agent":
                agent_env = config["params"].setdefault("agent_env", {})
                agent_env["NO_PROXY"] = agent_env["no_proxy"] = bypass
        with config_path.open("w", encoding="utf-8") as stream:
            config_path.chmod(0o600)
            json.dump(config, stream)
        environment["PYTHONPATH"] = (
            os.pathsep.join(
                [str(compatibility), str(Path(__file__).parent), environment.get("PYTHONPATH", "")]
            )
        )
        generation_kwargs = config["params"].get("generation_kwargs")
        observer = (
            OnlineBadcaseObserver(output, contract)
            if config.get("subcommand") == "llm_accuracy"
            and isinstance(generation_kwargs, dict)
            and generation_kwargs.get("online_badcase")
            and contract
            else None
        )
        progress = {
            "job_id": folder.name,
            "stage": "tool_running",
            "observed_at": datetime.now(UTC).isoformat(),
        }
        if observer is not None:
            progress["online_badcase"] = observer.poll()
        (folder / "progress.json").write_text(json.dumps(progress))
        import time

        from native_predictions import collect, selected

        start = datetime.now(UTC).timestamp()
        with (folder / "tool.log").open("wb") as log:
            retained = private != folder
            proc = subprocess.Popen(
                command, stdout=subprocess.PIPE if retained else log,
                stderr=subprocess.STDOUT, env=environment,
            )

            def publish(final=False):
                value = dict(progress, observed_at=datetime.now(UTC).isoformat())
                if observer is not None:
                    try:
                        value["online_badcase"] = observer.poll()
                    except (OSError, ValueError, UnicodeError):
                        value["online_badcase"] = {
                            "enabled": True,
                            "collection_error": "online_badcase_observation_failed",
                        }
                if contract:
                    try:
                        found = selected(collect(output, contract), contract)
                        value.update(
                            finish_count=len(found),
                            total_count=len(contract["case_ids"]),
                            source="aisbench_native_predictions",
                            process_id=proc.pid,
                            start_time=start,
                            snapshot_kind="final" if final else "live",
                        )
                        if final:
                            value["tool_exit_code"] = proc.returncode
                    except (OSError, ValueError, UnicodeError):
                        value["collection_error"] = "native_prediction_observation_failed"
                temporary = folder / "progress.tmp"
                temporary.write_text(json.dumps(value))
                temporary.replace(folder / "progress.json")

            if retained:
                capture_tool_log(proc, log, key, publish)
            else:
                while proc.poll() is None:
                    publish()
                    time.sleep(2)
            completed = subprocess.CompletedProcess(command, proc.returncode)
            publish(final=True)
        with (folder / "tool.log").open("rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - 12000))
            diagnostic = stream.read(12000).decode("utf-8", errors="replace")
        if key:
            diagnostic = diagnostic.replace(key, "[REDACTED]")
        result, size = read_unified_result(output, key)
        restore_accuracy_indices(result, contract)
        if config.get("subcommand") == "harbor_agent":
            attach_harbor_evidence(output, result, max(0, 12 * 1024 * 1024 - size), key)
        native_files = collect(output, contract) if contract else []
        if completed.returncode:
            result_diagnostic = diagnostic
        elif contract and contract["case_ids"] and not result.get("cases") and not native_files:
            result_diagnostic = (
                "AISBench exited successfully but produced no unified cases "
                "or native prediction files for the frozen selection."
            )
        else:
            result_diagnostic = None
        return {
            "unified_result": result,
            "job_outputs": job_outputs(folder, key),
            "native_files": native_files,
            "case_contract": contract,
            "tool_exit_code": completed.returncode,
            "diagnostic": result_diagnostic,
        }
    except Exception:
        # A tool can leave completed trials without producing a valid unified result.
        if outputs := job_outputs(folder, key):
            with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as stream:
                json.dump({"job_outputs": outputs}, stream)
            Path(stream.name).replace(folder / "result.json")
        raise
    finally:
        if agent_config_path is not None:
            agent_config_path.unlink(missing_ok=True)
        secret_path.unlink(missing_ok=True)
        (private / "private-config.json").unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["preflight"]:
        raw = sys.stdin.read()
        print(json.dumps(preflight(json.loads(raw) if raw.strip() else None)))
