"""Pre-commit hook: generate the pgroll migration for the newest Alembic revision.

Renders the head revision's SQL (`alembic upgrade <parent>:<head>
--sql`), drops the statements pgroll handles itself (BEGIN/COMMIT,
alembic_version, comments) and converts it with `pgroll convert` into
pgroll/<head>.json. The revision in pgroll/BASELINE (the last one applied
by Alembic before pgroll took over) is skipped.
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = ROOT / "alembic.ini"
PGROLL_DIR = ROOT / "pgroll"
BASELINE_FILE = PGROLL_DIR / "BASELINE"
SKIP_LINE = re.compile(r"^(BEGIN|COMMIT);|alembic_version|^--")


def read_baseline() -> str | None:
    """Revision id from pgroll/BASELINE, ignoring blank and # comment lines."""
    if not BASELINE_FILE.exists():
        return None
    for line in BASELINE_FILE.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line
    return None


def render_sql(parent: str, head: str) -> str:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ALEMBIC_INI),
            "upgrade",
            f"{parent}:{head}",
            "--sql",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return "\n".join(
        line for line in result.stdout.splitlines() if not SKIP_LINE.search(line)
    )


def convert(sql: str) -> dict:
    result = subprocess.run(
        ["pgroll", "convert", "--json"],
        input=sql,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def main() -> int:
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    heads = script.get_heads()
    if len(heads) != 1:
        print(f"Expected one Alembic head, found {heads}; merge them first.")
        return 1

    head = script.get_revision(heads[0])
    out = PGROLL_DIR / f"{head.revision}.json"
    if out.exists() or head.revision == read_baseline():
        return 0
    if not isinstance(head.down_revision, str):
        print(f"{head.revision} is a root or merge revision; write {out.name} by hand.")
        return 1
    if shutil.which("pgroll") is None:
        print(f"pgroll not installed; skipping {out.relative_to(ROOT)}.")
        return 0

    try:
        migration = convert(render_sql(head.down_revision, head.revision))
    except subprocess.CalledProcessError as e:
        print(f"{' '.join(e.cmd[:3])} failed:\n{e.stderr}")
        return 1

    PGROLL_DIR.mkdir(exist_ok=True)
    out.write_text(json.dumps(migration, indent=2) + "\n")
    print(f"Created {out.relative_to(ROOT)}: fill in any TODOs, then stage it.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
