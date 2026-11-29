import hashlib
import json
import os
import stat
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Network
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4, uuid5

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from agentcluster.ado_credentials import AdoCredentialStore
from agentcluster.compose_worker import ComposeConfig
from agentcluster.compose_worker import run_once as run_compose
from agentcluster.controller import Access, create_app
from agentcluster.discovery import discover
from agentcluster.inference_worker import InferenceConfig
from agentcluster.inference_worker import run_once as run_inference
from agentcluster.protocol.v1 import (
    DiffReviewInput,
    JobResult,
    NodeIdentity,
    Registration,
    ReviewRequest,
    WorkspaceResult,
)
from agentcluster.registry import Registry
from agentcluster.review import ClaudeQuotaError
from agentcluster.review_worker import ReviewConfig, run_once
from agentcluster.settings_session import COOKIE_NAME
from agentcluster.workflow import IssueRunRequest


@pytest.fixture
def registry() -> Iterator[Registry]:
    dsn = os.getenv("AGENTCLUSTER_TEST_DSN")
    if dsn is None:
        pytest.skip("set AGENTCLUSTER_TEST_DSN to run PostgreSQL integration tests")
    schema = "test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            yield Registry(make_conninfo(dsn, options=f"-c search_path={schema}"))
        finally:
            conn.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def test_dashboard_settings_session_is_scoped_and_enforces_same_origin(
    registry: Registry,
) -> None:
    access = Access(reader=digest("read"), operator=digest("write"), nodes={})
    origin = {"Origin": "https://dashboard.test"}
    external = {"Origin": "https://unrelated.test"}
    root = "/v1/integrations"
    session_path = root + "/session"
    profile = {"provider": "github", "repository": "owner/sandbox", "effort": "low"}
    with TestClient(
        create_app(registry, access, IPv4Network("172.31.251.0/24")),
        base_url="https://dashboard.test",
        client=("172.31.251.10", 12345),
    ) as client:
        assert client.get(root).status_code == 401
        assert (
            client.post(
                root + "/session-ticket", headers={"Authorization": "Bearer read"}
            ).status_code
            == 401
        )
        issued = client.post(
            root + "/session-ticket", headers={"Authorization": "Bearer write"}
        )
        assert (
            issued.status_code == 200 and issued.headers["Cache-Control"] == "no-store"
        )
        body = {"ticket": issued.json()["ticket"]}
        assert client.post(session_path, headers=external, json=body).status_code == 403
        opened = client.post(session_path, headers=origin, json=body)
        assert (
            opened.status_code == 204 and opened.headers["Cache-Control"] == "no-store"
        )
        assert {"secure", "httponly", "samesite=strict", "path=/v1/integrations"} <= {
            part.strip().lower() for part in opened.headers["Set-Cookie"].split(";")
        }
        cookie = client.cookies[COOKIE_NAME]
        assert client.post(session_path, headers=origin, json=body).status_code == 401
        assert client.get(root).status_code == 200
        assert client.get(root + "/ado/credential").status_code == 200
        assert (
            client.post(
                root + "/ado/resolve",
                headers=origin,
                json={"url": "https://dev.azure.com/x"},
            ).status_code
            == 401
        )
        assert (
            client.get(
                f"/v1/workflows/{uuid4()}",
                headers={"Cookie": f"{COOKIE_NAME}={cookie}"},
            ).status_code
            == 401
        )
        assert client.put(root + "/github", json=profile).status_code == 403
        assert (
            client.put(root + "/github", headers=external, json=profile).status_code
            == 403
        )
        assert (
            client.put(root + "/github", headers=origin, json=profile).status_code
            == 204
        )
        assert client.delete(session_path, headers=origin).status_code == 204
        assert (
            client.get(root, headers={"Cookie": f"{COOKIE_NAME}={cookie}"}).status_code
            == 401
        )


