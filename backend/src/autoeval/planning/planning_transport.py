"""Controlled executor extension; legacy diagnostic transports keep their contract."""

import ast
import asyncio
import base64
import errno
import hashlib
import importlib.metadata
import json
import shlex
import stat
import uuid
from pathlib import Path, PurePosixPath

from autoeval.planning import output_mount
from autoeval.planning.debug_storage import ROOT as ARTIFACT_ROOT
from autoeval.planning.debug_storage import storage_preflight, verify_store
from autoeval.resources import ResourceBinding
from autoeval.resources.docker_executor import DockerExecutor
from autoeval.resources.models import SSHResourceBinding
from autoeval.resources.node_inventory import planning_config, shared_node
from autoeval.resources.ssh_executor import DockerBindSourceMissing, SSHExecutor
from autoeval.resources.ssh_resources import connection_for
from autoeval_runtime.planning_runtime import blocking_detail, validate_spec

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
RUNTIME = PACKAGE_ROOT.parent / "autoeval_runtime" / "planning_runtime.py"


def runtime_files():
    """Ship exact calculation and validation source without importing the API in containers."""
    source = (PACKAGE_ROOT / "catalog" / "standard_compilation.py").read_text(encoding="utf-8")
    names = {"COMMON", "ACCURACY", "AGENT", "digest", "leaves", "validate_config", "reject_secrets"}
    pieces = []
    for node in ast.parse(source).body:
        name = getattr(node, "name", None)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        if name in names:
            pieces.append(ast.get_source_segment(source, node))
    contract = "import hashlib\nimport json\n" + "\n\n".join(pieces)
    engine = (
        Path(__file__)
        .with_name("planning_engine.py")
        .read_text(encoding="utf-8")
        .replace("from autoeval.catalog.standard_inputs import", "from planning_contract import")
    )
    return {
        "planning_runtime.py": RUNTIME.read_bytes(),
        "debug_files.py": RUNTIME.with_name("debug_files.py").read_bytes(),
        "performance_model.py": RUNTIME.with_name("performance_model.py").read_bytes(),
        "performance_adapter.py": RUNTIME.with_name("performance_adapter.py").read_bytes(),
        "planner-package.json": (
            RUNTIME.parents[2] / "tool-locks" / "planner-package.json"
        ).read_bytes(),
        "planning_calculation.py": engine.encode(),
        "planning_contract.py": contract.encode(),
        "native_predictions.py": RUNTIME.with_name("native_predictions.py").read_bytes(),
        "aisbench_native.py": RUNTIME.with_name("aisbench_native.py").read_bytes(),
        "sample_dispatch.py": RUNTIME.with_name("sample_dispatch.py").read_bytes(),
    }


async def read_container_progress(adapter, job):
    key = str(uuid.UUID(job.submission_key))
    if isinstance(adapter, PlanningRemoteContainer):
        root = await adapter.job_root(key)
    else:
        root = ARTIFACT_ROOT if getattr(adapter, "debug_storage", None) else "/work/autoeval-jobs"
    script = "import pathlib,sys,json;p=pathlib.Path(sys.argv[1]);assert not p.is_symlink();print(p.read_text() if p.is_file() else '{}')"
    raw = await asyncio.to_thread(
        adapter.command,
        [
            "exec",
            adapter.container_id,
            "python3",
            "-c",
            script,
            root + "/" + key + "/progress.json",
        ],
    )
    value = json.loads(raw)
    if value.get("stage") == "tool_running" and not value.get("source"):
        script = """import json, os, sys
from pathlib import Path
from datetime import datetime, timezone

root = Path(sys.argv[1])
spec = json.loads((root / 'spec.json').read_text())
if spec.get('compilation', {}).get('config', {}).get('subcommand') != 'harbor_agent':
    print((root / 'progress.json').read_text())
    raise SystemExit(0)

contract = spec.get('harbor_dispatch_contract') or {}
expected = set(contract.get('case_ids', []))
aliases = contract.get('aliases', {})
done = set()
output = Path(os.environ.get('AE_JOB_OUTPUT_DIR', root / 'output'))
for path in output.rglob('result.json'):
    if path.is_symlink() or not path.resolve().is_relative_to(output.resolve()):
        continue
    try:
        if not path.is_file() or path.stat().st_size > 2097152:
            continue
        result = json.loads(path.read_bytes())
    except (ValueError, OSError):
        continue
    if not isinstance(result, dict) or not result.get('finished_at'):
        continue
    if 'agent_execution' not in result or 'verifier_result' not in result:
        continue
    name = result.get('task_name')
    if not isinstance(name, str) or not name:
        continue
    case_id = aliases.get(name, name)
    if not expected or case_id in expected:
        done.add(case_id)

print(json.dumps({
    'job_id': root.name, 'source': 'harbor_result_files',
    'finish_count': len(done), 'total_count': len(expected) or None,
    'finished_case_ids': sorted(done),
    'observed_at': datetime.now(timezone.utc).isoformat(), 'snapshot_kind': 'live',
}))
"""
        extra = await asyncio.to_thread(
            adapter.command,
            ["exec", adapter.container_id, "python3", "-c", script, root + "/" + key],
        )
        value = json.loads(extra)
    if value and value.get("job_id") != key:
        raise ValueError("Progress belongs to another job")
    return value


class ArtifactExecutor(DockerExecutor):
    debug_storage = None

    async def submit(self, spec, submission_key):
        if self.debug_storage:
            await asyncio.to_thread(verify_store, self, self.debug_storage)
        return await super().submit(spec, submission_key)


