"""Opt-in only. Run pg_virtualenv -t .venv/bin/python -m pytest -q tests/integration/plan_postgres.py."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tests.integration import test_hotfix_r1_fixes as fixture
from tests.integration.test_plan_calibration import (
    test_cli_http_recovery_and_controls as test_cli_http_recovery_and_controls,
)
from tests.integration.test_plan_calibration import test_cli_to_http_to_bundle as test_cli_to_http_to_bundle
from tests.integration.test_plan_calibration import (
    test_strict_example_and_policy_sent_to_orch as test_strict_example_and_policy_sent_to_orch,
)
from tests.integration.test_plan_worker import example
from tests.integration.test_plan_worker import (
    test_concurrent_runs_reserve_a_write_scope_once as test_concurrent_runs_reserve_a_write_scope_once,
)
from tests.integration.test_plan_worker import (
    test_phase_selection_accepts_revision as test_phase_selection_accepts_revision,
)
from tests.integration.test_plan_worker import (
    test_reviewed_plan_real_worker as test_reviewed_plan_real_worker,
)
from tests.integration.test_plan_worker import (
    test_worker_confirmed_recovery as test_worker_confirmed_recovery,
)
from tests.integration.test_plan_worker import (
    test_worker_false_acceptance as test_worker_false_acceptance,
)
from tests.integration.test_plan_worker import test_worker_lease_recovery as test_worker_lease_recovery
from tools.verify_pg_migrations import apply_and_verify_migrations, resolve_dsn

from planner.bootstrap.composition import App, build_app
from planner.entrypoints.api import create_app
from planner.platform.config.bootstrap import WebAuthConfig


@pytest.fixture(autouse=True)
def temporary_backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], App]]:
    """New database for every case. Never read or reuse an application database URL."""
    conf = Path(os.environ.get("PG_CLUSTER_CONF_ROOT", ""))
    if not conf.parent.name.startswith("pg_virtualenv.") or os.getenv("PGHOST") != "localhost":
        pytest.fail("Use pg_virtualenv -t with a disposable local cluster")
    db = "planner_test_" + uuid4().hex
    dsn = resolve_dsn(f"postgresql://{os.environ['PGUSER']}@localhost:{os.environ['PGPORT']}/{db}")
    createdb = shutil.which("createdb")
    if createdb is None:
        pytest.fail("PostgreSQL client tools required")
    subprocess.run([createdb, db], check=True)
    apply_and_verify_migrations(dsn)
    instances: list[App] = []
    settings: dict[str, Any] = {"storage.backend": "postgres", "storage.postgres.dsn": dsn}

    def connect(**kwargs: Any) -> App:
        settings["auth.token_pepper"] = kwargs["pepper"]
        app = build_app(backend="postgres", web_auth=kwargs["web_auth"], settings_overrides=settings)
        instances.append(app)
        return app

    def restart() -> App:
        instances.pop().close()
        return connect(pepper=settings["auth.token_pepper"], web_auth=WebAuthConfig(mode="admin_login"))

    monkeypatch.setattr(fixture, "build_memory_app", connect)
    try:
        yield restart
    finally:
        for app in instances:
            app.close()


def test_readiness_survives_api_restart(temporary_backend: Callable[[], App]) -> None:
    h = fixture._build_harness()
    pid, rev = fixture._publish_spec(h, title="Restart", spec_doc=example())
    path = f"/api/v1/plans/{pid}"
    headers = {"Authorization": f"Bearer {h.owner_token}"}
    report = fixture._asgi_request(
        h.asgi, "POST", f"{path}/revisions/{rev}/readiness", headers=headers, body={}
    ).json()
    restarted = create_app(
        temporary_backend(),
        settings={"api.allowed_hosts": ["127.0.0.1:8765", "127.0.0.1", "localhost"]},
        web_auth=WebAuthConfig(mode="admin_login"),
    )
    response = fixture._asgi_request(
        restarted,
        "POST",
        path + "/runs",
        headers=headers,
        body={"revision_id": str(rev), "readiness_report_id": report["report_id"]},
    )
    assert response.status == 201, response.json()
