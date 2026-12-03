"""Simultaneous preflights on a loopback SSH host backed by disposable Linux containers."""

import asyncio
import os
import subprocess
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from debug_ssh_fixture import docker_ssh_fixture

from autoeval.planning import output_mount, planning_worker
from autoeval.planning.planning_transport import IsolatedPlanningContainer


@pytest.mark.skipif(not os.getenv("AE_WORKSPACE_TEST_IMAGE"), reason="Requires local Linux Docker")
async def test_simultaneous_ssh_preflight_containers_have_separate_owners(monkeypatch):
    def docker(*args):
        return subprocess.check_output(["docker", *args], text=True).strip()

    image = docker("image", "inspect", "--format", "{{.Id}}", os.environ["AE_WORKSPACE_TEST_IMAGE"])
    volume = "preflight-host-" + uuid.uuid4().hex
    jobs = [uuid.uuid4(), uuid.uuid4()]
    owners = [str(uuid.uuid5(job, "DeepSWE")) for job in jobs]
    names = ["autoeval-task-" + owner for owner in owners]
    template = {"family": "aisbench", "image_id": image}
    resource = str(uuid.uuid4())
    item = {
        "dataset": "DeepSWE",
        "task_id": "DeepSWE",
        "assigned_resource_id": resource,
        "execution_template": template,
    }
    docker("volume", "create", volume)
    try:
        # Mount only this test's volume at its Docker daemon path so sibling
        # containers can bind the real per-owner directories at the same path.
        root = docker("volume", "inspect", "--format", "{{.Mountpoint}}", volume)
        monkeypatch.setattr(output_mount, "ROOT", root)
        commands = {}
        for owner, name in zip(owners, names, strict=True):
            path = output_mount.probe_output_path(owner)
            for action in ("prepare", "remove-probe"):
                original = output_mount.host_command(path, action)
                script = original[2].replace(
                    'ROOT = "/data/autoeval/outputs"', "ROOT = " + repr(root)
                )
                commands[tuple(original)] = [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--mount",
                    f"type=volume,src={volume},dst={root}",
                    "--entrypoint",
                    "python3",
                    image,
                    "-c",
                    script,
                    *original[3:],
                ]
            create = [
                "docker",
                "create",
                "--name",
                name,
                "--label",
                "autoeval.dataset_execution=" + owner,
                "--workdir",
                "/tmp",
                "--mount",
                f"type=bind,src={path},dst={path}",
                "--env",
                "AE_JOB_OUTPUT_DIR=" + path,
                "--user",
                "0:0",
                "--env",
                "HOME=/tmp",
                "--entrypoint",
                "python3",
                image,
                "-c",
                "import time; time.sleep(10**8)",
            ]
            commands[tuple(create)] = create
        inspect = ["docker", "image", "inspect", "--format", "{{.Id}}", image]
        commands[tuple(inspect)] = inspect

        def fixture_command(args):
            if tuple(args) in commands:
                return commands[tuple(args)]
            # Resolve the container by the tag we assigned, then allow only operations
            # addressed to that exact ID. Docker generates the ID at runtime.
            ids = {
                docker("ps", "-aq", "--no-trunc", "--filter", "name=^/" + name + "$")
                for name in names
            }
            ids.discard("")
            if (
                args[:2] in (["docker", "inspect"], ["docker", "start"])
                and args[2:]
                and args[2] in ids
                or args[:3] == ["docker", "rm", "-fv"]
                and args[3] in ids
                or args[:2] == ["docker", "exec"]
                and args[2] in ids
                or len(args) == 6
                and args[:5] == ["docker", "ps", "-aq", "--no-trunc", "--filter"]
                and args[5].startswith("id=")
                and len(args[5]) == 67
            ):
                return args
            return None

        barrier = asyncio.Barrier(2)
        marker = "import pathlib,sys; p=pathlib.Path('/tmp/fixture-owner'); p.open('x').write(sys.argv[1]); print(p.read_text())"

        async def fixed_check(adapter, checks):
            async with asyncio.timeout(30):
                await barrier.wait()
            raw = await asyncio.to_thread(
                adapter.command,
                ["exec", adapter.container_id, "python3", "-c", marker, adapter.owner],
            )
            assert raw.decode().strip() == adapter.owner
            return {"execution_ready": True, "dataset_checks": []}

        with docker_ssh_fixture(set(names), fixture_command=fixture_command) as connection:

            async def transport(_session, _settings, _resource, owner, frozen):
                return IsolatedPlanningContainer(connection, owner, frozen)

            monkeypatch.setattr(planning_worker, "isolated_transport", transport)
            monkeypatch.setattr(planning_worker, "execution_template", lambda *_: template)
            monkeypatch.setattr(IsolatedPlanningContainer, "preflight", fixed_check)
            results = await asyncio.gather(
                *(
                    planning_worker.preflight_isolated_task(
                        MagicMock(), None, job, item, {}, AsyncMock()
                    )
                    for job in jobs
                ),
                return_exceptions=True,
            )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        evidence = [result["preflight_evidence"] for result in results]
        assert {e["source_job_id"] for e in evidence} == {str(j) for j in jobs}
        assert len({e["container_id"] for e in evidence}) == 2
        assert not any(docker("ps", "-aq", "--filter", "name=^/" + n + "$") for n in names)
        assert not docker(
            "run",
            "--rm",
            "--network",
            "none",
            "--mount",
            f"type=volume,src={volume},dst=/fixture",
            image,
            "ls",
            "-A",
            "/fixture",
        )
    finally:
        for name in names:
            if docker("ps", "-aq", "--filter", "name=^/" + name + "$"):
                docker("rm", "-fv", name)
        docker("volume", "rm", volume)