class PlanningRemoteContainer(ArtifactExecutor):
    """Docker lifecycle runs over pinned SSH; no host Planner execution or SFTP ambiguity."""

    def __init__(self, connection, container_id, image_id, runtime_root=None):
        super().__init__("docker", container_id, image_id)
        self.control = SSHExecutor(connection)
        self.files = {"job_runtime.py": self.runtime.read_bytes(), **runtime_files()}
        from autoeval_runtime.planning_runtime import PLANNER_REVISION, installed_revision

        if installed_revision("autoeval-task-planner") == PLANNER_REVISION:
            distribution = importlib.metadata.distribution("autoeval-task-planner")
            for item in distribution.files:
                name = str(item).replace("\\", "/")
                if ".." in Path(name).parts or "__pycache__" in name or name.endswith(".pyc"):
                    continue
                if name.startswith("autoeval_planner/") or ".dist-info/" in name:
                    self.files["deps/" + name] = distribution.locate_file(item).read_bytes()
        sha = hashlib.sha256(b"".join(self.files[k] for k in sorted(self.files))).hexdigest()
        root = runtime_root or "/tmp/autoeval-planning-runtime"
        path = PurePosixPath(root)
        if not path.is_absolute() or ".." in path.parts or str(path) == "/":
            raise ValueError("Planning runtime root must be an absolute directory")
        self.remote_dir = str(path / sha)

    def container_environment(self, job_root):
        return [
            "env",
            "AE_JOB_ROOT=" + job_root,
            "sh",
            "-c",
            'export PYTHONPATH="$1${PYTHONPATH:+:$PYTHONPATH}"; shift; exec "$@"',
            "autoeval-runtime",
            self.remote_dir + "/deps",
        ]

    def command(self, arguments, payload=None):
        with self.control.connect() as client:
            if arguments[0] == "exec":
                index = arguments.index(self.container_id) + 1
                if arguments[index] == "python":
                    arguments = [*arguments[:index], "python3", *arguments[index + 1 :]]
                arguments = [
                    *arguments[:index],
                    *self.container_environment(self.remote_dir + "/jobs"),
                    *arguments[index:],
                ]
            if arguments[-1] == "preflight" and payload and any(
                t.get("accuracy_mounts") or t.get("harbor_revision") or t.get("compilation", {}).get("config", {}).get("subcommand") in {"agentx", "llm_perf"}
                for t in (json.loads(payload) or [])
            ):
                return self.control.command(client, ["docker", *arguments], payload, timeout=300)
            return self.control.command(client, ["docker", *arguments], payload)

    async def validate(self, spec):
        if spec.get("kind") != "framework_smoke":
            validate_spec(spec)
        raw = await asyncio.to_thread(self.command, ["inspect", self.container_id])
        row = json.loads(raw)[0]
        if (
            row["Id"] != self.container_id
            or row["Image"] != self.image_id
            or not row["State"]["Running"]
        ):
            raise ValueError("Pinned planning container changed or stopped")

    async def install_runtime(self):
        script = "import pathlib,sys,json,base64,hashlib; root=pathlib.Path(sys.argv[1]); files=json.load(sys.stdin); root.mkdir(parents=True,exist_ok=True);\nfor name,encoded in files.items():\n p=root/name; assert p.resolve().is_relative_to(root.resolve()) and not p.is_symlink(); data=base64.b64decode(encoded); p.parent.mkdir(parents=True,exist_ok=True); assert not p.exists() or p.read_bytes()==data; p.write_bytes(data); p.chmod(0o600)\nprint(json.dumps({name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in files}))"
        payload = json.dumps(
            {k: base64.b64encode(v).decode() for k, v in self.files.items()}
        ).encode()
        actual = json.loads(
            await asyncio.to_thread(
                self.command,
                ["exec", "-i", self.container_id, "python3", "-c", script, self.remote_dir],
                payload,
            )
        )
        if actual != {k: hashlib.sha256(v).hexdigest() for k, v in self.files.items()}:
            raise ValueError("Runtime readback mismatch")

    async def job_root(self, submission_key):
        if root := getattr(self, "retained_root", None):
            return root
        if getattr(self, "debug_storage", None):
            return ARTIFACT_ROOT
        key = str(uuid.UUID(submission_key))
        runtime_root = str(PurePosixPath(self.remote_dir).parent)
        script = """import json, pathlib, re, sys
root = pathlib.Path(sys.argv[1])
found = []
if root.is_dir():
    for bucket in root.iterdir():
        if not re.fullmatch(r'[a-f0-9]{64}', bucket.name) or bucket.is_symlink():
            continue
        jobs = bucket / 'jobs'
        job = jobs / sys.argv[2]
        if jobs.is_symlink() or job.is_symlink():
            raise ValueError('Unsafe job path')
        if job.is_dir():
            found.append(str(jobs))
print(json.dumps(found))
"""
        raw = await asyncio.to_thread(
            self.command,
            ["exec", self.container_id, "python3", "-c", script, runtime_root, key],
        )
        found = json.loads(raw)
        if len(found) > 1:
            raise ValueError("Job exists in multiple pinned runtime versions")
        return found[0] if found else self.remote_dir + "/jobs"

    async def _invoke(self, action, key, payload=None):
        key = str(uuid.UUID(key))
        await self.validate({"kind": "framework_smoke", "duration_seconds": 0})
        if action in {"cancel", "cleanup"}:
            await self.install_runtime()
        root = await self.job_root(key)
        raw = await asyncio.to_thread(
            self.command,
            [
                "exec",
                "-i",
                self.container_id,
                "env",
                f"AE_JOB_ROOT={root}",
                "python3",
                self.remote_dir + "/job_runtime.py",
                action,
                key,
            ],
            json.dumps(payload).encode() if payload is not None else None,
        )
        return json.loads(raw)

    async def progress(self, job):
        return await read_container_progress(self, job)

    async def collect_log(self, job):
        """Read the owned job's bounded log tail through host SFTP."""
        import uuid

        key = str(uuid.UUID(job.submission_key))
        root = await self.job_root(key)
        script = """
import json
import pathlib
import sys
p = pathlib.Path(sys.argv[1])
assert not p.is_symlink()
p = p if p.is_file() else p.with_name('output.log')
assert not p.is_symlink()
limit = 2 * 1024 * 1024
raw = b''
size = 0
if p.is_file():
    with p.open('rb') as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - limit))
        raw = stream.read(limit)
print(json.dumps({'content': raw.decode('utf-8', errors='replace'), 'truncated': size > limit}))
"""
        return await self._read_staged_json(
            key,
            ["docker", "exec", self.container_id, "python3", "-c", script,
             root + "/" + key + "/tool.log"],
        )

    async def collect(self, job):
        """Stage large results in a host file before transfer instead of capped stdout."""
        key = str(uuid.UUID(job.submission_key))
        root = await self.job_root(key)
        return await self._read_staged_json(
            key,
            ["docker", "exec", self.container_id, *self.container_environment(root),
             "python3", self.remote_dir + "/job_runtime.py", "collect", key],
        )

    async def performance_result(self, job, kind):
        key = str(uuid.UUID(job.submission_key))
        root = await self.job_root(key)
        output = getattr(self, "host_output_path", None) or f"{root}/{key}/output"
        parsed = await self._read_staged_json(key, [
            "docker", "exec", self.container_id, "python3", self.remote_dir + "/performance_adapter.py", output, kind
        ])
        return output, parsed

    def copy_performance_file(self, output, name, destination):
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or "performances" not in relative.parts:
            raise ValueError("Invalid performance evidence path")
        # Verify the resolved path in the container before streaming the file over SSH.
        script = (
            "import pathlib,sys,shutil; root=pathlib.Path(sys.argv[1]).resolve(); "
            "p=(root/sys.argv[2]).resolve(strict=True); "
            "sys.exit(1) if not p.is_relative_to(root) or not p.is_file() else None; "
            "shutil.copyfileobj(p.open('rb'),sys.stdout.buffer)"
        )
        args = ["docker", "exec", self.container_id, "python3", "-c", script, output, name]
        with self.control.connect() as client:
            _, source, _ = client.exec_command(shlex.join(args))
            while chunk := source.read(1024 * 1024):
                destination.write(chunk)
            if source.channel.recv_exit_status() != 0:
                raise OSError("SSH performance artifact read failed")

    async def _read_staged_json(self, key, arguments):
        import uuid

        path = f"/tmp/autoeval-collect-{key}-{uuid.uuid4().hex}.json"
        command = "umask 077; set -C; " + shlex.join(arguments) + " > " + shlex.quote(path)
        limit = 16 * 1024 * 1024

        def read():
            with self.control.connect() as client:
                try:
                    self.control.command(client, ["sh", "-c", command])
                    with client.open_sftp() as sftp:
                        entry = sftp.lstat(path)
                        if not stat.S_ISREG(entry.st_mode):
                            raise ValueError("Result must be a regular file")
                        if entry.st_size > limit:
                            raise ValueError("Result too large")
                        with sftp.open(path, "rb") as stream:
                            raw = stream.read(limit + 1)
                    if len(raw) > limit:
                        raise ValueError("Result too large")
                    return json.loads(raw)
                finally:
                    try:
                        with client.open_sftp() as sftp:
                            sftp.remove(path)
                    except OSError:
                        pass

        return await asyncio.to_thread(read)

    async def preflight(self, tasks=None, *, retained_storage=True):
        await self.validate({"kind": "framework_smoke", "duration_seconds": 0})
        await self.install_runtime()
        snapshot = json.loads(
            await asyncio.to_thread(
                self.command,
                [
                    "exec",
                    "-i",
                    self.container_id,
                    "python3",
                    self.remote_dir + "/planning_runtime.py",
                    "preflight",
                ],
                json.dumps(tasks if tasks is not None else []).encode(),
            )
        )
        snapshot["planning_container"] = [self.container_id, self.image_id]
        return await storage_preflight(self, snapshot) if tasks and retained_storage else snapshot


