from types import SimpleNamespace

import httpx
import pytest

from autoeval.resources.targets import (
    probe_model_list,
    service_kind,
    validate_target_url,
    validate_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "http://api.deepseek.com",
        "https://evil.invalid",
        "https://user:pass@api.deepseek.com",
        "https://api.deepseek.com/?key=secret",
    ],
)
def test_endpoint_must_be_explicitly_allowed(url):
    with pytest.raises(ValueError):
        validate_url(url, ["api.deepseek.com"])


def test_registered_target_uses_its_own_host_as_effective_allowlist():
    settings = SimpleNamespace(allowed_model_hosts=["api.deepseek.com"])
    official = SimpleNamespace(base_url="https://model.internal", service_kind="official")
    local = SimpleNamespace(base_url="http://10.0.0.8:8000/v1", service_kind="local")
    assert validate_target_url(official, settings) == "https://model.internal"
    assert validate_target_url(local, settings) == "http://10.0.0.8:8000/v1"


async def test_model_list_does_not_generate_and_errors_do_not_echo_secret():
    def handler(request):
        assert request.method == "GET"
        assert request.url.path == "/models"
        return httpx.Response(200, json={"data": [{"id": "test-model"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        outcome, details = await probe_model_list(
            "https://api.deepseek.com", "test-model", "placeholder", client
        )
    assert outcome == "matched"
    assert "placeholder" not in str(details)


async def test_failed_auth_does_not_expose_upstream_body():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(401, text="sensitive-placeholder")
        )
    ) as client:
        outcome, details = await probe_model_list(
            "https://api.deepseek.com", "test-model", "placeholder", client
        )
    assert outcome == "upstream_error"
    assert details == {"http_status": 401}

@pytest.mark.parametrize(("kind", "url", "expected"), [
    ("official", "https://vendor.example/v1", "official"),
    ("local", "https://inference.example/v1", "local"),
    (None, "https://api.deepseek.com/v1", "official"),
    (None, "https://api.deepseek.com.example/v1", None),
])
def test_service_source_for_existing_bindings(kind, url, expected):
    assert service_kind(SimpleNamespace(service_kind=kind, base_url=url)) == expected

async def test_local_service_probe_stops_before_any_network_request(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from fastapi import HTTPException

    from autoeval.resources.targets import check_connection

    session = AsyncMock()
    session.get.return_value = SimpleNamespace(service_kind="local")
    manager = AsyncMock()
    manager.__aenter__.return_value = session
    state = SimpleNamespace(settings=object(), sessions=lambda: manager)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    client = Mock(side_effect=AssertionError("unexpected platform HTTP client"))
    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(HTTPException) as raised:
        await check_connection(uuid4(), request)
    assert raised.value.status_code == 409
    client.assert_not_called()

@pytest.mark.parametrize("ssh_fails", [False, True])
async def test_explicit_probe_uses_only_selected_ssh_resource(monkeypatch, ssh_fails, tmp_path):
    from unittest.mock import AsyncMock, MagicMock, Mock
    from uuid import uuid4

    from autoeval.resources import targets

    target_id, resource_id = uuid4(), uuid4()
    target = SimpleNamespace(service_kind="local", base_url="https://model.example/v1",
                             credential_ref="ref", remote_model="test-model", id=target_id)
    resource = SimpleNamespace(id=resource_id)
    session = MagicMock()
    session.get = AsyncMock(side_effect=[target, resource])
    session.commit = AsyncMock()
    manager = AsyncMock()
    manager.__aenter__.return_value = session
    settings = SimpleNamespace(allowed_model_hosts=["model.example"], secret_store_path=tmp_path)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=settings, sessions=lambda: manager)), state=SimpleNamespace(request_id="test"))
    monkeypatch.setattr(targets.FileSecretStore, "get", lambda self, ref: "placeholder")
    connect = Mock(return_value=object())
    monkeypatch.setattr(targets, "connection_for", connect)
    remote = Mock(return_value=("matched", {}), side_effect=OSError() if ssh_fails else None)
    monkeypatch.setattr(targets, "probe_from_ssh", remote)
    monkeypatch.setattr(httpx, "AsyncClient", Mock(side_effect=AssertionError("local probe")))
    data = (await targets.check_connection(
        target_id, request, targets.ModelConnectionTestInput(ssh_resource_id=resource_id)))["data"]
    connect.assert_called_once_with(resource, settings)
    remote.assert_called_once_with(connect.return_value, target.base_url, "test-model", "placeholder")
    assert data["outcome"] == ("ssh_error" if ssh_fails else "matched")
    assert data["details"]["ssh_resource_id"] == str(resource_id)
    assert not data["generation_tested"]

