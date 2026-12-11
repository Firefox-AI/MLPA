from mlpa.core.config import env
from tests.bench.harness import require, run_sync

OPS = 100
GUEST = "mlpa.core.routers.guest.guest"


def test_guest_token_verify(benchmark, monkeypatch):
    issue_guest_token = require(GUEST, "issue_guest_token")
    verify_guest_token = require(GUEST, "verify_guest_token")

    monkeypatch.setattr(env, "MLPA_GUEST_ENABLED", True)
    header = f"Bearer {issue_guest_token()}"

    def verify(_):
        assert verify_guest_token(header)

    run_sync(benchmark, verify, OPS)