class PlanningDocker(ArtifactExecutor):
    async def job_root(self, submission_key):
        return ARTIFACT_ROOT if self.debug_storage else "/work/autoeval-jobs"

    def __init__(self, executable, container_id, image_id):
        super().__init__(executable, container_id, image_id)
        self.remote_dir = (
            "/work/autoeval-runtime/"
            + hashlib.sha256(self.runtime.read_bytes() + RUNTIME.read_bytes()).hexdigest()
        )

    def command(self, arguments, payload=None):
        import subprocess

        if self.debug_storage and arguments[0] == "exec":
            index = arguments.index(self.container_id) + 1
            arguments = [
                *arguments[:index],
                "env",
                f"AE_JOB_ROOT={ARTIFACT_ROOT}",
                *arguments[index:],
            ]
        # Structured results are bounded independently from the diagnostic transport.
        result = subprocess.run(
            [self.executable, *arguments],
            input=payload,
            capture_output=True,
            timeout=30,
            check=True,
        )
        if len(result.stdout) > 16 * 1024 * 1024:
            raise ValueError("Controlled response too large")
        return result.stdout

    async def validate(self, spec):
        if spec.get("kind") != "framework_smoke":
            validate_spec(spec)
        await super().validate({"kind": "framework_smoke", "duration_seconds": 0})

    async def install_runtime(self):
        await super().install_runtime()
        for name, data in runtime_files().items():
            await asyncio.to_thread(
                self.command,
                [
                    "exec",
                    "-i",
                    self.container_id,
                    "python",
                    "-c",
                    "import pathlib,sys;p=pathlib.Path(sys.argv[1]);p.write_bytes(sys.stdin.buffer.read());p.chmod(0o600)",
                    self.remote_dir + "/" + name,
                ],
                data,
            )

    async def progress(self, job):
        return await read_container_progress(self, job)

    async def preflight(self, tasks=None):
        await self.validate({"kind": "framework_smoke", "duration_seconds": 0})
        await self.install_runtime()
        snapshot = json.loads(
            await asyncio.to_thread(
                self.command,
                [
                    "exec",
                    "-i",
                    self.container_id,
                    "python",
                    self.remote_dir + "/planning_runtime.py",
                    "preflight",
                ],
                json.dumps(tasks if tasks is not None else []).encode(),
            )
        )
        snapshot["planning_container"] = [self.container_id, self.image_id]
        return await storage_preflight(self, snapshot) if tasks else snapshot