@pytest.mark.parametrize(("code", "raw", "expected"), [
    (200, b'{"data":[{"id":"served"}]}', "matched"),
    (200, b'{"data":[]}', "model_not_found"),
    (302, b"", "upstream_error"),
    (200, b"{}", "invalid_response"),
])
def test_node_probe_requests_only_model_list(monkeypatch, code, raw, expected):
    from unittest.mock import MagicMock

    from autoeval.resources import model_list_probe

    factory = MagicMock()
    connection = factory.return_value
    response = connection.getresponse.return_value
    response.status = code
    response.read.return_value = raw
    monkeypatch.setattr(model_list_probe.http.client, "HTTPSConnection", factory)
    outcome, details = model_list_probe.check("https://local.example/v1", "served", "placeholder")
    assert outcome == expected
    connection.request.assert_called_once_with(
        "GET", "/v1/models", headers={"Authorization": "Bearer placeholder"}
    )
    connection.close.assert_called_once()
    assert "placeholder" not in repr(details)


def test_http_execution_requires_local_binding():
    from autoeval.resources.targets import execution_url

    target = SimpleNamespace(service_kind="local", base_url="http://model.internal:8123/v1")
    assert execution_url(target, []) == target.base_url
    target.service_kind = "official"
    with pytest.raises(ValueError):
        execution_url(target, ["model.internal"])


def test_local_registration_accepts_executor_address():
    from autoeval.resources.targets import local_registration_url

    assert local_registration_url("http://localhost:8001/v1/") == "http://localhost:8001/v1"


@pytest.mark.parametrize("kind", ["local", "official", None])
async def test_register_without_credential(kind, tmp_path):
    from unittest.mock import MagicMock
    from uuid import uuid4

    from fastapi import HTTPException

    from autoeval.resources.targets import TargetInput, create_target

    session = MagicMock()
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value = session
    settings = SimpleNamespace(allowed_model_hosts=["model.example"], secret_store_path=tmp_path)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=settings, sessions=sessions)), state=SimpleNamespace(request_id="test"))
    body = TargetInput(model_version_id=uuid4(), service_kind=kind,
                       base_url="https://model.example", remote_model="served")
    if kind == "local":
        from unittest.mock import AsyncMock

        session.get = AsyncMock()
        session.flush = AsyncMock()
        await create_target(body, request)
        assert session.add.call_args.args[0].credential_ref == ""
        assert list(tmp_path.iterdir()) == []
    else:
        with pytest.raises(HTTPException) as raised:
            await create_target(body, request)
        assert raised.value.status_code == 422
        sessions.assert_not_called()


