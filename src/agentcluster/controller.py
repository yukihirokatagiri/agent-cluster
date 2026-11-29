"""Authenticated node registry and read-only console."""

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from typing import Annotated, Any, Self
from uuid import UUID

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from psycopg import Error as DatabaseError
from pydantic import (
    UUID4,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from starlette.concurrency import run_in_threadpool

from agentcluster.ado_credentials import AdoCredential, AdoCredentialStore
from agentcluster.ado_issue import (
    AdoScopeError,
    AdoTarget,
    ado_client,
    prepare_ado_remote,
    resolve_ado_issue,
    verify_ado_scope,
)
from agentcluster.integrations import IntegrationProfile, Provider
from agentcluster.protocol.v1 import (
    ComposeRequest,
    Heartbeat,
    InferenceRequest,
    JobResult,
    Registration,
    ReviewReport,
    ReviewRequest,
    WorkspaceResult,
)
from agentcluster.registry import EventKind, Registry
from agentcluster.settings_session import COOKIE_NAME, SESSION_SECONDS, SettingsSessions
from agentcluster.workflow import IssueRunRequest, Workflow

# Longer than any agent's interval or retry delay, so the client side is the one
# that normally closes an idle connection. This also helps agents not yet updated.
KEEP_ALIVE_SECONDS = 75

type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Access(BaseModel):
    reader: Digest
    operator: Digest
    nodes: dict[UUID4, Digest]
    review_workers: dict[UUID4, Digest] = Field(default_factory=dict)
    compose_workers: dict[str, dict[UUID4, Digest]] = Field(default_factory=dict)
    inference_workers: dict[str, dict[UUID4, Digest]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def distinct_credentials(self) -> Self:
        compose_tokens = [
            token
            for workers in self.compose_workers.values()
            for token in workers.values()
        ]
        inference_tokens = [
            token
            for workers in self.inference_workers.values()
            for token in workers.values()
        ]
        if (
            len(
                {
                    self.reader,
                    self.operator,
                    *self.nodes.values(),
                    *self.review_workers.values(),
                    *compose_tokens,
                    *inference_tokens,
                }
            )
            != len(self.nodes)
            + len(self.review_workers)
            + len(compose_tokens)
            + len(inference_tokens)
            + 2
        ):
            raise ValueError("each credential must have a unique owner")
        return self


class AdoResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: Annotated[str, Field(max_length=2048)]


class AdoRunRequest(AdoResolveRequest):
    scope: Digest


class SettingsTicket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]


def authorize(request: Request, expected: str | None) -> None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    actual = hashlib.sha256(token.encode()).hexdigest()
    if (
        scheme.lower() != "bearer"
        or not token
        or expected is None
        or not hmac.compare_digest(actual, expected)
    ):
        raise HTTPException(
            401, "invalid credential", headers={"WWW-Authenticate": "Bearer"}
        )


async def payload[T: BaseModel](request: Request, model: type[T]) -> T:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 1024 * 1024:
            raise HTTPException(413, "payload too large")
        raw.extend(chunk)
    try:
        return model.model_validate_json(raw)
    except ValidationError as exc:
        raise HTTPException(422, "invalid node document") from exc


def create_app(
    registry: Registry,
    access: Access,
    dashboard_network: IPv4Network | None = None,
    ado_credentials: AdoCredentialStore | None = None,
    ado_projects: tuple[IntegrationProfile, ...] = (),
) -> FastAPI:
    settings_sessions = SettingsSessions()
    ado_run_lock = asyncio.Lock()
    if len(ado_projects) > 20 or any(
        profile.provider != "ado" for profile in ado_projects
    ):
        raise ValueError("configure up to 20 additional Azure DevOps profiles")
    private_networks = tuple(
        IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    )
    if dashboard_network and not any(
        dashboard_network.subnet_of(network) for network in private_networks
    ):
        raise ValueError("dashboard network must be an RFC 1918 IPv4 range")

    def local_viewer(request: Request) -> bool:
        if dashboard_network is None or request.client is None:
            return False
        try:
            return IPv4Address(request.client.host) in dashboard_network
        except ValueError:
            return False

    def authorize_viewer(request: Request) -> None:
        if "authorization" not in request.headers and local_viewer(request):
            return
        authorize(request, access.reader)

    def require_same_origin(request: Request) -> None:
        if request.url.scheme != "https" or request.headers.get("origin") != str(
            request.base_url
        ).rstrip("/"):
            raise HTTPException(
                403, "settings requests must come from the dashboard origin"
            )

    def authorize_settings(request: Request) -> None:
        if "authorization" in request.headers:
            authorize(request, access.operator)
            return
        session = request.cookies.get(COOKIE_NAME, "")
        if not settings_sessions.valid(session):
            raise HTTPException(401, "settings session required")
        if request.method != "GET":
            require_same_origin(request)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await run_in_threadpool(registry.migrate)

        async def schedule() -> None:
            while True:
                try:
                    await run_in_threadpool(registry.advance_workflow)
                except DatabaseError:
                    logging.warning("Workflow scheduler database request failed")
                try:
                    await run_in_threadpool(registry.reconcile_activity)
                except DatabaseError:
                    logging.warning("Activity reconciliation database request failed")
                await asyncio.sleep(2)

        task = asyncio.create_task(schedule())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.put("/v1/nodes/{node_id}/registration", status_code=204)
    async def register(node_id: UUID, request: Request) -> Response:
        authorize(request, access.nodes.get(node_id))
        data = await payload(request, Registration)
        if data.identity.node_id != node_id:
            raise HTTPException(403, "node identity mismatch")
        await run_in_threadpool(registry.register, data)
        return Response(status_code=204)

    @app.post("/v1/nodes/{node_id}/heartbeat", status_code=204)
    async def heartbeat(node_id: UUID, request: Request) -> Response:
        authorize(request, access.nodes.get(node_id))
        data = await payload(request, Heartbeat)
        if data.node_id != node_id:
            raise HTTPException(403, "node identity mismatch")
        if not await run_in_threadpool(registry.beat, data):
            raise HTTPException(404, "registration required")
        return Response(status_code=204)

    @app.get("/v1/nodes")
    def nodes(request: Request) -> list[dict[str, Any]]:
        authorize_viewer(request)
        return registry.nodes()

    @app.get("/v1/nodes/{node_id}")
    def detail(node_id: UUID, request: Request) -> dict[str, Any]:
        authorize(request, access.reader)
        rows = registry.nodes(node_id)
        if not rows:
            raise HTTPException(404, "unknown node")
        return rows[0]

    @app.put("/v1/nodes/{node_id}/workspace-checks/{job_id}", status_code=204)
    def submit(node_id: UUID, job_id: UUID, request: Request) -> Response:
        authorize(request, access.operator)
        if not registry.submit(node_id, job_id):
            raise HTTPException(409, "unknown node or job ID conflict")
        return Response(status_code=204)

    @app.post("/v1/nodes/{node_id}/workspace-checks/claim")
    def claim(
        node_id: UUID, request: Request, supports_hold: bool = False
    ) -> dict[str, Any] | None:
        authorize(request, access.nodes.get(node_id))
        return registry.claim(node_id, supports_hold)

    @app.post("/v1/nodes/{node_id}/workspace-checks/{job_id}/result", status_code=204)
    async def finish(node_id: UUID, job_id: UUID, request: Request) -> Response:
        authorize(request, access.nodes.get(node_id))
        result = await payload(request, WorkspaceResult)
        if not await run_in_threadpool(registry.finish, node_id, job_id, result):
            raise HTTPException(409, "inactive attempt")
        return Response(status_code=204)

    @app.get("/v1/workspace-checks/{job_id}")
    def job(job_id: UUID, request: Request) -> dict[str, Any]:
        authorize(request, access.reader)
        entry = registry.job(job_id)
        if entry is None:
            raise HTTPException(404, "unknown job")
        return entry

    @app.put("/v1/workspace-checks/{job_id}", status_code=204)
    def submit_automatic(job_id: UUID, request: Request) -> Response:
        authorize(request, access.operator)
        if not registry.submit_automatic(job_id):
            raise HTTPException(409, "job ID conflict")
        return Response(status_code=204)

    @app.post("/v1/workspace-checks/{job_id}/cancel", status_code=204)
    def cancel(job_id: UUID, request: Request) -> Response:
        authorize(request, access.operator)
        if not registry.cancel(job_id):
            raise HTTPException(409, "job cannot be cancelled")
        return Response(status_code=204)

    @app.get("/v1/activity")
    def activity(
        request: Request, response: Response
    ) -> dict[str, list[dict[str, Any]]]:
        authorize_viewer(request)
        response.headers["Cache-Control"] = "no-store"
        return registry.activity()

    @app.get("/v1/events")
    def activity_events(
        request: Request,
        response: Response,
        node_id: UUID | None = None,
        job_id: UUID | None = None,
        kind: EventKind | None = None,
        before_id: Annotated[int | None, Query(gt=0, le=(1 << 63) - 1)] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
    ) -> list[dict[str, Any]]:
        authorize_viewer(request)
        response.headers["Cache-Control"] = "no-store"
        return registry.events(
            node_id=node_id, job_id=job_id, before_id=before_id, limit=limit, kind=kind
        )

    @app.get("/v1/dashboard-access")
    def dashboard_access(request: Request, response: Response) -> dict[str, bool]:
        response.headers["Cache-Control"] = "no-store"
        return {"local": local_viewer(request)}

    @app.get("/v1/integrations")
    def integration_profiles(
        request: Request, response: Response
    ) -> dict[str, IntegrationProfile]:
        authorize_settings(request)
        response.headers["Cache-Control"] = "no-store"
        return registry.integration_profiles()

    @app.put("/v1/integrations/{provider}", status_code=204)
    async def save_integration(provider: Provider, request: Request) -> Response:
        authorize_settings(request)
        profile = await payload(request, IntegrationProfile)
        if profile.provider != provider:
            raise HTTPException(422, "integration provider mismatch")
        await run_in_threadpool(registry.save_integration_profile, provider, profile)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @app.post("/v1/integrations/session-ticket")
    def issue_settings_ticket(request: Request, response: Response) -> dict[str, str]:
        authorize(request, access.operator)
        response.headers["Cache-Control"] = "no-store"
        return {"ticket": settings_sessions.issue_ticket()}

    @app.post("/v1/integrations/session", status_code=204)
    async def open_settings_session(request: Request) -> Response:
        require_same_origin(request)
        document = await payload(request, SettingsTicket)
        session = settings_sessions.exchange(document.ticket)
        if session is None:
            raise HTTPException(401, "invalid or expired settings ticket")
        settings_sessions.revoke(request.cookies.get(COOKIE_NAME, ""))
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
        response.set_cookie(
            COOKIE_NAME,
            session,
            max_age=SESSION_SECONDS,
            path="/v1/integrations",
            secure=True,
            httponly=True,
            samesite="strict",
        )
        return response

    @app.delete("/v1/integrations/session", status_code=204)
    def close_settings_session(request: Request) -> Response:
        require_same_origin(request)
        settings_sessions.revoke(request.cookies.get(COOKIE_NAME, ""))
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
        response.delete_cookie(
            COOKIE_NAME,
            path="/v1/integrations",
            secure=True,
            httponly=True,
            samesite="strict",
        )
        return response

    def ado_profile() -> IntegrationProfile:
        profile = registry.integration_profiles().get("ado")
        if profile is None:
            raise HTTPException(409, "configure the Azure DevOps profile first")
        return profile

    def ado_run_projects() -> dict[str, tuple[IntegrationProfile, AdoCredentialStore]]:
        if ado_credentials is None:
            return {}
        default = registry.integration_profiles().get("ado")
        projects: dict[str, tuple[IntegrationProfile, AdoCredentialStore]] = {}
        profiles = ((default,) if default else ()) + ado_projects
        for profile in profiles:
            scope = hashlib.sha256(
                json.dumps(ado_credentials.scope(profile)).encode()
            ).hexdigest()
            store = (
                ado_credentials
                if profile is default
                else AdoCredentialStore(
                    ado_credentials.path.with_name(f"ado-{scope}.json")
                )
            )
            projects.setdefault(scope, (profile, store))
        return projects

    def ado_run_project(scope: str) -> tuple[IntegrationProfile, AdoCredentialStore]:
        project = ado_run_projects().get(scope)
        if project is None:
            raise HTTPException(404, "unknown Azure DevOps project scope")
        return project

    async def ado_credential_payload(request: Request) -> AdoCredential:
        try:
            return await payload(request, AdoCredential)
        except HTTPException as exc:
            if exc.status_code != 422:
                raise
            raise HTTPException(422, {"code": "invalid_pat"}) from exc

    def verify_ado_credential(
        profile: IntegrationProfile, credential: SecretStr
    ) -> None:
        try:
            with ado_client(credential.get_secret_value()) as client:
                verify_ado_scope(client, profile)
        except AdoScopeError as exc:
            raise HTTPException(
                502 if (exc.status or 0) >= 500 else 422,
                {"code": "ado_scope", "area": exc.area, "upstream_status": exc.status},
            ) from exc
        except httpx.RequestError as exc:
            raise HTTPException(502, "could not reach Azure DevOps") from exc

    @app.get("/v1/integrations/ado/credential")
    def ado_credential_status(request: Request, response: Response) -> dict[str, bool]:
        authorize_settings(request)
        response.headers["Cache-Control"] = "no-store"
        profile = registry.integration_profiles().get("ado")
        return {
            "available": ado_credentials is not None,
            "configured": bool(
                ado_credentials and profile and ado_credentials.load(profile)
            ),
        }

    @app.put("/v1/integrations/ado/credential", status_code=204)
    async def save_ado_credential(request: Request) -> Response:
        authorize_settings(request)
        if ado_credentials is None:
            raise HTTPException(503, "Azure DevOps credential storage is unavailable")
        credential = await ado_credential_payload(request)

        def verify_and_save(store: AdoCredentialStore) -> None:
            profile = ado_profile()
            verify_ado_credential(profile, credential.pat)
            if ado_profile() != profile:
                raise HTTPException(
                    409, "Azure DevOps settings changed during verification"
                )
            store.save(profile, credential.pat)

        await run_in_threadpool(verify_and_save, ado_credentials)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @app.get("/v1/integrations/ado/projects")
    def list_ado_projects(request: Request, response: Response) -> list[dict[str, Any]]:
        authorize_settings(request)
        response.headers["Cache-Control"] = "no-store"
        projects = ado_run_projects()
        source = next(
            (
                profile
                for profile, store in projects.values()
                if store is ado_credentials and store.load(profile) is not None
            ),
            None,
        )
        result = []
        for scope, (profile, store) in projects.items():
            configured = store.load(profile) is not None
            result.append(
                {
                    "scope": scope,
                    "profile": profile,
                    "configured": configured,
                    "can_reuse": bool(
                        not configured
                        and source
                        and store is not ado_credentials
                        and same_ado_organization(source, profile)
                    ),
                }
            )
        return result

    def same_ado_organization(
        source: IntegrationProfile, target: IntegrationProfile
    ) -> bool:
        return (
            AdoCredentialStore.scope(source)[0] == AdoCredentialStore.scope(target)[0]
        )

    @app.put("/v1/integrations/ado/projects/{scope}/credential", status_code=204)
    async def save_ado_project_credential(scope: str, request: Request) -> Response:
        authorize_settings(request)
        credential = await ado_credential_payload(request)

        def save() -> None:
            profile, store = ado_run_project(scope)
            verify_ado_credential(profile, credential.pat)
            current, current_store = ado_run_project(scope)
            if current != profile or current_store.path != store.path:
                raise HTTPException(409, "Azure DevOps project settings changed")
            store.save(profile, credential.pat)

        await run_in_threadpool(save)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @app.post("/v1/integrations/ado/projects/{scope}/credential/reuse", status_code=204)
    def reuse_ado_credential(scope: str, request: Request) -> Response:
        authorize_settings(request)
        profile, store = ado_run_project(scope)
        source = ado_profile()
        if (
            ado_credentials is None
            or store is ado_credentials
            or not same_ado_organization(source, profile)
        ):
            raise HTTPException(409, "no reusable Azure DevOps PAT for this project")
        credential = ado_credentials.load(source)
        if credential is None or store.load(profile) is not None:
            raise HTTPException(409, "no reusable Azure DevOps PAT for this project")
        verify_ado_credential(profile, credential)
        current, current_store = ado_run_project(scope)
        if (
            current != profile
            or current_store.path != store.path
            or ado_profile() != source
            or ado_credentials.load(source) != credential
        ):
            raise HTTPException(409, "Azure DevOps project settings changed")
        try:
            store.save(profile, credential, replace=False)
        except FileExistsError as exc:
            raise HTTPException(
                409, "Azure DevOps credential was already registered"
            ) from exc
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    def dispatch_issue_run(run_id: UUID, issue: IssueRunRequest) -> None:
        state = registry.submit_issue_run(run_id, issue, list(access.nodes))
        if state == "conflict":
            raise HTTPException(409, "run ID conflict")
        if state == "no_nodes":
            raise HTTPException(503, "no enrolled nodes are online")
        if state == "too_many_nodes":
            raise HTTPException(503, "too many online nodes for one issue run")

    @app.post("/v1/integrations/ado/runs", status_code=202)
    async def run_ado_work_item(
        request: Request, response: Response
    ) -> dict[str, UUID]:
        authorize_settings(request)
        if not access.review_workers:
            raise HTTPException(503, "no review worker is enrolled")
        document = await payload(request, AdoRunRequest)
        if ado_run_lock.locked():
            raise HTTPException(429, "an Azure DevOps run is being prepared")

        def prepare_and_run() -> UUID:
            profile, store = ado_run_project(document.scope)
            credential = store.load(profile)
            if credential is None:
                raise HTTPException(409, "configure the Azure DevOps PAT first")
            try:
                with ado_client(credential.get_secret_value()) as client:
                    target = resolve_ado_issue(
                        client,
                        document.url,
                        f"{profile.organization}/{profile.project}",
                        profile.repository,
                    )
                    run_id, issue = prepare_ado_remote(client, target, profile.effort)
            except ValueError as exc:
                raise HTTPException(422, "invalid Azure DevOps review input") from exc
            except httpx.HTTPStatusError as exc:
                raise HTTPException(
                    502,
                    {"code": "ado_source", "upstream_status": exc.response.status_code},
                ) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(
                    502, "could not read the review source from Azure DevOps"
                ) from exc
            current, current_store = ado_run_project(document.scope)
            if (
                current != profile
                or current_store.path != store.path
                or store.load(profile) != credential
            ):
                raise HTTPException(409, "Azure DevOps project settings changed")
            dispatch_issue_run(run_id, issue)
            return run_id

        async with ado_run_lock:
            run_id = await run_in_threadpool(prepare_and_run)
        response.headers["Cache-Control"] = "no-store"
        return {"run_id": run_id}

    @app.post("/v1/integrations/ado/resolve")
    async def resolve_ado_target(request: Request, response: Response) -> AdoTarget:
        authorize(request, access.operator)
        target = await payload(request, AdoResolveRequest)
        if ado_credentials is None:
            raise HTTPException(503, "Azure DevOps credential storage is unavailable")

        def resolve(store: AdoCredentialStore) -> AdoTarget:
            profile = ado_profile()
            credential = store.load(profile)
            if credential is None:
                raise HTTPException(409, "configure the Azure DevOps PAT first")
            try:
                with ado_client(credential.get_secret_value()) as client:
                    return resolve_ado_issue(
                        client,
                        target.url,
                        f"{profile.organization}/{profile.project}",
                        profile.repository,
                    )
            except ValueError as exc:
                raise HTTPException(
                    422, "Azure DevOps work item or review target is invalid"
                ) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(
                    502, "could not read the review target from Azure DevOps"
                ) from exc

        response.headers["Cache-Control"] = "no-store"
        return await run_in_threadpool(resolve, ado_credentials)

    @app.put("/v1/reviews/{job_id}", status_code=204)
    async def submit_review(job_id: UUID, request: Request) -> Response:
        authorize(request, access.operator)
        if not access.review_workers:
            raise HTTPException(503, "no review worker is enrolled")
        document = await payload(request, ReviewRequest)
        if not await run_in_threadpool(
            registry.submit_worker_job, job_id, document, "review"
        ):
            raise HTTPException(409, "review ID conflict")
        return Response(status_code=204)

    @app.get("/v1/reviews/{job_id}")
    def review(job_id: UUID, request: Request, response: Response) -> dict[str, Any]:
        authorize(request, access.operator)
        response.headers["Cache-Control"] = "no-store"
        result = registry.worker_job(job_id, "review")
        if result is None:
            raise HTTPException(404, "unknown review")
        return result

    @app.get("/v1/integrations/reviews/{job_id}")
    def dashboard_review(
        job_id: UUID, request: Request, response: Response
    ) -> dict[str, Any]:
        authorize_settings(request)
        response.headers["Cache-Control"] = "no-store"
        result = registry.worker_job(job_id, "review")
        if result is None:
            raise HTTPException(404, "unknown review")
        report = None
        if isinstance(output := result.get("output"), str):
            with suppress(ValidationError):
                report = ReviewReport.model_validate_json(output)
        return {"status": result["status"], "report": report}

    @app.post("/v1/nodes/{node_id}/reviews/claim")
    def claim_review(
        node_id: UUID, request: Request, response: Response, structured: bool = False
    ) -> dict[str, Any] | None:
        authorize(request, access.review_workers.get(node_id))
        response.headers["Cache-Control"] = "no-store"
        return registry.claim_worker_job(node_id, "review", structured=structured)

    @app.post("/v1/nodes/{node_id}/reviews/{job_id}/result", status_code=204)
    async def finish_review(node_id: UUID, job_id: UUID, request: Request) -> Response:
        authorize(request, access.review_workers.get(node_id))
        result = await payload(request, JobResult)
        if not await run_in_threadpool(
            registry.finish_worker_job, node_id, job_id, result, "review"
        ):
            raise HTTPException(409, "inactive review attempt")
        return Response(status_code=204)

    @app.put("/v1/compose-checks/{job_id}", status_code=204)
    async def submit_compose(job_id: UUID, request: Request) -> Response:
        authorize(request, access.operator)
        document = await payload(request, ComposeRequest)
        if not access.compose_workers.get(document.repository):
            raise HTTPException(503, "no worker configured for this repository")
        if not await run_in_threadpool(
            registry.submit_worker_job, job_id, document, "compose"
        ):
            raise HTTPException(409, "compose check ID conflict")
        return Response(status_code=204)

    @app.get("/v1/compose-checks/{job_id}")
    def compose_status(
        job_id: UUID, request: Request, response: Response
    ) -> dict[str, Any]:
        authorize(request, access.operator)
        response.headers["Cache-Control"] = "no-store"
        result = registry.worker_job(job_id, "compose")
        if result is None:
            raise HTTPException(404, "unknown compose check")
        return result

    @app.post("/v1/nodes/{node_id}/compose-checks/{repository}/claim")
    def claim_compose(
        node_id: UUID, repository: str, request: Request
    ) -> dict[str, Any] | None:
        authorize(request, access.compose_workers.get(repository, {}).get(node_id))
        return registry.claim_worker_job(node_id, "compose", repository)

    @app.post(
        "/v1/nodes/{node_id}/compose-checks/{repository}/{job_id}/result",
        status_code=204,
    )
    async def finish_compose(
        node_id: UUID, repository: str, job_id: UUID, request: Request
    ) -> Response:
        authorize(request, access.compose_workers.get(repository, {}).get(node_id))
        result = await payload(request, JobResult)
        if not await run_in_threadpool(
            registry.finish_worker_job, node_id, job_id, result, "compose", repository
        ):
            raise HTTPException(409, "inactive compose attempt")
        return Response(status_code=204)

    @app.put("/v1/inference/{job_id}", status_code=204)
    async def submit_inference(job_id: UUID, request: Request) -> Response:
        authorize(request, access.operator)
        document = await payload(request, InferenceRequest)
        if not access.inference_workers.get(document.model):
            raise HTTPException(503, "no local worker is configured for this model")
        if not await run_in_threadpool(
            registry.submit_worker_job, job_id, document, "inference"
        ):
            raise HTTPException(409, "inference ID conflict")
        return Response(status_code=204)

    @app.get("/v1/inference/{job_id}")
    def inference_status(
        job_id: UUID, request: Request, response: Response
    ) -> dict[str, Any]:
        authorize(request, access.operator)
        response.headers["Cache-Control"] = "no-store"
        result = registry.worker_job(job_id, "inference")
        if result is None:
            raise HTTPException(404, "unknown inference job")
        return result

    @app.post("/v1/nodes/{node_id}/inference/{model}/claim")
    def claim_inference(
        node_id: UUID, model: str, request: Request, response: Response
    ) -> dict[str, Any] | None:
        authorize(request, access.inference_workers.get(model, {}).get(node_id))
        response.headers["Cache-Control"] = "no-store"
        return registry.claim_worker_job(node_id, "inference", model)

    @app.post("/v1/nodes/{node_id}/inference/{model}/{job_id}/result", status_code=204)
    async def finish_inference(
        node_id: UUID, model: str, job_id: UUID, request: Request
    ) -> Response:
        authorize(request, access.inference_workers.get(model, {}).get(node_id))
        result = await payload(request, JobResult)
        if not await run_in_threadpool(
            registry.finish_worker_job, node_id, job_id, result, "inference", model
        ):
            raise HTTPException(409, "inactive inference attempt")
        return Response(status_code=204)

    @app.put("/v1/workflows/{run_id}", status_code=204)
    async def submit_workflow(run_id: UUID, request: Request) -> Response:
        authorize(request, access.operator)
        workflow = await payload(request, Workflow)
        if workflow.origin is not None:
            raise HTTPException(422, "issue runs must use the issue-run endpoint")
        for step in workflow.steps:
            if (
                (step.kind == "review" and not access.review_workers)
                or (
                    step.kind == "compose"
                    and not access.compose_workers.get(step.request.repository)
                )
                or (
                    step.kind == "inference"
                    and not access.inference_workers.get(step.request.model)
                )
                or (
                    step.kind == "workspace"
                    and step.request.node_id not in access.nodes
                )
            ):
                raise HTTPException(
                    503, "workflow has a step without a configured worker"
                )
        if not await run_in_threadpool(registry.submit_workflow, run_id, workflow):
            raise HTTPException(409, "workflow ID conflict")
        return Response(status_code=204)

    @app.put("/v1/issue-runs/{run_id}", status_code=204)
    async def submit_issue_run(run_id: UUID, request: Request) -> Response:
        authorize(request, access.operator)
        if not access.review_workers:
            raise HTTPException(503, "no review worker is enrolled")
        issue = await payload(request, IssueRunRequest)
        await run_in_threadpool(dispatch_issue_run, run_id, issue)
        return Response(status_code=204)

    @app.get("/v1/workflows/{run_id}")
    def workflow_status(
        run_id: UUID, request: Request, response: Response
    ) -> dict[str, Any]:
        authorize(request, access.operator)
        response.headers["Cache-Control"] = "no-store"
        run = registry.workflow(run_id)
        if run is None:
            raise HTTPException(404, "unknown workflow")
        return run

    @app.get("/", response_class=HTMLResponse)
    def console() -> HTMLResponse:
        return HTMLResponse(
            Path(__file__).with_name("console.html").read_text(encoding="utf-8"),
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
            },
        )

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--access", required=True, type=Path)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--offline-seconds", type=int, default=30)
    args = parser.parse_args()
    dashboard_network = os.environ.get("DASHBOARD_NETWORK")
    ado_credential_file = os.environ.get("AC_ADO_CREDENTIAL_FILE")
    projects = os.environ.get("AC_ADO_PROJECTS") or "[]"
    ado_projects = TypeAdapter(tuple[IntegrationProfile, ...]).validate_json(projects)
    app = create_app(
        Registry(os.environ.get("DATABASE_URL", ""), args.offline_seconds),
        Access.model_validate_json(args.access.read_bytes()),
        IPv4Network(dashboard_network) if dashboard_network else None,
        AdoCredentialStore(Path(ado_credential_file)) if ado_credential_file else None,
        ado_projects,
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        ssl_certfile=args.cert,
        ssl_keyfile=args.key,
        proxy_headers=False,
        access_log=False,
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
    )


if __name__ == "__main__":
    main()