class PlanningSSH(SSHExecutor):
    def __init__(self, connection):
        super().__init__(connection)
        self.sources = (self.runtime, RUNTIME, RUNTIME.with_name("performance_adapter.py"), RUNTIME.with_name("performance_model.py"))
        combined = hashlib.sha256(b"".join(p.read_bytes() for p in self.sources)).hexdigest()
        self.remote_runtime = f"{self.root}/runtime/{combined}/job_runtime.py"

    def prepare(self, client):
        # Parent installs the legacy runtime with checksum validation in its own namespace.
        controlled = self.remote_runtime
        self.remote_runtime = f"{self.root}/runtime/{self.digest}.py"
        try:
            super().prepare(client)
        finally:
            self.remote_runtime = controlled
        folder = str(Path(controlled).parent).replace("\\", "/")
        self.command(
            client,
            [
                "python3",
                "-c",
                "import pathlib,sys; p=pathlib.Path(sys.argv[1]); assert not p.is_symlink(); p.mkdir(mode=0o700,exist_ok=True)",
                folder,
            ],
        )
        with client.open_sftp() as sftp:
            for source in self.sources:
                remote = folder + "/" + source.name
                try:
                    entry = sftp.lstat(remote)
                except FileNotFoundError:
                    with sftp.open(remote, "wx") as stream:
                        stream.write(source.read_bytes())
                    sftp.chmod(remote, 0o600)
                else:
                    if not stat.S_ISREG(entry.st_mode):
                        raise ValueError("Runtime must be a regular file")
                    with sftp.open(remote, "rb") as stream:
                        if stream.read(len(source.read_bytes()) + 1) != source.read_bytes():
                            raise ValueError("Controlled runtime checksum mismatch")

    async def validate(self, spec):
        validate_spec(spec)

    async def preflight(self, tasks=None):
        def check():
            with self.connect() as client:
                self.prepare(client)
                path = self.remote_runtime.rsplit("/", 1)[0] + "/planning_runtime.py"
                return json.loads(
                    self.command(
                        client,
                        ["python3", path, "preflight"],
                        json.dumps(tasks if tasks is not None else []).encode(),
                    )
                )

        return await asyncio.to_thread(check)

    async def collect(self, job):
        # General results can be larger than the 1 MB diagnostic result limit.
        def collect():
            with self.connect() as client:
                self.prepare(client)
                state = json.loads(
                    self.command(
                        client,
                        [
                            "env",
                            f"AE_JOB_ROOT={self.root}/jobs",
                            "python3",
                            self.remote_runtime,
                            "collect_dispatch",
                            job.submission_key,
                        ],
                    )
                )
                if state["state"] in {"succeeded", "failed", "cancelled"}:
                    path = f"{self.root}/jobs/{job.submission_key}/result.json"
                    with client.open_sftp() as sftp:
                        try:
                            entry = sftp.lstat(path)
                        except OSError as exc:
                            if exc.errno != errno.ENOENT or state["state"] == "succeeded":
                                raise
                            return state
                        if not stat.S_ISREG(entry.st_mode):
                            raise ValueError("Result must be a regular file")
                        with sftp.open(path, "rb") as stream:
                            raw = stream.read(16 * 1024 * 1024 + 1)
                        if len(raw) > 16 * 1024 * 1024:
                            raise ValueError("Result too large")
                        state["result"] = json.loads(raw)
                return state

        return await asyncio.to_thread(collect)


async def transport(session, settings, inputs):
    if inputs["resource_kind"] == "customer_ssh":
        row = await session.get(SSHResourceBinding, inputs["resource_id"])
        if row is None:
            raise ValueError("SSH binding missing")
        bindings = planning_config(settings)
        binding = bindings.get(str(row.id))
        if not binding:
            raise ValueError("Selected SSH resource has no pinned planning container")
        return PlanningRemoteContainer(
            connection_for(row, settings),
            binding["container_id"],
            binding["image_id"],
            binding.get("runtime_root"),
        )
    row = await session.get(ResourceBinding, inputs["resource_id"])
    if row is None:
        raise ValueError("Docker binding missing")
    return PlanningDocker(settings.docker_executable, row.container_id, row.image_id)


class NodeEnvironmentUnavailable(ValueError):
    """A per-dataset registration could not be materialized on the selected node."""


