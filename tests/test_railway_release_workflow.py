"""Run the Railway release step with an offline stand-in for its HTTPS transport."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/release-images.yml"
pytestmark = pytest.mark.skipif(not WORKFLOW.is_file(), reason="Requires release workflow YAML")
CONTEXT = {"projectId": "project-1", "environmentId": "production-1"}
IMAGE = "ghcr.io/jremick/trailforge-backend:latest"
FIXTURE_TRANSPORT = """
import http.client
import io
import json
import os
import socket
import sys
import time
from pathlib import Path

plan = iter(json.loads(Path('railway-fixture.json').read_text()))

def reject_network(*args, **kwargs):
    raise AssertionError('The Railway workflow made an unexpected network request')

class RailwayFixture:
    def __init__(self, host, *, timeout):
        assert host == 'backboard.railway.com'
        assert timeout > 0
        self.response = None

    def request(self, method, path, body, headers):
        assert (method, path) == ('POST', '/graphql/v2')
        assert headers['Project-Access-Token'] == os.environ['RAILWAY_TOKEN'] == 'fixture-only'
        assert 'Authorization' not in headers
        request = json.loads(body)
        query = request['query'].lstrip()
        operation = query.split()[1].split('(')[0]
        with open('railway-calls', 'a') as receipt:
            receipt.write(operation + '\\n')
        expected = next(plan)
        assert operation == expected['operation']
        assert request['variables'] == expected['variables']
        if operation == 'ReleaseDeploy':
            assert 'serviceInstanceDeployV2(' in query
            assert 'commitSha' not in query
        if operation == 'ReleaseDeployment':
            assert 'deployment(id: $deploymentId)' in query
        self.call = expected

    def getresponse(self):
        if 'raw' in self.call:
            payload = self.call['raw']
        else:
            payload = json.dumps(self.call.get('response', {}))
        self.response = io.BytesIO(payload.encode())
        self.response.status = self.call.get('http_status', 200)
        return self.response

    def close(self):
        if self.response is not None:
            self.response.close()

def wait(seconds):
    assert seconds == 10

