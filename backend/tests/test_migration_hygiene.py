"""Static hygiene checks for Alembic migrations."""

import ast
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_DIR = Path(__file__).resolve().parents[1]
VERSIONS_DIR = BACKEND_DIR / "migrations" / "versions"


def _migration_files() -> list[Path]:
    return sorted(p for p in VERSIONS_DIR.glob("*.py") if p.name != "__init__.py")


def test_migrations_do_not_import_live_orm_or_create_from_metadata() -> None:
    """Keep historical migrations isolated from evolving application ORM models."""
    violations: list[str] = []
    for path in _migration_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in {"autoeval", "autoeval_runtime"}:
                        violations.append(f"{path.name}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                if root in {"autoeval", "autoeval_runtime"}:
                    violations.append(f"{path.name}:{node.lineno} imports from {node.module}")
            elif isinstance(node, ast.Attribute) and node.attr in {"create_all", "drop_all"}:
                violations.append(f"{path.name}:{node.lineno} calls .{node.attr}()")
            elif isinstance(node, ast.Attribute) and node.attr == "__table__":
                violations.append(f"{path.name}:{node.lineno} accesses .__table__")
    assert not violations, "Disallowed ORM coupling in migrations:\n" + "\n".join(violations)


def test_alembic_has_single_head_and_valid_revision_chain() -> None:
    """Verify the migration graph resolves cleanly to a single head revision."""
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"Expected single Alembic head, got: {heads}"
    revisions = list(script.walk_revisions(base="base", head="heads"))
    assert len(revisions) == len(_migration_files())