class HarborDaemonUnavailable(RuntimeError):
    def __init__(self, container_id):
        super().__init__("Harbor private Docker daemon is unavailable")
        self.container_id = container_id


class RecordedContainerMissing(ValueError):
    """Docker confirmed the recorded execution container no longer exists."""


class IsolatedPlanningContainer(PlanningRemoteContainer):
    """An execution container whose Docker identity is scoped to one subtask."""

    retained_root = None

    host_output_path = None
    output_probe = False

    def __init__(self, connection, owner, template):
        self.owner = str(__import__("uuid").UUID(str(owner)))
        self.template = template
        self.name = "autoeval-task-" + self.owner
        self.shared_workdir = (
            f"/var/tmp/autoeval-harbor-job-{self.owner}"
            if template.get("shared_trial_workdir") else None
        )
        super().__init__(connection, self.name, template["image_id"], self.shared_workdir)

    def _shared_workdir_command(self, client, action):
        # The SSH account also owns the private rootless daemon. Match its numeric
        # identity so mode-0700 trial directories remain accessible to both runners.
        script = """import os, pathlib, shutil, stat, sys
path = pathlib.Path(sys.argv[1])
if sys.argv[2] == 'ensure':
    path.mkdir(mode=0o700, exist_ok=True)
try:
    info = path.lstat()
except FileNotFoundError:
    if sys.argv[2] == 'remove':
        sys.exit(0)
    raise
if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
    raise ValueError('Unsafe Harbor trial directory')
if sys.argv[2] == 'remove':
    shutil.rmtree(path)
else:
    print(f'{os.getuid()}:{os.getgid()}')
"""
        return self.control.command(
            client, ["/usr/bin/python3", "-c", script, self.shared_workdir, action]
        ).decode().strip()

    def _find(self, client):
        raw = self.control.command(
            client, ["docker", "ps", "-aq", "--no-trunc", "--filter", "name=^/" + self.name + "$"]
        ).decode().splitlines()
        expected = getattr(self, "expected_container_id", None)
        if not raw:
            if expected and self.control.command(
                client, ["docker", "ps", "-aq", "--no-trunc", "--filter", "id=" + expected]
            ).strip():
                raise ValueError("Recorded task container has a different name")
            return None
        if len(raw) != 1:
            raise ValueError("Ambiguous task container")
        row = json.loads(self.control.command(client, ["docker", "inspect", raw[0]]))[0]
        if (
            (expected is not None and row["Id"] != expected)
            or row["Name"] != "/" + self.name
            or row["Image"] != self.image_id
            or (row["Config"]["Labels"] or {}).get("autoeval.dataset_execution") != self.owner
        ):
            raise NodeEnvironmentUnavailable("Task container ownership mismatch")
        return row

    def _ensure(self):
        with self.control.connect() as client:
            row = self._find(client)
            if row is None:
                if getattr(self, "expected_container_id", None):
                    raise ValueError("Previously recorded task container is missing")
                try:
                    image_id = self.control.command(
                        client, ["docker", "image", "inspect", "--format", "{{.Id}}", self.image_id]
                    ).decode().strip()
                except RuntimeError as exc:
                    raise NodeEnvironmentUnavailable("shared_image_unavailable") from exc
                if image_id != self.image_id:
                    raise NodeEnvironmentUnavailable("shared_image_unavailable")
                argv = [
                    "docker", "create", "--name", self.name,
                    "--label", "autoeval.dataset_execution=" + self.owner,
                    "--workdir", "/tmp",
                ]
                if self.host_output_path:
                    path = self.host_output_path
                    try:
                        identity = self.control.command(
                            client, output_mount.host_command(path, "prepare")
                        ).decode().strip()
                    except RuntimeError as exc:
                        raise NodeEnvironmentUnavailable("output_directory_unavailable") from exc
                    if identity in {"output_root_missing", "output_directory_not_writable",
                                    "output_directory_ownership_conflict"}:
                        raise NodeEnvironmentUnavailable(identity)
                    uid_gid = identity.split(":")
                    if len(uid_gid) != 2 or not all(i.isdecimal() for i in uid_gid):
                        raise NodeEnvironmentUnavailable("output_directory_unavailable")
                    argv += ["--mount", f"type=bind,src={path},dst={path}",
                             "--env", "AE_JOB_OUTPUT_DIR=" + path]
                    if not self.output_probe:
                        root = output_mount.workspace_root(path)
                        workspace = root + "/" + self.owner
                        argv += ["--env", "AE_RETAINED_JOB_ROOT=" + root,
                                 "--mount", f"type=bind,src={workspace},dst={workspace}"]
                    if self.template["family"] != "harbor" or self.template.get("rootless_docker_helper"):
                        argv += ["--user", identity, "--env", "HOME=/tmp"]
                for mount in self.template.get("readonly_mounts", []):
                    source, target = readonly_mount_paths(mount)
                    argv += ["--mount", f"type=bind,src={source},dst={target},readonly"]
                for key, value in self.template.get("environment", {}).items():
                    argv += ["--env", key + "=" + value]
                if self.template["family"] == "harbor":
                    argv += ["--env", "DOCKER_HOST=unix:///tmp/autoeval-docker.sock"]
                    if helper := self.template.get("host_docker_helper"):
                        gid = self.control.command(client, [helper, "ensure", self.owner]).decode().strip()
                        if not gid.isdecimal():
                            raise ValueError("Invalid host Docker socket group")
                        identity = self._shared_workdir_command(client, "ensure")
                        path = self.shared_workdir
                        argv += [
                            "--group-add", gid, "--user", identity, "--env", "HOME=/tmp",
                            "--env", f"AE_HOST_DOCKER_OWNER={self.owner}",
                            "--mount", f"type=bind,src={path},dst={path}",
                            "--mount", "type=bind,src=/var/run/docker.sock,dst=/tmp/autoeval-docker.sock,readonly",
                            "--entrypoint", "/bin/sh", self.image_id, "-c", "exec sleep infinity",
                        ]
                    elif helper := self.template.get("rootless_docker_helper"):
                        socket = self.control.command(
                            client, [helper, "ensure", self.owner]
                        ).decode().strip()
                        socket_path = PurePosixPath(socket)
                        if (
                            not socket_path.is_absolute()
                            or str(socket_path) != socket
                            or ".." in socket_path.parts
                            or "," in socket
                            or socket_path.parts[-2:] != (self.owner, "docker.sock")
                        ):
                            raise ValueError("Invalid Rootless Docker socket")
                        if self.template.get("shared_trial_workdir"):
                            identity = self._shared_workdir_command(client, "ensure")
                            path = self.shared_workdir
                            if not self.host_output_path:
                                argv += ["--user", identity, "--env", "HOME=/tmp"]
                            argv += ["--mount", f"type=bind,src={path},dst={path}"]
                        argv += [
                            "--mount", f"type=bind,src={socket},dst=/tmp/autoeval-docker.sock,readonly",
                            "--entrypoint", "/bin/sh", self.image_id, "-c", "exec sleep infinity",
                        ]
                    else:
                        argv += [self.image_id]
                else:
                    argv += ["--entrypoint", "python3", self.image_id, "-c", "import time; time.sleep(10**8)"]
                try:
                    self.control.command(client, argv)
                except DockerBindSourceMissing as exc:
                    raise NodeEnvironmentUnavailable("dataset_mount_unavailable") from exc
                row = self._find(client)
                if row is None:
                    raise RuntimeError("Task container creation could not be confirmed")
            if self.host_output_path and not output_mount.matches_mount(row, self.host_output_path):
                raise NodeEnvironmentUnavailable("output_mount_mismatch")
            if row["State"]["Status"] == "created":
                self.control.command(client, ["docker", "start", row["Id"]])
            elif not row["State"]["Running"]:
                raise ValueError("Task container stopped")
            self.container_id = row["Id"]
            self.expected_container_id = row["Id"]
            if self.host_output_path:
                script = ("import os, sys, tempfile; "
                          "f = tempfile.TemporaryFile(dir=sys.argv[1]); "
                          "f.write(b'output'); f.flush(); os.fsync(f.fileno()); "
                          "f.seek(0); assert f.read() == b'output'")
                try:
                    self.control.command(client, ["docker", "exec", row["Id"],
                                                  "python3", "-c", script, self.host_output_path])
                except RuntimeError as exc:
                    raise NodeEnvironmentUnavailable("output_directory_not_writable") from exc
            return row["Id"]

    async def ensure(self):
        container_id = await asyncio.to_thread(self._ensure)
        if self.template["family"] == "harbor":
            # Wait for the in-container daemon before handing the runner to Harbor.
            script = """
import subprocess
import time

deadline = time.monotonic() + 9
while time.monotonic() < deadline:
    try:
        probe = subprocess.run(
            ["docker", "--host", "unix:///tmp/autoeval-docker.sock", "info"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
        )
        if probe.returncode == 0:
            raise SystemExit(0)
    except subprocess.TimeoutExpired:
        pass
    time.sleep(0.25)
raise SystemExit(1)
"""
            try:
                await asyncio.to_thread(
                    self.command, ["exec", container_id, "python3", "-c", script]
                )
            except (OSError, RuntimeError) as exc:
                raise HarborDaemonUnavailable(container_id) from exc
        return container_id

    async def preflight(self, tasks=None):
        if tasks and (runtime := self.template.get("shared_image")):
            targets = [readonly_mount_paths(m)[1] for m in self.template["readonly_mounts"]]
            extra = {"accuracy_mounts": targets}
            if self.template["family"] == "harbor":
                extra = {"harbor_revision": runtime["harbor_revision"], "harbor_mounts": targets}
            tasks = [{**task, **extra} for task in tasks]
        result = await super().preflight(tasks, retained_storage=False)
        if self.template["family"] != "harbor" or not result["execution_ready"]:
            return result

        if self.template.get("host_docker_helper"):
            try:
                await asyncio.to_thread(
                    self.command, ["exec", self.container_id, "docker", "autoeval-check-host-images"]
                )
            except (OSError, RuntimeError):
                reason = "deepswe_host_images_unavailable"
                result["execution_ready"] = False
                result["blocking_reasons"] = [*result["blocking_reasons"], reason]
                detail = blocking_detail(reason, {"resource_id": self.owner})
                result.setdefault("blocking_details", []).append(dict(detail))
                for check in result["dataset_checks"]:
                    check["blocking_reasons"] = [*check["blocking_reasons"], reason]
                    check.setdefault("blocking_details", []).append(
                        blocking_detail(reason, {"dataset": check.get("dataset"),
                                                 "resource_id": self.owner})
                    )
            return result

        # A live daemon can still lack permission to extract a trial image layer.
        script = """
import io
import subprocess
import sys
import tarfile

archive = io.BytesIO()
with tarfile.open(fileobj=archive, mode="w") as tar:
    entry = tarfile.TarInfo("autoeval-probe")
    entry.size = 1
    tar.addfile(entry, io.BytesIO(b"1"))
docker = ["docker", "--host", "unix:///tmp/autoeval-docker.sock"]
tag = "autoeval-private-daemon-probe:" + sys.argv[1]
try:
    subprocess.run(
        docker + ["import", "-", tag], input=archive.getvalue(),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=8,
    )
finally:
    subprocess.run(
        docker + ["image", "rm", tag],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
    )
"""
        try:
            await asyncio.to_thread(
                self.command, ["exec", self.container_id, "python3", "-c", script, self.owner]
            )
        except (OSError, RuntimeError):
            reason = "harbor_private_daemon_image_import_failed"
            result["execution_ready"] = False
            result["blocking_reasons"] = [*result["blocking_reasons"], reason]
            result.setdefault("blocking_details", []).append(
                blocking_detail(reason, {"resource_id": self.owner})
            )
            for check in result["dataset_checks"]:
                check["blocking_reasons"] = [*check["blocking_reasons"], reason]
                check.setdefault("blocking_details", []).append(
                    blocking_detail(reason, {"dataset": check.get("dataset"),
                                             "resource_id": self.owner})
                )
        return result

    async def validate(self, spec):
        row = await asyncio.to_thread(self._inspect_owned)
        if row is None and getattr(self, "expected_container_id", None):
            raise RecordedContainerMissing("Previously recorded task container is missing")
        if not row or not row["State"]["Running"]:
            raise ValueError("Owned task container is unavailable")
        if self.host_output_path and not output_mount.matches_mount(row, self.host_output_path):
            raise NodeEnvironmentUnavailable("output_mount_mismatch")
        self.container_id = row["Id"]
        if self.host_output_path:
            root = output_mount.workspace_root(self.host_output_path)
            if "AE_RETAINED_JOB_ROOT=" + root in row["Config"].get("Env", []):
                path = root + "/" + self.owner
                if not any(m["Type"] == "bind" and m["Source"] == path and
                           m["Destination"] == path and m["RW"] for m in row["Mounts"]) or any(
                           m["Destination"].startswith(path + "/") for m in row["Mounts"]):
                    raise NodeEnvironmentUnavailable("workspace_mount_mismatch")
                self.retained_root = root
        if spec.get("kind") != "framework_smoke":
            validate_spec(spec)

    async def lookup(self, submission_key):
        # Submission installs the runtime. Inspecting an existing job is read-only.
        from autoeval.infrastructure.contracts import JobObservation, JobRef

        job = JobRef(external_job_id=submission_key, submission_key=submission_key)
        result = await self._invoke("status", submission_key)
        return JobObservation(job=job, state=result["state"], reason=result.get("reason"))

    async def collect(self, job):
        await self.validate({"kind": "framework_smoke"})
        return await super().collect(job)

    async def collect_log(self, job):
        await self.validate({"kind": "framework_smoke"})
        return await super().collect_log(job)

    def _inspect_owned(self):
        with self.control.connect() as client:
            return self._find(client)

    def _remove(self):
        with self.control.connect() as client:
            row = self._find(client)
            if row:
                if self.host_output_path and not output_mount.matches_mount(row, self.host_output_path):
                    raise NodeEnvironmentUnavailable("output_mount_mismatch")
                self.control.command(client, ["docker", "rm", "-fv", row["Id"]])
            if self._find(client) is not None:
                return False
            helper = self.template.get("host_docker_helper") or self.template.get("rootless_docker_helper")
            if helper:
                self.control.command(client, [helper, "remove", self.owner])
                if self.template.get("shared_trial_workdir"):
                    self._shared_workdir_command(client, "remove")
            # A recovered worker can observe a removed container before the host
            # directory cleanup has finished. The host command checks ownership.
            if self.output_probe and self.host_output_path:
                self.control.command(client, output_mount.host_command(self.host_output_path, "remove-probe"))
            return True

    async def remove(self):
        return await asyncio.to_thread(self._remove)