socket.create_connection = reject_network
http.client.HTTPSConnection = RailwayFixture
time.sleep = wait
exec(compile(sys.stdin.read(), '<release-images.yml Railway step>', 'exec'))
"""


def _reply(
    operation: str,
    variables: dict[str, Any],
    **data: Any,
) -> dict[str, Any]:
    return {"operation": operation, "variables": variables, "response": {"data": data}}


def _prerequisites(*, worker_image: str = IMAGE) -> list[dict[str, Any]]:
    nodes = [
        {
            "serviceName": name,
            "serviceId": service,
            "environmentId": CONTEXT["environmentId"],
            "source": {"image": image, "repo": None},
        }
        for name, service, image in (("worker", "worker-1", worker_image), ("api", "api-1", IMAGE))
    ]
    return [
        _reply("ReleaseScope", {}, projectToken=CONTEXT),
        _reply(
            "ReleaseServices",
            {**CONTEXT, "after": None},
            environment={
                "id": CONTEXT["environmentId"],
                "serviceInstances": {
                    "edges": [{"node": node} for node in nodes],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                },
            },
        ),
    ]


def _trigger(service: str, assigned_id: str | None) -> dict[str, Any]:
    return _reply(
        "ReleaseDeploy",
        {"serviceId": service, "environmentId": CONTEXT["environmentId"]},
        serviceInstanceDeployV2=assigned_id,
    )


def _poll(
    requested_id: str,
    service: str,
    status: str,
    *,
    response_id: str | None = None,
    environment_id: str = CONTEXT["environmentId"],
) -> dict[str, Any]:
    return _reply(
        "ReleaseDeployment",
        {"deploymentId": requested_id},
        deployment={
            "projectId": CONTEXT["projectId"],
            "environmentId": environment_id,
            "id": response_id or requested_id,
            "serviceId": service,
            "status": status,
        },
    )


def _run_step(
    tmp_path: Path,
    plan: list[dict[str, Any]],
    *,
    token: str = "fixture-only",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["deploy-railway"]["steps"]
    step = next(step for step in steps if "RAILWAY_TOKEN" in step.get("env", {}))
    # Resolve python3 only to this offline fixture, with a separate synthetic environment.
    python_shim = tmp_path / "python3"
    python_shim.write_text(f"#!{sys.executable}\n{FIXTURE_TRANSPORT}")
    python_shim.chmod(0o755)
    (tmp_path / "railway-fixture.json").write_text(json.dumps(plan))
    result = subprocess.run(
        ["/bin/bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "GITHUB_REPOSITORY_OWNER": "jremick",
            "RAILWAY_TOKEN": token,
            "RAILWAY_SERVICES": "API, worker-1",
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert "fixture-only" not in result.stdout + result.stderr
    receipt = tmp_path / "railway-calls"
    return result, receipt.read_text().splitlines() if receipt.exists() else []


def test_worker_waits_for_this_releases_api_deployment(tmp_path: Path) -> None:
    unavailable = {"operation": "ReleaseDeployment", "variables": {"deploymentId": "api-new"}}
    transient_error = {**unavailable, "http_status": 503}
    malformed = {**unavailable, "raw": "invalid JSON"}
    missing = _reply("ReleaseDeployment", {"deploymentId": "api-new"}, deployment=None)
    graphql_error = _poll("api-new", "api-1", "SUCCESS")
    graphql_error["response"]["errors"] = [{"message": "Temporary fixture failure"}]
    plan = [
        *_prerequisites(),
        _trigger("api-1", "api-new"),
        transient_error,
        malformed,
        missing,
        graphql_error,
        _poll("api-new", "api-1", "DEPLOYING"),
        _poll("api-new", "api-1", "SUCCESS"),
        _trigger("worker-1", "worker-new"),
        _poll("worker-new", "worker-1", "SUCCESS"),
    ]
    result, calls = _run_step(tmp_path, plan)
    assert result.returncode == 0, result.stderr
    assert calls == [call["operation"] for call in plan]
    assert all(deployment in result.stdout for deployment in ("api-new", "worker-new"))


@pytest.mark.parametrize(
    "reply",
    [
        _poll("api-new", "api-1", "SUCCESS", response_id="api-older"),
        _poll("api-new", "api-1", "SUCCESS", response_id="api-concurrent"),
        _poll("api-new", "worker-1", "SUCCESS"),
        _poll("api-new", "api-1", "SUCCESS", environment_id="preview-1"),
        _poll("api-new", "api-1", "FAILED"),
    ],
)
def test_an_unrelated_or_failed_api_result_never_advances_worker(
    tmp_path: Path,
    reply: dict[str, Any],
) -> None:
    result, calls = _run_step(tmp_path, [*_prerequisites(), _trigger("api-1", "api-new"), reply])
    assert result.returncode == 1, result.stderr
    assert calls == ["ReleaseScope", "ReleaseServices", "ReleaseDeploy", "ReleaseDeployment"]


def test_a_missing_trigger_id_never_polls_or_advances_worker(tmp_path: Path) -> None:
    result, calls = _run_step(tmp_path, [*_prerequisites(), _trigger("api-1", None)])
    assert result.returncode == 1, result.stderr
    assert calls == ["ReleaseScope", "ReleaseServices", "ReleaseDeploy"]


def test_slow_api_migration_and_healthcheck_can_both_finish(tmp_path: Path) -> None:
    # Allow 150 s of scheduling on top of the 600 s pre-deploy and 300 s health windows.
    pending = _poll("api-new", "api-1", "DEPLOYING")
    plan = [
        *_prerequisites(),
        _trigger("api-1", "api-new"),
        *([pending] * 105),
        _poll("api-new", "api-1", "SUCCESS"),
        _trigger("worker-1", "worker-new"),
        _poll("worker-new", "worker-1", "SUCCESS"),
    ]
    result, calls = _run_step(tmp_path, plan)
    assert result.returncode == 0, result.stderr
    assert calls == [call["operation"] for call in plan]


def test_unavailable_target_times_out_without_advancing_worker(tmp_path: Path) -> None:
    unavailable = _reply("ReleaseDeployment", {"deploymentId": "api-new"}, deployment=None)
    plan = [*_prerequisites(), _trigger("api-1", "api-new"), *([unavailable] * 120)]
    result, calls = _run_step(tmp_path, plan)
    assert result.returncode == 1
    assert "Timed out waiting for Railway deployment 'api-new'" in result.stderr
    assert calls == [call["operation"] for call in plan]


def test_service_sources_are_checked_before_triggering_any_deployment(tmp_path: Path) -> None:
    result, calls = _run_step(tmp_path, _prerequisites(worker_image="example.test/other:latest"))
    assert result.returncode == 1, result.stderr
    assert calls == ["ReleaseScope", "ReleaseServices"]


def test_release_step_without_project_token_skips_railway(tmp_path: Path) -> None:
    result, calls = _run_step(tmp_path, [], token="")
    assert result.returncode == 0, result.stderr
    assert calls == []
