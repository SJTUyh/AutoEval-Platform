"""Resolve public model services for new work and immutable bindings for frozen work."""

from sqlalchemy import select

from autoeval.resources.models import TargetBinding


def service_id(target):
    return getattr(target, "service_id", None) or target.id


def version_pin(target):
    # The first version already has the service UUID. Preserve legacy compilation hashes.
    return {"target_version_id": str(target.id)} if getattr(target, "service_id", None) else {}


def snapshot_pin(snapshot):
    """Copy an optional pin without changing first-version or legacy snapshot identities."""
    return (
        {"target_version_id": snapshot["target_version_id"]}
        if "target_version_id" in snapshot
        else {}
    )


def frozen_version_id(snapshot):
    return snapshot.get("target_version_id") or snapshot["target_id"]


async def current_target(session, identifier, *, lock=False):
    # Serialize edits on the permanent root, including when the latest version changes.
    root = (
        await session.get(TargetBinding, identifier, with_for_update=True)
        if lock
        else await session.get(TargetBinding, identifier)
    )
    if root is None or getattr(root, "service_id", None):
        return None
    if not getattr(root, "superseded", False):
        return root
    return await session.scalar(
        select(TargetBinding).where(
            TargetBinding.service_id == identifier, TargetBinding.superseded.is_(False)
        )
    )