def executor_templates(settings, resource_id):
    return planning_config(settings).get(str(resource_id), {}).get("executors", {})


def readonly_mount_paths(mount):
    if isinstance(mount, str):
        paths = mount, mount
    elif isinstance(mount, dict) and set(mount) == {"source", "target"}:
        paths = mount["source"], mount["target"]
    else:
        raise ValueError("Invalid read-only execution mount")
    for path in paths:
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or "," in path
            or str(PurePosixPath(path)) != path
            or ".." in PurePosixPath(path).parts
            or path in {"/", "//", "/run", "/var", "/var/run"}
            or path.endswith(".sock")
        ):
            raise ValueError("Invalid read-only execution mount")
    target = PurePosixPath(paths[1])
    writable = ("/tmp", "/var/lib/docker", "/var/lib/autoeval-private-docker")
    if any(target.is_relative_to(root) or PurePosixPath(root).is_relative_to(target)
           for root in writable):
        raise ValueError("Execution mount overlaps writable runner state")
    return paths


def shared_execution_entry(runtime, node, family, task):
    mounts = node["datasets"].get(task.get("dataset"))
    params = task["compilation"]["config"].get("params", {})
    if not isinstance(mounts, list) or not mounts:
        return None
    if any(PurePosixPath(runtime.tool_root).is_relative_to(readonly_mount_paths(m)[1]) for m in mounts):
        raise ValueError("Dataset mount shadows the image tool root")
    data_path = (task["compilation"].get("runtime_config", {}).get("datasets_dir")
                 if family == "aisbench" else params.get("path"))
    if not data_path or ".." in PurePosixPath(data_path).parts or not any(
        PurePosixPath(data_path).is_relative_to(readonly_mount_paths(mount)[1])
        or PurePosixPath(readonly_mount_paths(mount)[1]).is_relative_to(data_path)
        for mount in mounts
    ):
        return None
    revision = runtime.harbor_revision if family == "harbor" else runtime.aisbench_revision
    return {
        **(node.get("harbor", {}) if family == "harbor" else {}),
        "image_id": runtime.image_id, "revision": revision, "readonly_mounts": mounts,
    }


