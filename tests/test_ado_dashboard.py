from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pytest import MonkeyPatch

from agentcluster.ado_credentials import AdoCredentialStore
from agentcluster.ado_issue import AdoScopeError
from agentcluster.controller import Access, create_app
from agentcluster.integrations import IntegrationProfile
from agentcluster.protocol.v1 import DiffReviewInput
from agentcluster.registry import Registry


def test_dashboard_runs_an_approved_ado_project(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    base, head = "a" * 40, "b" * 40
    project = IntegrationProfile(
        provider="ado", organization="org", project="Sandbox", repository="app"
    )
    default = project.model_copy(update={"project": "Default"})
    item = "https://dev.azure.com/org/Sandbox/_workitems/edit/5"
    pr = "https://dev.azure.com/org/Sandbox/_git/app/pullrequest/7"
    incomplete = False

    def azure(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "dev.azure.com" and request.method == "GET"
        assert request.url.path.startswith("/org/Sandbox/")
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "app":
            return httpx.Response(200, json={"name": "app"})
        if path == "queries":
            return httpx.Response(200, json={"value": []})
        if path == "5":
            return httpx.Response(
                200,
                json={
                    "fields": {
                        "System.Description": f"- PR: `{pr}`<br>- Head commit: `{head}`<br>- Jobs: `pr-diff-review, workspace-checks-online`"
                    }
                },
            )
        if path == "7":
            return httpx.Response(
                200,
                json={
                    "status": "active",
                    "repository": {"name": "app"},
                    "lastMergeSourceCommit": {"commitId": head},
                    "lastMergeTargetCommit": {"commitId": base},
                },
            )
        if path == "commits":
            assert request.url.params["diffCommonCommit"] == "true"
            return httpx.Response(
                200,
                json={
                    "baseCommit": base,
                    "commonCommit": base,
                    "targetCommit": head,
                    "allChangesIncluded": not incomplete,
                    "changes": [
                        {
                            "changeType": "add",
                            "item": {"path": "/sample.py", "gitObjectType": "blob"},
                        }
                    ],
                },
            )
        assert path == "items"
        file = request.url.params["path"]
        assert request.url.params["versionDescriptor.version"] == (
            head if file == "/sample.py" else base
        )
        return httpx.Response(
            200,
            text={
                "/acceptance.txt": "Expect expiry\n",
                "/api-contract.txt": "HTTP 410\n",
                "/sample.py": "expiry = 400\n",
            }[file],
        )

    def connect(_: str) -> httpx.Client:
        return httpx.Client(
            base_url="https://dev.azure.com", transport=httpx.MockTransport(azure)
        )

    monkeypatch.setattr("agentcluster.controller.ado_client", connect)
    registry = Mock(spec=Registry)
    registry.integration_profiles.return_value = {"ado": default}
    registry.submit_issue_run.return_value = "accepted"
    access = Access(
        reader=sha256(b"read").hexdigest(),
        operator=sha256(b"operator").hexdigest(),
        nodes={},
        review_workers={uuid4(): sha256(b"worker").hexdigest()},
    )
    store = AdoCredentialStore(tmp_path / "ado.json")
    root = "/v1/integrations"
    run_path = root + "/ado/runs"
    projects_path = root + "/ado/projects"
    origin = {"Origin": "https://dashboard.test"}
    with TestClient(
        create_app(registry, access, ado_credentials=store, ado_projects=(project,)),
        base_url="https://dashboard.test",
    ) as client:
        assert client.get(projects_path).status_code == 401
        ticket = client.post(
            root + "/session-ticket", headers={"Authorization": "Bearer operator"}
        ).json()
        assert (
            client.post(root + "/session", headers=origin, json=ticket).status_code
            == 204
        )
        default_scope, selected = client.get(projects_path).json()
        assert default_scope["profile"]["project"] == "Default"
        assert (
            selected["profile"]["project"] == "Sandbox" and not selected["configured"]
        )
        scope = selected["scope"]
        request = {"scope": scope, "url": item}
        credential = {"pat": "A" * 52}
        assert client.post(run_path, headers=origin, json=request).status_code == 409
        assert (
            client.put(
                f"{projects_path}/{scope}/credential", headers=origin, json=credential
            ).status_code
            == 204
        )
        assert not store.path.exists()
        assert client.get(projects_path).json()[1]["configured"] is True
        assert (
            client.post(
                run_path, headers={"Origin": "https://other.test"}, json=request
            ).status_code
            == 403
        )
        outside = request | {"url": item.replace("/Sandbox/", "/Other/")}
        assert client.post(run_path, headers=origin, json=outside).status_code == 422
        incomplete = True
        assert client.post(run_path, headers=origin, json=request).status_code == 422
        registry.submit_issue_run.assert_not_called()
        incomplete = False
        first = client.post(run_path, headers=origin, json=request)
        assert first.status_code == 202
        assert (
            client.post(run_path, headers=origin, json=request).json() == first.json()
        )
        run_id, issue, _ = registry.submit_issue_run.call_args.args
        assert str(run_id) == first.json()["run_id"]
        assert str(issue.origin.issue_url) == item
        diff = DiffReviewInput.model_validate_json(issue.review.source)
        assert diff.api_contract == "HTTP 410\n" and "+expiry = 400" in diff.diff


def test_saved_ado_pat_reuse_checks_scope_and_keeps_existing_credentials(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    default = IntegrationProfile(
        provider="ado", organization="ORG", project="Default", repository="repo"
    )
    sandbox = default.model_copy(update={"organization": "org", "project": "Sandbox"})
    other = default.model_copy(update={"organization": "other"})
    registry = Mock(spec=Registry)
    registry.integration_profiles.return_value = {"ado": default}
    access = Access(
        reader=sha256(b"read").hexdigest(),
        operator=sha256(b"write").hexdigest(),
        nodes={},
    )
    token = SecretStr("A" * 52)
    store = AdoCredentialStore(tmp_path / "ado.json")
    store.save(default, token)
    verify = Mock(side_effect=AdoScopeError("work_items", 403))
    connect = Mock(side_effect=lambda _: httpx.Client())
    monkeypatch.setattr("agentcluster.controller.verify_ado_scope", verify)
    monkeypatch.setattr("agentcluster.controller.ado_client", connect)
    endpoint = "/v1/integrations/ado/projects"
    with TestClient(
        create_app(
            registry, access, ado_credentials=store, ado_projects=(sandbox, other)
        ),
        base_url="https://dashboard.test",
    ) as client:
        operator = {"Authorization": "Bearer write"}
        listed = client.get(endpoint, headers=operator)
        assert token.get_secret_value() not in listed.text
        source, target, outside = listed.json()
        assert [p["can_reuse"] for p in (source, target, outside)] == [
            False,
            True,
            False,
        ]
        path = f"{endpoint}/{target['scope']}/credential/reuse"
        assert client.post(path).status_code == 401
        assert (
            client.post(
                f"{endpoint}/{outside['scope']}/credential/reuse", headers=operator
            ).status_code
            == 409
        )
        verify.assert_not_called()
        result = client.post(path, headers=operator)
        assert result.status_code == 422
        assert result.json()["detail"]["upstream_status"] == 403
        assert not client.get(endpoint, headers=operator).json()[1]["configured"]
        verify.side_effect = None
        assert client.post(path, headers=operator).status_code == 204
        connect.assert_called_with(token.get_secret_value())
        assert verify.call_args.args[1] == sandbox
        assert client.get(endpoint, headers=operator).json()[1]["configured"]
        assert client.post(path, headers=operator).status_code == 409
        assert store.load(default) == token