def test_ado_pat_is_verified_retained_and_bound_to_scope(
    registry: Registry, tmp_path: Path
) -> None:
    path = tmp_path / "ado.json"
    store = AdoCredentialStore(path)
    access = Access(reader=digest("read"), operator=digest("write"), nodes={})
    operator = {"Authorization": "Bearer write"}
    reader = {"Authorization": "Bearer read"}
    credential_url = "/v1/integrations/ado/credential"
    target_url = "/v1/integrations/ado/resolve"
    credential = "A" * 52
    origin = "https://dev.azure.com/org/Test"
    work_url = origin + "/_workitems/edit/5"
    pr_url = origin + "/_git/sandbox/pullrequest/7"
    desc = f"- PR: \x60{pr_url}\x60\n- Head commit: \x60{'b' * 40}\x60\n- Jobs: \x60pr-diff-review, workspace-checks-online\x60"
    profile = {
        "provider": "ado",
        "organization": "org",
        "project": "Test",
        "repository": "sandbox",
    }

    def source(pat: str) -> httpx.Client:
        def server(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET" and request.url.host == "dev.azure.com"
            if pat == "B" * 52:
                return httpx.Response(401)
            if request.url.path.endswith("/queries"):
                assert request.url.params["$depth"] == "0"
                if pat == "C" * 52:
                    return httpx.Response(403)
                return httpx.Response(200, json={"value": []})
            if request.url.path.endswith("/workitems/5"):
                return httpx.Response(
                    200, json={"fields": {"System.Description": desc}}
                )
            if request.url.path.endswith("/pullrequests/7"):
                return httpx.Response(
                    200,
                    json={
                        "repository": {"name": "sandbox"},
                        "status": "active",
                        "lastMergeSourceCommit": {"commitId": "b" * 40},
                        "lastMergeTargetCommit": {"commitId": "a" * 40},
                    },
                )
            assert request.url.path.endswith("/repositories/sandbox")
            return httpx.Response(200, json={"name": "sandbox"})

        return httpx.Client(
            base_url="https://dev.azure.com", transport=httpx.MockTransport(server)
        )

    with patch("agentcluster.controller.ado_client", side_effect=source):
        with TestClient(create_app(registry, access, ado_credentials=store)) as client:
            assert (
                client.put(
                    credential_url, headers=reader, json={"pat": credential}
                ).status_code
                == 401
            )
            assert client.get(credential_url, headers=operator).json() == {
                "available": True,
                "configured": False,
            }
            assert (
                client.put(
                    "/v1/integrations/ado", headers=operator, json=profile
                ).status_code
                == 204
            )
            assert (
                client.put(
                    credential_url, headers=operator, json={"pat": credential}
                ).status_code
                == 204
            )
            if os.name == "posix":
                assert stat.S_IMODE(path.stat().st_mode) == 0o600
            for value, expected in (
                ("short", {"code": "invalid_pat"}),
                (
                    "B" * 52,
                    {"code": "ado_scope", "area": "code", "upstream_status": 401},
                ),
                (
                    "C" * 52,
                    {"code": "ado_scope", "area": "work_items", "upstream_status": 403},
                ),
            ):
                rejected = client.put(
                    credential_url, headers=operator, json={"pat": value}
                )
                assert rejected.status_code == 422
                assert rejected.json() == {"detail": expected}
        with TestClient(
            create_app(
                Registry(registry.dsn), access, ado_credentials=AdoCredentialStore(path)
            )
        ) as client:
            response = client.get(credential_url, headers=operator)
            assert response.json() == {"available": True, "configured": True}
            assert response.headers["Cache-Control"] == "no-store"
            assert (
                client.post(
                    target_url, headers=reader, json={"url": work_url}
                ).status_code
                == 401
            )
            target = client.post(target_url, headers=operator, json={"url": work_url})
            assert target.json() == {
                "issue_url": work_url,
                "pull_request_url": pr_url,
                "head": "b" * 40,
                "target": "a" * 40,
            }
            assert (
                credential not in target.text
                and credential
                not in client.get("/v1/integrations", headers=operator).text
            )
            assert (
                client.put(
                    "/v1/integrations/ado",
                    headers=operator,
                    json=profile | {"repository": "different"},
                ).status_code
                == 204
            )
            assert (
                client.get(credential_url, headers=operator).json()["configured"]
                is False
            )
            assert (
                client.post(
                    target_url, headers=operator, json={"url": work_url}
                ).status_code
                == 409
            )


@pytest.mark.parametrize(
    ("issue_url", "pr_url", "provider"),
    [
        (
            "https://github.com/owner/sandbox/issues/2",
            "https://github.com/owner/sandbox/pull/1",
            "github",
        ),
        (
            "https://dev.azure.com/org/Test/_workitems/edit/2",
            "https://dev.azure.com/org/Test/_git/sandbox/pullrequest/1",
            "ado",
        ),
    ],
)
def test_issue_run_retains_the_original_node_set_and_tracks_jobs(
    registry: Registry,
    tmp_path: Path,
    issue_url: str,
    pr_url: str,
    provider: str,
) -> None:
    online, offline = uuid4(), uuid4()
    access = Access(
        reader=digest("read"),
        operator=digest("dispatch"),
        nodes={online: digest("online"), offline: digest("offline")},
        review_workers={online: digest("review")},
    )
    operator = {"Authorization": "Bearer dispatch"}
    reader = {"Authorization": "Bearer read"}
    diff = DiffReviewInput(
        base_commit="a" * 40,
        head_commit="b" * 40,
        acceptance_criteria="AC1",
        api_contract="",
        diff="diff --git sample",
    )
    request = IssueRunRequest.model_validate(
        {
            "origin": {
                "issue_url": issue_url,
                "pull_request_url": pr_url,
                "head_commit": diff.head_commit,
            },
            "review": {
                "protocol_version": "1",
                "source": diff.model_dump_json(),
                "structured": True,
            },
        }
    )
    run = uuid4()
    path = f"/v1/issue-runs/{run}"
    status_path = f"/v1/workflows/{run}"
    inventory = discover(tmp_path)

    def register(node: UUID) -> None:
        registry.register(
            Registration(
                protocol_version="1",
                identity=NodeIdentity(
                    protocol_version="1",
                    node_id=node,
                    hostname="example.test",
                    os="linux",
                    architecture="test",
                    agent_version="test",
                ),
                hardware=inventory.hardware,
                snapshot=inventory.snapshot,
                runtimes=inventory.runtimes,
            )
        )

    with TestClient(create_app(registry, access)) as client:
        assert (
            client.put(
                path, headers=reader, content=request.model_dump_json()
            ).status_code
            == 401
        )
        assert (
            client.put(
                path, headers=operator, content=request.model_dump_json()
            ).status_code
            == 503
        )
        register(online)
        register(offline)
        with psycopg.connect(registry.dsn) as db:
            db.execute(
                "UPDATE ac_nodes SET last_seen=clock_timestamp()-interval '60 seconds' WHERE node_id=%s",
                (offline,),
            )

        def submit(_: int) -> int:
            return int(
                client.put(
                    path, headers=operator, content=request.model_dump_json()
                ).status_code
            )

        with ThreadPoolExecutor(2) as pool:
            assert list(pool.map(submit, range(2))) == [204, 204]
        register(offline)
        assert submit(0) == 204
        conflict = request.model_dump(mode="json")
        conflict["origin"]["issue_url"] = "https://github.com/owner/sandbox/issues/3"
        assert client.put(path, headers=operator, json=conflict).status_code == 409
        assert client.get(status_path, headers=reader).status_code == 401
        candidates = client.get(status_path, headers=operator).json()
        workspace = f"workspace-{online}"
        assert candidates["origin"] == request.origin.model_dump(mode="json")
        assert candidates["jobs"][workspace]["node_id"] == str(online)
        assert set(candidates["jobs"]) == {"review", workspace}
        assert "manifest" not in candidates
        restarted = Registry(registry.dsn)
        restarted.advance_workflow()
        review = restarted.claim_worker_job(online, "review", structured=True)
        check = restarted.claim(online)
        assert review is not None and review["id"] == uuid5(run, "review")
        assert "origin" not in review and "issue_url" not in review["request"]
        assert check is not None and check["id"] == uuid5(run, workspace)
        assert restarted.claim(offline) is None
        assert restarted.finish_worker_job(
            online,
            review["id"],
            JobResult(
                protocol_version="1",
                attempt=review["attempt"],
                output='{"summary":"Reviewed","findings":[],"limitations":[]}',
            ),
            "review",
        )
        assert restarted.finish(
            online,
            check["id"],
            WorkspaceResult(
                protocol_version="1", attempt=check["attempt"], available_bytes=0
            ),
        )
        restarted.advance_workflow()
        final = client.get(status_path, headers=operator).json()
        assert final["states"] == {"review": "succeeded", workspace: "succeeded"}
        assert final["finished_at"] is not None and submit(0) == 204
        (dashboard_run,) = client.get("/v1/activity", headers=reader).json()[
            "issue_runs"
        ]
        assert dashboard_run["provider"] == provider and dashboard_run["number"] == "2"
        assert dashboard_run["jobs"]["review"]["node_id"] == str(online)
        assert dashboard_run["states"] == final["states"]
        assert (
            "https://" not in json.dumps(dashboard_run)
            and "manifest" not in dashboard_run
        )
        events = client.get(
            "/v1/events", headers=reader, params={"job_id": str(check["id"])}
        ).json()
        assert [event["status"] for event in events] == [
            "succeeded",
            "running",
            "pending",
        ]


def test_attempt_history_migrates_existing_jobs(registry: Registry) -> None:
    registry.migrate()
    job_id = uuid4()
    with psycopg.connect(registry.dsn) as db:
        db.execute("DROP TABLE ac_worker_attempts")
        db.execute("DROP TABLE ac_events")
        db.execute("ALTER TABLE ac_nodes DROP COLUMN observed_online")
        db.execute("DROP INDEX ac_workspace_event_due, ac_worker_event_due")
        db.execute("DROP TABLE ac_integration_profiles")
        db.execute("ALTER TABLE ac_workspace_jobs DROP COLUMN hold_seconds")
        db.execute("DELETE FROM ac_schema WHERE version IN (9,10,11,12)")
        db.execute(
            """INSERT INTO ac_review_jobs (id,request,finished_at,output)
               VALUES (%s,'{}',clock_timestamp(),'legacy result')""",
            (job_id,),
        )
    registry.migrate()
    registry.migrate()
    job = registry.worker_job(job_id, "review")
    assert job is not None
    assert job["output"] == "legacy result" and job["attempts"] == []
    assert registry.events(job_id=job_id, node_id=None, before_id=None, limit=10) == []


def test_delayed_workspace_check_is_claimed_only_by_updated_agents(
    registry: Registry, tmp_path: Path
) -> None:
    registry.migrate()
    node, delayed, ordinary = uuid4(), uuid4(), uuid4()
    inventory = discover(tmp_path)
    registry.register(
        Registration(
            protocol_version="1",
            identity=NodeIdentity(
                protocol_version="1",
                node_id=node,
                hostname="fixture",
                os="linux",
                architecture="x86_64",
                agent_version="test",
            ),
            hardware=inventory.hardware,
            runtimes=inventory.runtimes,
            snapshot=inventory.snapshot,
        )
    )
    assert registry.submit(node, delayed, 30)
    assert registry.submit(node, delayed, 30)
    assert not registry.submit(node, delayed)
    assert registry.claim(node) is None
    assert registry.submit(node, ordinary)
    first = registry.claim(node)
    assert first is not None and first["id"] == ordinary and "hold_seconds" not in first
    assert registry.finish(
        node,
        ordinary,
        WorkspaceResult(
            protocol_version="1", attempt=first["attempt"], available_bytes=0
        ),
    )
    second = registry.claim(node, supports_hold=True)
    assert (
        second is not None and second["id"] == delayed and second["hold_seconds"] == 30
    )
    with psycopg.connect(registry.dsn) as db:
        lease = db.execute(
            "SELECT lease_until - clock_timestamp() FROM ac_workspace_jobs WHERE id=%s",
            (delayed,),
        ).fetchone()
    assert lease is not None and timedelta(seconds=45) < lease[0] <= timedelta(
        seconds=60
    )


def test_node_activity_keeps_active_jobs_and_limits_each_nodes_history(
    registry: Registry, tmp_path: Path
) -> None:
    registry.migrate()
    inventory = discover(tmp_path)
    first, second = uuid4(), uuid4()
    for node in (first, second):
        registry.register(
            Registration(
                protocol_version="1",
                identity=NodeIdentity(
                    protocol_version="1",
                    node_id=node,
                    hostname="shared.example",
                    os="linux",
                    architecture="test",
                    agent_version="test",
                ),
                snapshot=inventory.snapshot,
                hardware=inventory.hardware,
                runtimes=inventory.runtimes,
            )
        )
    running = uuid4()
    assert registry.submit_worker_job(
        running, ReviewRequest(protocol_version="1", source="private data"), "review"
    )
    assert registry.claim_worker_job(first, "review") is not None
    with psycopg.connect(registry.dsn) as db:
        db.execute(
            """INSERT INTO ac_review_jobs (id,node_id,kind,request,finished_at,output)
               SELECT gen_random_uuid(),%s,'review','{}',clock_timestamp(),'private output'
               FROM generate_series(1,11)""",
            (first,),
        )
        db.execute(
            """INSERT INTO ac_review_jobs (id,node_id,kind,request,finished_at)
               VALUES (gen_random_uuid(),%s,'compose','{}',clock_timestamp())""",
            (second,),
        )
    activity = registry.activity()
    assert all(job["id"] != running for job in activity["reviews"])
    jobs = activity["node_jobs"]
    first_jobs = [job for job in jobs if job["node_id"] == first]
    assert [job["status"] for job in first_jobs] == ["running"] + ["succeeded"] * 3
    assert first_jobs[0]["id"] == running and first_jobs[0]["ended_at"] is None
    assert set(first_jobs[0]) == {
        "id",
        "node_id",
        "kind",
        "created_at",
        "ended_at",
        "retry_at",
        "status",
    }
    (compose,) = [job for job in jobs if job["node_id"] == second]
    assert compose["kind"] == "compose" and compose["status"] == "failed"


def test_registry_jobs_auth_and_recovery(registry: Registry, tmp_path: Path) -> None:
    node = uuid4()
    other = uuid4()
    policy = Access(
        reader=digest("read"),
        operator=digest("dispatch"),
        nodes={node: digest("node"), other: digest("other")},
        review_workers={node: digest("review")},
        compose_workers={"sample": {node: digest("compose")}},
        inference_workers={"small": {node: digest("inference")}},
    )
    read = {"Authorization": "Bearer read"}
    owner = {"Authorization": "Bearer node"}
    dispatch = {"Authorization": "Bearer dispatch"}
    base = f"/v1/nodes/{node}"
    inventory = discover(tmp_path)
    reg = Registration(
        protocol_version="1",
        identity=NodeIdentity(
            protocol_version="1",
            node_id=node,
            hostname="test.example",
            os="linux",
            architecture="test",
            agent_version="test",
        ),
        snapshot=inventory.snapshot,
        hardware=inventory.hardware,
        runtimes=inventory.runtimes,
    )
    with TestClient(create_app(registry, policy)) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/v1/nodes").status_code == 401
        assert client.get("/v1/nodes", headers=owner).status_code == 401
        assert client.get("/v1/dashboard-access").json() == {"local": False}
        assert (
            client.put(
                base + "/registration", headers=read, content=reg.model_dump_json()
            ).status_code
            == 401
        )
        assert (
            client.put(base + "/registration", headers=owner, json={}).status_code
            == 422
        )
        assert (
            client.put(
                base + "/registration", headers=owner, content=b" " * 1048577
            ).status_code
            == 413
        )
        assert (
            client.put(
                f"/v1/nodes/{other}/registration",
                headers={"Authorization": "Bearer other"},
                content=reg.model_dump_json(),
            ).status_code
            == 403
        )
        assert (
            client.put(
                base + "/registration", headers=owner, content=reg.model_dump_json()
            ).status_code
            == 204
        )
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(registry.register, [reg, reg]))
        assert len(client.get("/v1/nodes", headers=read).json()) == 1
        assert client.get(base, headers=read).json()["online"]
        with psycopg.connect(registry.dsn) as db:
            db.execute("UPDATE ac_nodes SET last_seen=now()-interval '31 seconds'")
        registry.reconcile_activity()
        registry.reconcile_activity()
        assert not client.get(base, headers=read).json()["online"]
    with TestClient(create_app(registry, policy)) as client:
        assert not client.get(base, headers=read).json()["online"]
        beat = {
            "protocol_version": "1",
            "node_id": str(node),
            "snapshot": inventory.snapshot.model_dump(mode="json"),
        }
        assert (
            client.post(base + "/heartbeat", headers=owner, json=beat).status_code
            == 204
        )
        assert client.get(base, headers=read).json()["online"]
        node_events = client.get(
            "/v1/events", headers=read, params={"node_id": str(node)}
        ).json()
        assert [event["status"] for event in node_events] == [
            "online",
            "offline",
            "online",
        ]
        assert all(
            event["kind"] == "node" and event["job_id"] is None for event in node_events
        )
        job = uuid4()
        path = base + f"/workspace-checks/{job}"
        assert client.get("/v1/activity").status_code == 401
        assert client.get("/v1/activity", headers=owner).status_code == 401
        assert client.get("/v1/activity", headers=dispatch).status_code == 401
        assert client.get("/v1/activity", headers=read).json() == {
            "active_by_node": [],
            "recent": [],
            "reviews": [],
            "compose": [],
            "inference": [],
            "node_jobs": [],
            "issue_runs": [],
        }
        assert client.put(path, headers=read).status_code == 401
        for _ in range(2):
            assert client.put(path, headers=dispatch).status_code == 204
        assert registry.claim(other) is None
        with ThreadPoolExecutor(2) as pool:
            claims = list(pool.map(registry.claim, [node, node]))
        assert claims.count(None) == 1
        old = next(c for c in claims if c is not None)
        active = client.get("/v1/activity", headers=read).json()
        assert active["active_by_node"] == [
            {"node_id": str(node), "running": 1, "pending": 0}
        ]
        (workspace_activity,) = active["node_jobs"]
        assert workspace_activity["kind"] == "workspace"
        assert workspace_activity["id"] == str(job)
        with psycopg.connect(registry.dsn) as db:
            db.execute("UPDATE ac_workspace_jobs SET lease_until=now()")
        registry.reconcile_activity()
        registry.reconcile_activity()
        before_retry = client.get(
            "/v1/events", headers=read, params={"job_id": str(job)}
        ).json()
        assert [entry["status"] for entry in before_retry] == [
            "pending",
            "expired",
            "running",
            "pending",
        ]
        assert client.get("/v1/activity", headers=read).json()["active_by_node"] == [
            {"node_id": str(node), "running": 0, "pending": 1}
        ]
        new = client.post(base + "/workspace-checks/claim", headers=owner).json()
        assert str(old["attempt"]) != new["attempt"]
        result = {
            "protocol_version": "1",
            "available_bytes": 0,
            "attempt": str(old["attempt"]),
        }
        assert (
            client.post(path + "/result", headers=owner, json=result).status_code == 409
        )
        result["attempt"] = new["attempt"]
        with (
            patch.object(
                Registry, "_event", side_effect=RuntimeError("event write failed")
            ),
            pytest.raises(RuntimeError, match="event write failed"),
        ):
            client.post(path + "/result", headers=owner, json=result)
        assert (
            client.get(f"/v1/workspace-checks/{job}", headers=read).json()["status"]
            == "running"
        )
        assert (
            client.post(path + "/result", headers=owner, json=result).status_code == 204
        )
        assert (
            client.post(path + "/result", headers=owner, json=result).status_code == 409
        )
        assert (
            client.get(f"/v1/workspace-checks/{job}", headers=read).json()["status"]
            == "succeeded"
        )
        assert registry.claim(node) is None
        activity = client.get("/v1/activity", headers=read)
        assert activity.headers["Cache-Control"] == "no-store"
        assert activity.json()["active_by_node"] == []
        recent = activity.json()["recent"]
        assert len(recent) == 1
        assert recent[0]["id"] == str(job)
        assert recent[0]["hostname"] == "test.example"
        assert recent[0]["status"] == "succeeded"
        assert recent[0]["available_bytes"] == 0
        assert "attempt" not in recent[0]
        events = client.get("/v1/events", headers=read, params={"job_id": str(job)})
        assert events.headers["Cache-Control"] == "no-store"
        assert [entry["status"] for entry in events.json()][::-1] == [
            "pending",
            "running",
            "expired",
            "pending",
            "running",
            "succeeded",
        ]
        assert all(
            "attempt" not in entry and "output" not in entry for entry in events.json()
        )
        assert (
            client.get(
                "/v1/events",
                headers=read,
                params={"job_id": str(job), "kind": "review"},
            ).json()
            == []
        )
        before_id = events.json()[0]["id"]
        previous_page = client.get(
            "/v1/events",
            headers=read,
            params={"job_id": str(job), "before_id": before_id, "limit": 2},
        )
        assert [item["status"] for item in previous_page.json()] == [
            "running",
            "pending",
        ]

        review_id = uuid4()
        review_path = f"/v1/reviews/{review_id}"
        document = {
            "protocol_version": "1",
            "source": "private sample",
            "effort": "low",
        }
        assert client.put(review_path, headers=read, json=document).status_code == 401
        assert (
            client.put(review_path, headers=dispatch, json=document).status_code == 204
        )
        assert (
            client.put(review_path, headers=dispatch, json=document).status_code == 204
        )
        assert client.get(review_path, headers=read).status_code == 401
        assert client.post(base + "/reviews/claim", headers=owner).status_code == 401
        assert (
            client.get("/v1/activity", headers=read).json()["reviews"][0]["status"]
            == "pending"
        )
        config = ReviewConfig.model_validate(
            {
                "url": "https://example.test",
                "ca_file": "/unused",
                "token": "review",
                "node_id": node,
            }
        )
        with patch(
            "agentcluster.review_worker.run_review",
            return_value='{"result":"Sample result","usage":{"input_tokens":0,"output_tokens":12}}',
        ):
            client.headers["Authorization"] = "Bearer review"
            run_once(client, config, Path("/unused"), "sonnet")
            del client.headers["Authorization"]
        completed = client.get(review_path, headers=dispatch).json()
        assert (
            completed["status"] == "succeeded"
            and completed["output"] == "Sample result"
        )
        (attempt,) = completed["attempts"]
        assert attempt["usage"] == {"input_tokens": 0, "output_tokens": 12}
        assert attempt["node_id"] == str(node)
        assert attempt["failure_reason"] is None
        summary = client.get("/v1/activity", headers=read).json()["reviews"][0]
        assert summary["status"] == "succeeded"
        assert "source" not in summary and "output" not in summary
        assert "attempts" not in summary

        diff_path = f"/v1/reviews/{uuid4()}"
        assert (
            client.put(
                diff_path, headers=dispatch, json=document | {"structured": True}
            ).status_code
            == 422
        )
        diff_source = json.dumps(
            {
                "base_commit": "a" * 40,
                "head_commit": "b" * 40,
                "acceptance_criteria": "AC1",
                "api_contract": "",
                "diff": "+sample",
            }
        )
        assert (
            client.put(
                diff_path,
                headers=dispatch,
                json=document | {"structured": True, "source": diff_source},
            ).status_code
            == 204
        )
        review_headers = {"Authorization": "Bearer review"}
        assert (
            client.post(base + "/reviews/claim", headers=review_headers).json() is None
        )
        with patch(
            "agentcluster.review_worker.run_review",
            return_value='{"structured_output":{"summary":"Reviewed","findings":[],"limitations":[]}}',
        ) as model:
            client.headers.update(review_headers)
            run_once(client, config, Path("/unused"), "sonnet")
            del client.headers["Authorization"]
        report_job = client.get(diff_path, headers=dispatch).json()
        assert report_job["status"] == "succeeded"
        assert json.loads(report_job["output"])["findings"] == []
        assert "--json-schema" in model.call_args.args[0]
        assert any(
            detail["id"] == diff_path.rsplit("/", 1)[-1]
            and detail["kind"] == "diff_review"
            for detail in client.get("/v1/activity", headers=read).json()["node_jobs"]
        )

        deferred_id = uuid4()
        deferred_path = f"/v1/reviews/{deferred_id}"
        assert (
            client.put(deferred_path, headers=dispatch, json=document).status_code
            == 204
        )
        with patch(
            "agentcluster.review_worker.run_review",
            side_effect=ClaudeQuotaError(datetime.now(UTC) + timedelta(hours=1)),
        ):
            client.headers["Authorization"] = "Bearer review"
            run_once(client, config, Path("/unused"), "sonnet")
            del client.headers["Authorization"]
        deferred = client.get(deferred_path, headers=dispatch).json()
        assert deferred["status"] == "deferred"
        assert (
            deferred["failure_reason"] == "quota_limit" and deferred["retry_count"] == 1
        )
        assert any(
            detail["id"] == str(deferred_id)
            and detail["status"] == "deferred"
            and detail["retry_at"] == deferred["retry_at"]
            for detail in client.get("/v1/activity", headers=read).json()["node_jobs"]
        )
        waiting_id = uuid4()
        assert (
            client.put(
                f"/v1/reviews/{waiting_id}", headers=dispatch, json=document
            ).status_code
            == 204
        )
        restarted = Registry(registry.dsn)
        restarted.migrate()
        assert restarted.claim_worker_job(node, "review") is None
        with psycopg.connect(registry.dsn) as db:
            db.execute("UPDATE ac_review_cooldowns SET until_at=clock_timestamp()")
        unblocked = restarted.claim_worker_job(node, "review")
        assert unblocked is not None and unblocked["id"] == waiting_id
        with psycopg.connect(registry.dsn) as db:
            db.execute(
                "UPDATE ac_review_jobs SET lease_until=clock_timestamp() WHERE id=%s",
                (waiting_id,),
            )
            db.execute(
                "UPDATE ac_review_jobs SET retry_at=clock_timestamp() WHERE id=%s",
                (deferred_id,),
            )
        restarted.reconcile_activity()
        restarted.reconcile_activity()
        expired = client.get(
            "/v1/events", headers=read, params={"job_id": str(waiting_id)}
        ).json()
        assert [item["status"] for item in expired] == ["expired", "running", "pending"]
        with patch(
            "agentcluster.review_worker.run_review",
            return_value='{"result":"Recovered"}',
        ):
            client.headers["Authorization"] = "Bearer review"
            run_once(client, config, Path("/unused"), "sonnet")
            del client.headers["Authorization"]
        recovered = client.get(deferred_path, headers=dispatch).json()
        assert recovered["status"] == "succeeded" and recovered["output"] == "Recovered"
        assert recovered["retry_count"] == 1 and recovered["retry_at"] is None
        quota_attempt, recovery_attempt = recovered["attempts"]
        assert quota_attempt["failure_reason"] == "quota_limit"
        assert quota_attempt["usage"] is None and recovery_attempt["usage"] is None
        assert quota_attempt["attempt"] != recovery_attempt["attempt"]
        retry_events = client.get(
            "/v1/events", headers=read, params={"job_id": str(deferred_id)}
        ).json()
        assert [item["status"] for item in retry_events][::-1] == [
            "pending",
            "running",
            "deferred",
            "pending",
            "running",
            "succeeded",
        ]
        assert (
            retry_events[3]["reason"] == "quota_limit"
            and retry_events[3]["retry_at"] is not None
        )

        run_id = uuid4()
        run_path = f"/v1/workflows/{run_id}"
        manifest = {
            "steps": [
                {"name": "first", "kind": "review", "request": document},
                {
                    "name": "next",
                    "kind": "review",
                    "needs": ["first"],
                    "request": document,
                },
            ]
        }
        assert client.put(run_path, headers=read, json=manifest).status_code == 401
        assert client.put(run_path, headers=dispatch, json=manifest).status_code == 204
        restarted.advance_workflow()
        with patch(
            "agentcluster.review_worker.run_review",
            return_value='{"result":"Workflow reviewed"}',
        ):
            for _ in range(2):
                client.headers["Authorization"] = "Bearer review"
                run_once(client, config, Path("/unused"), "sonnet")
                del client.headers["Authorization"]
                Registry(registry.dsn).advance_workflow()
        finished = client.get(run_path, headers=dispatch).json()
        assert finished["states"] == {"first": "succeeded", "next": "succeeded"}
        assert finished["finished_at"] is not None

        inference_path = f"/v1/inference/{uuid4()}"
        inference = {
            "protocol_version": "1",
            "model": "small",
            "prompt": "private sample",
            "max_tokens": 24,
        }
        assert (
            client.put(inference_path, headers=read, json=inference).status_code == 401
        )
        assert (
            client.put(
                inference_path, headers=dispatch, json=inference | {"model": "missing"}
            ).status_code
            == 503
        )
        assert (
            client.put(inference_path, headers=dispatch, json=inference).status_code
            == 204
        )
        assert (
            client.post(
                base + "/inference/missing/claim",
                headers={"Authorization": "Bearer inference"},
            ).status_code
            == 401
        )
        inference_config = InferenceConfig.model_validate(
            {
                "url": "https://example.test",
                "ca_file": "/unused",
                "token": "inference",
                "node_id": node,
                "model": "small",
                "runtime_model": "example:tiny",
            }
        )

        def runtime(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/generate":
                assert json.loads(req.content)["model"] == "example:tiny"
                return httpx.Response(
                    200,
                    json={
                        "model": "example:tiny",
                        "done": True,
                        "response": "sample result",
                    },
                )
            return httpx.Response(
                200, json={"models": [{"name": "example:tiny", "size_vram": 4096}]}
            )

        with httpx.Client(
            transport=httpx.MockTransport(runtime), base_url="http://127.0.0.1"
        ) as engine:
            client.headers["Authorization"] = "Bearer inference"
            run_inference(client, engine, inference_config)
            del client.headers["Authorization"]
        assert client.get(inference_path, headers=read).status_code == 401
        response = client.get(inference_path, headers=dispatch).json()
        assert response["status"] == "succeeded"
        assert json.loads(response["output"]) == {
            "text": "sample result",
            "vram_bytes": 4096,
        }

        check_id = uuid4()
        check_path = f"/v1/compose-checks/{check_id}"
        compose = {"protocol_version": "1", "repository": "sample", "commit": "a" * 40}
        assert client.put(check_path, headers=read, json=compose).status_code == 401
        assert (
            client.put(
                check_path, headers=dispatch, json=compose | {"repository": "missing"}
            ).status_code
            == 503
        )
        assert client.put(check_path, headers=dispatch, json=compose).status_code == 204
        assert (
            client.post(
                base + "/compose-checks/sample/claim", headers=owner
            ).status_code
            == 401
        )
        assert (
            client.post(
                base + "/compose-checks/missing/claim",
                headers={"Authorization": "Bearer compose"},
            ).status_code
            == 401
        )
        compose_config = ComposeConfig.model_validate(
            {
                "url": "https://example.test",
                "ca_file": "/unused",
                "token": "compose",
                "node_id": node,
                "repository": "sample",
                "checkout": "/checkout",
                "image": "fixed",
                "socket": "/unused",
            }
        )
        with patch("agentcluster.compose_worker.check") as check:
            client.headers["Authorization"] = "Bearer compose"
            run_compose(client, compose_config)
            del client.headers["Authorization"]
        check.assert_called_once_with(Path("/checkout"), "a" * 40, "fixed", 300)
        assert client.get(check_path, headers=dispatch).json()["status"] == "succeeded"
        assert client.get(check_path, headers=read).status_code == 401
        assert (
            client.get(f"/v1/reviews/{check_id}", headers=dispatch).status_code == 404
        )
        assert (
            client.get("/v1/activity", headers=read).json()["compose"][0]["status"]
            == "succeeded"
        )

        # A second agent can take work when the first agent's lease expires.
        registry.register(
            reg.model_copy(
                update={"identity": reg.identity.model_copy(update={"node_id": other})}
            )
        )
        automated = uuid4()
        automatic_path = f"/v1/workspace-checks/{automated}"
        assert client.put(automatic_path, headers=read).status_code == 401
        for _ in range(2):
            assert client.put(automatic_path, headers=dispatch).status_code == 204
        assert client.get(automatic_path, headers=read).json()["node_id"] is None
        assert client.get("/v1/activity", headers=read).json()["active_by_node"] == [
            {"node_id": None, "running": 0, "pending": 1}
        ]
        first = registry.claim(node)
        assert first is not None and first["id"] == automated
        next_job = uuid4()
        assert registry.submit_automatic(next_job)
        assert registry.claim(node) is None
        second = registry.claim(other)
        assert second is not None and second["id"] == next_job
        assert (
            client.post(
                f"/v1/workspace-checks/{next_job}/cancel", headers=dispatch
            ).status_code
            == 204
        )
        with psycopg.connect(registry.dsn) as db:
            db.execute(
                "UPDATE ac_nodes SET last_seen=now()-interval '31 seconds' WHERE node_id=%s",
                (node,),
            )
            db.execute(
                "UPDATE ac_workspace_jobs SET lease_until=now() WHERE id=%s",
                (automated,),
            )
        assert registry.claim(node) is None
        assert client.get(automatic_path, headers=read).json()["node_id"] is None
        retried = registry.claim(other)
        assert retried is not None and retried["id"] == automated
        assert first["attempt"] != retried["attempt"]
        result["attempt"] = str(first["attempt"])
        assert (
            client.post(
                base + f"/workspace-checks/{automated}/result",
                headers=owner,
                json=result,
            ).status_code
            == 409
        )
        assert client.post(automatic_path + "/cancel", headers=read).status_code == 401
        assert (
            client.post(automatic_path + "/cancel", headers=dispatch).status_code == 204
        )
        assert client.get(automatic_path, headers=read).json()["status"] == "cancelled"
        result["attempt"] = str(retried["attempt"])
        assert (
            client.post(
                f"/v1/nodes/{other}/workspace-checks/{automated}/result",
                headers={"Authorization": "Bearer other"},
                json=result,
            ).status_code
            == 409
        )


def test_dashboard_network_bypasses_only_read_only_views(registry: Registry) -> None:
    access = Access(reader=digest("read"), operator=digest("write"), nodes={})
    app = create_app(registry, access, IPv4Network("172.31.251.0/24"))
    with TestClient(app, client=("172.31.251.10", 12345)) as local:
        assert local.get("/v1/dashboard-access").json() == {"local": True}
        assert local.get("/v1/nodes").status_code == 200
        assert local.get("/v1/activity").status_code == 200
        assert local.get("/v1/events").status_code == 200
        assert local.get("/v1/integrations").status_code == 401
        assert local.get("/v1/events?limit=201").status_code == 422
        assert (
            local.get(
                "/v1/activity", headers={"Authorization": "Bearer invalid"}
            ).status_code
            == 401
        )
        assert local.get(f"/v1/reviews/{uuid4()}").status_code == 401
        assert local.put(f"/v1/workspace-checks/{uuid4()}").status_code == 401
    with TestClient(app, client=("192.168.52.10", 12345)) as outside:
        assert outside.get("/v1/dashboard-access").json() == {"local": False}
        assert outside.get("/v1/events").status_code == 401
        assert (
            outside.get(
                "/v1/activity", headers={"X-Forwarded-For": "172.31.251.10"}
            ).status_code
            == 401
        )
        assert (
            outside.get(
                "/v1/activity", headers={"Authorization": "Bearer read"}
            ).status_code
            == 200
        )


def test_integration_settings_require_operator_and_survive_controller_restart(
    registry: Registry,
) -> None:
    access = Access(reader=digest("read"), operator=digest("write"), nodes={})
    operator = {"Authorization": "Bearer write"}
    reader = {"Authorization": "Bearer read"}
    github = {"provider": "github", "repository": "owner/sandbox", "effort": "medium"}
    ado = {
        "provider": "ado",
        "organization": "org",
        "project": "Test Project",
        "repository": "sandbox",
        "effort": "low",
    }
    with TestClient(create_app(registry, access)) as client:
        assert client.get("/v1/integrations", headers=operator).json() == {}
        assert client.get("/v1/integrations", headers=reader).status_code == 401
        assert (
            client.put(
                "/v1/integrations/github", headers=reader, json=github
            ).status_code
            == 401
        )
        assert (
            client.put(
                "/v1/integrations/github",
                headers=operator,
                json=github | {"token": "fixture"},
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/v1/integrations/github", headers=operator, json=ado
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/v1/integrations/github", headers=operator, json=github
            ).status_code
            == 204
        )
        assert (
            client.put("/v1/integrations/ado", headers=operator, json=ado).status_code
            == 204
        )
    with TestClient(create_app(Registry(registry.dsn), access)) as client:
        response = client.get("/v1/integrations", headers=operator)
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {
            "github": github | {"organization": None, "project": None},
            "ado": ado,
        }