def family_execution_entry(entries, family, revision):
    """Prefer the exact revision, then the family default, then any family template."""
    entry = entries.get(f"{family}@{revision}")
    if entry is None:
        entry = entries.get(family)
    if entry is None:
        entry = next(
            (
                value
                for key, value in entries.items()
                if isinstance(key, str) and key.split("@", 1)[0] == family and isinstance(value, dict)
            ),
            None,
        )
    return entry


def execution_template(settings, resource_id, task):
    import re

    from autoeval.evaluation.tool_dispatch import tool_for

    family = tool_for(task).name
    config = planning_config(settings)
    frozen = task.get("execution_template")
    previous = (frozen or {}).get("shared_image")

    def matches_previous(inventory):
        # The compilation already pins the adaptor, including for pre-registration snapshots.
        image = inventory.get("aisbench_runtime") or {}
        return {k: v for k, v in image.items() if k != "adaptor_revision"} == previous

    if previous and not matches_previous(config):
        config = config.get("retained_aisbench", {}).get(previous["version"], {})
        if not matches_previous(config):
            return None
    node = config.get(str(resource_id), {})
    entries = node.get("executors", {})
    revision = task["tool"]["revision"]
    runtime = None
    # Persisted legacy tasks must still resolve against their original template.
    registration = shared_node(config, resource_id) if family in {"aisbench", "harbor"} else None
    if registration and (frozen is None or "shared_image" in frozen):
        runtime, node = registration
        entry = shared_execution_entry(runtime, node, family, task)
    else:
        entry = family_execution_entry(entries, family, revision)
    host_socket = (
        family == "harbor" and task.get("dataset") == "DeepSWE"
        and not registration and "deepswe_host_socket" in entries
        and (frozen is None or bool(frozen.get("host_docker_helper")))
    )
    if host_socket:
        entry = entries["deepswe_host_socket"]
    if not entry:
        return None
    if host_socket:
        helper = entry.get("host_docker_helper", "")
        if not re.fullmatch(r"/(?:[\w.-]+/)*[\w.-]+", helper) or ".." in PurePosixPath(helper).parts:
            raise ValueError("Invalid host Docker helper")
        if entry.get("rootless_docker_helper") or entry.get("private_docker"):
            raise ValueError("Conflicting Docker modes")
    elif family == "harbor" and entry.get("private_docker") is not True:
        return None
    image = entry.get("image_id", "")
    mounts = entry.get("readonly_mounts", [])
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("Invalid execution image")
    targets = [readonly_mount_paths(mount)[1] for mount in mounts]
    if family == "harbor" and entry.get("revision") == "eb8e0522b50c33e4d6a7bb6e5482f0de7e2f562c":
        protected = (
            "/benchmark", "/opt/autoeval-adaptor", "/opt/autoeval-harbor-093778bf",
            "/opt/venvs/harbor", "/opt/autoeval", "/opt/autoeval-r13/bin",
            "/acceptance/runtime", "/usr/local/bin",
        )
        if any(
            PurePosixPath(target).is_relative_to(root) or PurePosixPath(root).is_relative_to(target)
            for target in targets for root in protected
        ):
            raise ValueError("Execution mount shadows pinned runner code")
    if len(set(targets)) != len(targets):
        raise ValueError("Duplicate execution mount target")
    template = {
        "family": family, "revision": entry["revision"], "image_id": image,
        "readonly_mounts": mounts,
        "environment": {
            key: value for key, value in entry.get("environment", {}).items()
            if key in {"AE_VALIDATED_DATASETS", "AE_HARBOR_NETWORK_CAPACITY"}
        },
    }
    if host_socket:
        template.update(host_docker_helper=entry["host_docker_helper"], shared_trial_workdir=True)
        template["environment"].update(USER="autoeval", LOGNAME="autoeval", BFCL_PROJECT_ROOT="/tmp/autoeval-bfcl")
    if runtime:
        template["shared_image"] = runtime.model_dump(exclude={"adaptor_revision"})
    helper = entry.get("rootless_docker_helper")
    if helper is not None:
        if (
            family != "harbor"
            or not isinstance(helper, str)
            or not re.fullmatch(r"/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", helper)
            or any(part in {".", ".."} for part in helper.split("/"))
        ):
            raise ValueError("Invalid Rootless Docker helper path")
        template["rootless_docker_helper"] = helper
        if entry.get("shared_trial_workdir") is True:
            template["shared_trial_workdir"] = True
            # The shared workdir runs under a numeric UID without a passwd entry.
            template["environment"].update(
                USER="autoeval", LOGNAME="autoeval", BFCL_PROJECT_ROOT="/tmp/autoeval-bfcl"
            )
        if entry.get("offline_case_images") is True:
            template["offline_case_images"] = True
    return template


def select_execution_template(settings, candidates, supported, task):
    for candidate in candidates:
        resource_id = str(candidate)
        if supported is not None and resource_id not in supported:
            continue
        template = execution_template(settings, resource_id, task)
        if template is not None:
            return resource_id, template
    return None


async def isolated_transport(session, settings, resource_id, owner, template, *, container_id=None):
    row = await session.get(SSHResourceBinding, resource_id)
    if row is None:
        raise ValueError("SSH binding missing")
    adapter = IsolatedPlanningContainer(connection_for(row, settings), owner, template)
    adapter.expected_container_id = container_id
    return adapter
