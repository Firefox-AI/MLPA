"""Which pgroll version schema this build's app_attest pool should use.

If the newest revision has a pgroll migration, the
migrations Job has started it before this build's pods are allowed to run (the
init container waits for alembic_version to reach the head), so its version
schema `public_<head>` exists. Otherwise there's no pgroll migration yet and
the pool stays on Postgres' default (public).
"""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from mlpa.core.config import env
from mlpa.core.logger import logger

# Repo root: /app in the image, where MLPA is installed editable from /app/src.
ROOT = Path(__file__).resolve().parents[3]


def build_schema(root: Path = ROOT) -> str | None:
    """`public_<head>` if this build's newest revision has a pgroll migration."""
    alembic_ini = root / "alembic.ini"
    head = ScriptDirectory.from_config(Config(str(alembic_ini))).get_current_head()

    if (root / "pgroll" / f"{head}.json").exists():
        return f"public_{head}"
    return None


def app_attest_schema() -> str | None:
    """APP_ATTEST_DB_SCHEMA if set, otherwise the schema derived from this build."""
    return env.APP_ATTEST_DB_SCHEMA or build_schema()