async def test_edit_service_keeps_historical_binding_and_probes(isolated_database_url, tmp_path):
    from datetime import UTC, datetime
    from uuid import UUID, uuid4

    from sqlalchemy import delete

    from autoeval.catalog.models import Asset, AssetVersion
    from autoeval.entrypoints.api import create_app
    from autoeval.infrastructure.config import Settings
    from autoeval.infrastructure.db import create_database
    from autoeval.resources.models import ConnectionProbe, TargetBinding

    settings = Settings(_env_file=None, database_url=isolated_database_url, secret_store_path=tmp_path)
    app = create_app(settings)
    engine, app.state.sessions = create_database(settings)
    app.state.settings = settings
    asset = Asset(id=uuid4(), asset_key=f"service-edit-{uuid4().hex}", kind="model", name="test")
    version = AssetVersion(id=uuid4(), asset_id=asset.id, version="1", metadata_json={})
    async with app.state.sessions() as session, session.begin():
        session.add(asset)
        await session.flush()
        session.add(version)
    path = "/api/autoeval/v1/target-bindings"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            row = await c.post(path, json={"model_version_id": str(version.id), "service_kind": "local",
                                          "base_url": "http://model.invalid/v1", "remote_model": "old"})
            assert row.status_code == 201
            original = row.json()["data"]["id"]
            async with app.state.sessions() as session, session.begin():
                session.add(ConnectionProbe(target_id=UUID(original), checked_at=datetime.now(UTC),
                                            outcome="matched", details={}))
            key = await c.post("/api/autoeval/v1/credentials", json={"value": "fixture-only"})
            ref = key.json()["data"]["credential_ref"]
            change = {"base_url": "http://model.invalid:8123/v2", "remote_model": "new",
                      "credential_ref": ref, "service_name": "edited"}
            saved = await c.patch(f"{path}/{original}", json=change)
            assert saved.status_code == 200
            current = saved.json()["data"]["id"]
            assert current == original
            assert (await c.patch(f"{path}/{original}", json=change)).json()["data"]["id"] == original
            page = await c.get(path, params={"target_id": original, "include_archived": True})
            service, = page.json()["data"]
            assert (service["id"], service["remote_model"], service["base_url"]) == (
                original, "new", change["base_url"]
            )
            assert service["credential_configured"] and not service["archived"]
            assert "credential_ref" not in page.text and "fixture-only" not in page.text
            async with app.state.sessions() as session:
                from sqlalchemy import select

                from autoeval.resources.target_versions import current_target

                old = await session.get(TargetBinding, UUID(original))
                latest = await current_target(session, UUID(original))
                assert old.superseded and old.remote_model == "old" and not old.credential_ref
                assert latest.id != old.id and latest.credential_ref == ref
                probe, = (await session.scalars(select(ConnectionProbe).where(
                    ConnectionProbe.target_id.in_([old.id, latest.id])
                ))).all()
                assert probe.target_id == old.id
            rename = await c.patch(f"{path}/{current}", json={"service_name": "renamed"})
            assert rename.json()["data"]["id"] == current
            rejected = await c.patch(f"{path}/{current}", json={
                "service_name": "renamed", "base_url": "http://different.invalid/v1"
            })
            assert rejected.status_code == 422

            # Both partial edits address the same public ID. Each sees the last committed version.
            import asyncio
            other_ref = (await c.post("/api/autoeval/v1/credentials", json={
                "value": "other-fixture"
            })).json()["data"]["credential_ref"]
            edits = await asyncio.gather(*(
                c.patch(f"{path}/{original}", json={"service_name": "renamed", **fields})
                for fields in ({"remote_model": "third"}, {"credential_ref": other_ref})
            ))
            assert all(edit.json()["data"]["id"] == original for edit in edits)
            async with app.state.sessions() as session:
                latest = await current_target(session, UUID(original))
                assert (latest.remote_model, latest.credential_ref) == ("third", other_ref)
    finally:
        async with app.state.sessions() as session, session.begin():
            from sqlalchemy import select
            targets = select(TargetBinding.id).where(TargetBinding.model_version_id == version.id)
            await session.execute(delete(ConnectionProbe).where(ConnectionProbe.target_id.in_(targets)))
            await session.execute(delete(TargetBinding).where(TargetBinding.model_version_id == version.id))
            await session.execute(delete(AssetVersion).where(AssetVersion.id == version.id))
            await session.execute(delete(Asset).where(Asset.id == asset.id))
        await engine.dispose()
