"""PostgreSQL registry with transactional schema initialization."""

from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4, uuid5

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from agentcluster.integrations import IntegrationProfile, Provider
from agentcluster.protocol.v1 import (
    ComposeRequest,
    Heartbeat,
    InferenceRequest,
    JobResult,
    Registration,
    ReviewRequest,
    WorkspaceRequest,
    WorkspaceResult,
)
from agentcluster.workflow import (
    MAX_STEPS,
    IssueRunRequest,
    JobRequest,
    JobStep,
    ReviewStep,
    Workflow,
    WorkspaceStep,
    advance,
    settled,
)

type JobKind = Literal["review", "compose", "inference"]
type EventKind = Literal["workspace", "node"] | JobKind
_JOB_SECTION = {"review": "reviews", "compose": "compose", "inference": "inference"}
_LEASE_SECONDS = {"review": 150, "compose": 380, "inference": 100}
_ROUTING_FIELD = {"review": "", "compose": "repository", "inference": "model"}


class Registry:
    def __init__(self, dsn: str, offline_seconds: int = 30) -> None:
        if offline_seconds < 1:
            raise ValueError("offline threshold must be positive")
        self.dsn = dsn
        self.threshold = timedelta(seconds=offline_seconds)

    def migrate(self) -> None:
        with psycopg.connect(self.dsn) as db:
            db.execute("SELECT pg_advisory_xact_lock(510029814)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS ac_schema (version integer PRIMARY KEY)"
            )
            row = db.execute("SELECT max(version) FROM ac_schema").fetchone()
            version = row[0] if row else None
            if version is None:
                db.execute("""CREATE TABLE ac_nodes (
                    node_id uuid PRIMARY KEY, inventory jsonb NOT NULL,
                    snapshot jsonb NOT NULL, ready boolean,
                    last_seen timestamptz NOT NULL DEFAULT clock_timestamp())""")
                db.execute("INSERT INTO ac_schema VALUES (1)")
            if version is None or version == 1:
                db.execute("""CREATE TABLE ac_workspace_jobs (
                    id uuid PRIMARY KEY, node_id uuid NOT NULL REFERENCES ac_nodes,
                    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    attempt uuid, lease_until timestamptz, finished_at timestamptz,
                    available_bytes bigint CHECK (available_bytes >= 0))""")
                db.execute(
                    "CREATE INDEX ac_jobs_pending ON ac_workspace_jobs(node_id,created_at) WHERE finished_at IS NULL"
                )
                db.execute("INSERT INTO ac_schema VALUES (2)")
            if version in (None, 1, 2):
                db.execute("""ALTER TABLE ac_workspace_jobs
                    ALTER COLUMN node_id DROP NOT NULL,
                    ADD COLUMN automatic boolean NOT NULL DEFAULT false,
                    ADD COLUMN cancelled_at timestamptz""")
                db.execute("INSERT INTO ac_schema VALUES (3)")
            if version in (None, 1, 2, 3):
                db.execute("""CREATE TABLE ac_review_jobs (
                    id uuid PRIMARY KEY, request jsonb NOT NULL,
                    node_id uuid REFERENCES ac_nodes, attempt uuid,
                    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    lease_until timestamptz, finished_at timestamptz, output text)""")
                db.execute("INSERT INTO ac_schema VALUES (4)")
            if version in (None, 1, 2, 3, 4):
                db.execute("""ALTER TABLE ac_review_jobs ADD COLUMN kind text NOT NULL
                    DEFAULT 'review' CHECK (kind IN ('review','compose'))""")
                db.execute("INSERT INTO ac_schema VALUES (5)")
            if version in (None, 1, 2, 3, 4, 5):
                db.execute("""ALTER TABLE ac_review_jobs DROP CONSTRAINT ac_review_jobs_kind_check,
                    ADD CONSTRAINT ac_review_jobs_kind_check CHECK (kind IN ('review','compose','inference'))""")
                db.execute("INSERT INTO ac_schema VALUES (6)")
            if version in (None, 1, 2, 3, 4, 5, 6):
                db.execute("""ALTER TABLE ac_review_jobs ADD COLUMN failure_reason text,
                    ADD COLUMN retry_at timestamptz, ADD COLUMN retry_count integer NOT NULL DEFAULT 0""")
                db.execute("""CREATE TABLE ac_review_cooldowns (
                    node_id uuid PRIMARY KEY REFERENCES ac_nodes, until_at timestamptz NOT NULL)""")
                db.execute("INSERT INTO ac_schema VALUES (7)")
            if version in (None, 1, 2, 3, 4, 5, 6, 7):
                db.execute("""CREATE TABLE ac_workflows (
                    id uuid PRIMARY KEY, manifest jsonb NOT NULL, states jsonb NOT NULL,
                    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
                    checked_at timestamptz NOT NULL DEFAULT '-infinity', finished_at timestamptz)""")
                db.execute("INSERT INTO ac_schema VALUES (8)")
            if version in (None, 1, 2, 3, 4, 5, 6, 7, 8):
                db.execute("""CREATE TABLE ac_worker_attempts (
                    attempt uuid PRIMARY KEY, job_id uuid NOT NULL REFERENCES ac_review_jobs,
                    node_id uuid NOT NULL REFERENCES ac_nodes,
                    reported_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    failure_reason text, usage jsonb)""")
                db.execute(
                    "CREATE INDEX ac_worker_attempts_job ON ac_worker_attempts(job_id, reported_at)"
                )
                db.execute("INSERT INTO ac_schema VALUES (9)")
            if version is None or 1 <= version <= 9:
                db.execute("ALTER TABLE ac_nodes ADD COLUMN observed_online boolean")
                db.execute("""CREATE TABLE ac_events (
                    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    kind text NOT NULL, status text NOT NULL,
                    job_id uuid, node_id uuid, attempt uuid, retry_at timestamptz, reason text)""")
                db.execute("CREATE INDEX ac_events_job ON ac_events(job_id,id DESC)")
                db.execute("CREATE INDEX ac_events_node ON ac_events(node_id,id DESC)")
                db.execute("""CREATE UNIQUE INDEX ac_events_attempt_status
                    ON ac_events(kind,job_id,attempt,status) WHERE attempt IS NOT NULL""")
                db.execute("""CREATE UNIQUE INDEX ac_events_retry_status
                    ON ac_events(job_id,retry_at,status) WHERE retry_at IS NOT NULL""")
                db.execute("""CREATE INDEX ac_workspace_event_due ON ac_workspace_jobs(lease_until,id)
                    WHERE finished_at IS NULL AND cancelled_at IS NULL AND attempt IS NOT NULL""")
                db.execute("""CREATE INDEX ac_worker_event_due ON ac_review_jobs((COALESCE(lease_until,retry_at)),id)
                    WHERE finished_at IS NULL""")
                db.execute("INSERT INTO ac_schema VALUES (10)")
            if version is None or 1 <= version <= 10:
                db.execute("""CREATE TABLE ac_integration_profiles (
                    provider text PRIMARY KEY CHECK(provider IN ('github','ado')),
                    settings jsonb NOT NULL)""")
                db.execute("INSERT INTO ac_schema VALUES (11)")
            if version is None or 1 <= version <= 11:
                db.execute("""ALTER TABLE ac_workspace_jobs ADD COLUMN hold_seconds smallint
                    NOT NULL DEFAULT 0 CHECK (hold_seconds BETWEEN 0 AND 60)""")
                db.execute("INSERT INTO ac_schema VALUES (12)")
            elif version != 12:
                raise RuntimeError("unsupported AgentCluster schema version")

    def integration_profiles(self) -> dict[str, IntegrationProfile]:
        with psycopg.connect(self.dsn) as db:
            profiles = db.execute(
                "SELECT provider,settings FROM ac_integration_profiles"
            ).fetchall()
        return {
            provider: IntegrationProfile.model_validate(settings)
            for provider, settings in profiles
        }

    def save_integration_profile(
        self, provider: Provider, settings: IntegrationProfile
    ) -> None:
        with psycopg.connect(self.dsn) as db:
            db.execute(
                """INSERT INTO ac_integration_profiles(provider,settings) VALUES (%s,%s)
                ON CONFLICT(provider) DO UPDATE SET settings=excluded.settings""",
                (provider, Jsonb(settings.model_dump(mode="json"))),
            )

    @staticmethod
    def _event(
        db: psycopg.Connection[Any],
        kind: EventKind,
        status: str,
        *,
        job_id: UUID | None = None,
        node_id: UUID | None = None,
        attempt: UUID | None = None,
        retry_at: datetime | None = None,
        reason: str | None = None,
    ) -> None:
        db.execute(
            """INSERT INTO ac_events(kind,status,job_id,node_id,attempt,retry_at,reason)
                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (kind, status, job_id, node_id, attempt, retry_at, reason),
        )

    def events(
        self,
        *,
        node_id: UUID | None,
        job_id: UUID | None,
        before_id: int | None,
        limit: int,
        kind: EventKind | None = None,
    ) -> list[dict[str, Any]]:
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            return db.execute(
                """SELECT id,occurred_at,kind,status,job_id,node_id,retry_at,reason
                    FROM ac_events WHERE (%s::uuid IS NULL OR node_id=%s)
                    AND (%s::uuid IS NULL OR job_id=%s)
                    AND (%s::text IS NULL OR kind=%s)
                    AND (%s::bigint IS NULL OR id<%s) ORDER BY id DESC LIMIT %s""",
                (
                    node_id,
                    node_id,
                    job_id,
                    job_id,
                    kind,
                    kind,
                    before_id,
                    before_id,
                    limit,
                ),
            ).fetchall()

    def register(self, data: Registration) -> None:
        with psycopg.connect(self.dsn) as db:
            db.execute(
                """INSERT INTO ac_nodes(node_id, inventory, snapshot)
                VALUES (%s,%s,%s) ON CONFLICT(node_id) DO UPDATE SET
                inventory=excluded.inventory, snapshot=excluded.snapshot,
                last_seen=clock_timestamp()""",
                (
                    data.identity.node_id,
                    Jsonb(data.model_dump(mode="json", exclude={"snapshot"})),
                    Jsonb(data.snapshot.model_dump(mode="json")),
                ),
            )
            self._observe_node_online(db, data.identity.node_id)

    def beat(self, data: Heartbeat) -> bool:
        with psycopg.connect(self.dsn) as db:
            result = db.execute(
                """UPDATE ac_nodes SET snapshot=%s, ready=%s,
                last_seen=clock_timestamp() WHERE node_id=%s""",
                (
                    Jsonb(data.snapshot.model_dump(mode="json")),
                    data.ready,
                    data.node_id,
                ),
            )
            if result.rowcount == 1:
                self._observe_node_online(db, data.node_id)
            return result.rowcount == 1

    def _observe_node_online(self, db: psycopg.Connection[Any], node_id: UUID) -> None:
        changed = db.execute(
            """UPDATE ac_nodes SET observed_online=true
               WHERE node_id=%s AND observed_online IS DISTINCT FROM true""",
            (node_id,),
        )
        if changed.rowcount == 1:
            self._event(db, "node", "online", node_id=node_id)

    def nodes(self, node_id: UUID | None = None) -> list[dict[str, Any]]:
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            rows = db.execute(
                """SELECT inventory, snapshot, ready, last_seen,
                last_seen > statement_timestamp() - %s AS online
                FROM ac_nodes WHERE (%s::uuid IS NULL OR node_id=%s) ORDER BY node_id""",
                (self.threshold, node_id, node_id),
            ).fetchall()
        return [{**row.pop("inventory"), **row} for row in rows]

    def reconcile_activity(self) -> None:
        """Record time-driven changes even when no dashboard is polling."""
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            db.execute(
                """WITH changed AS (
                    UPDATE ac_nodes SET observed_online=last_seen > statement_timestamp() - %s
                    WHERE observed_online IS DISTINCT FROM (last_seen > statement_timestamp() - %s)
                    RETURNING node_id,observed_online
                ) INSERT INTO ac_events(kind,status,node_id)
                    SELECT 'node',CASE WHEN observed_online THEN 'online' ELSE 'offline' END,node_id
                    FROM changed""",
                (self.threshold, self.threshold),
            )
            workspace = db.execute("""SELECT id,node_id,attempt,automatic FROM ac_workspace_jobs AS job
                WHERE finished_at IS NULL AND cancelled_at IS NULL AND attempt IS NOT NULL
                AND lease_until <= statement_timestamp()
                AND NOT EXISTS (SELECT FROM ac_events WHERE kind='workspace' AND job_id=job.id
                    AND attempt=job.attempt AND status='expired')
                ORDER BY lease_until,id LIMIT 100 FOR UPDATE SKIP LOCKED""").fetchall()
            for job in workspace:
                self._workspace_expired(
                    db, job["id"], job["node_id"], job["attempt"], job["automatic"]
                )
            worker = db.execute("""SELECT id,kind,node_id,attempt,retry_at FROM ac_review_jobs AS job
                WHERE finished_at IS NULL AND COALESCE(lease_until,retry_at) <= statement_timestamp()
                AND NOT EXISTS (SELECT FROM ac_events WHERE kind=job.kind AND job_id=job.id
                    AND ((status='expired' AND attempt=job.attempt) OR (status='pending' AND retry_at=job.retry_at)))
                ORDER BY COALESCE(lease_until,retry_at),id LIMIT 100 FOR UPDATE SKIP LOCKED""").fetchall()
            for job in worker:
                if job["attempt"] is None:
                    self._event(
                        db,
                        job["kind"],
                        "pending",
                        job_id=job["id"],
                        retry_at=job["retry_at"],
                        reason="quota_limit",
                    )
                else:
                    self._event(
                        db,
                        job["kind"],
                        "expired",
                        job_id=job["id"],
                        node_id=job["node_id"],
                        attempt=job["attempt"],
                        reason="lease_timeout",
                    )

    def submit(self, node_id: UUID, job_id: UUID, hold_seconds: int = 0) -> bool:
        with psycopg.connect(self.dsn) as db:
            inserted = db.execute(
                """INSERT INTO ac_workspace_jobs(id,node_id,hold_seconds) SELECT %s,node_id,%s FROM ac_nodes
                WHERE node_id=%s ON CONFLICT(id) DO NOTHING""",
                (job_id, hold_seconds, node_id),
            )
            if inserted.rowcount == 1:
                self._event(db, "workspace", "pending", job_id=job_id, node_id=node_id)
            return (
                db.execute(
                    "SELECT 1 FROM ac_workspace_jobs WHERE id=%s AND node_id=%s AND NOT automatic AND hold_seconds=%s",
                    (job_id, node_id, hold_seconds),
                ).fetchone()
                is not None
            )

    def claim(
        self, node_id: UUID, supports_hold: bool = False
    ) -> dict[str, Any] | None:
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            # Serialize claims for a node so concurrent requests cannot fill more than one slot.
            eligible = db.execute(
                """SELECT node_id FROM ac_nodes WHERE node_id=%s
                AND last_seen > statement_timestamp() - %s FOR UPDATE""",
                (node_id, self.threshold),
            ).fetchone()
            if eligible is None:
                return None
            claimed = db.execute(
                """WITH candidate AS (SELECT id, node_id, attempt, automatic FROM ac_workspace_jobs
                WHERE (node_id=%s OR automatic) AND finished_at IS NULL AND cancelled_at IS NULL
                AND (hold_seconds=0 OR %s)
                AND (lease_until IS NULL OR lease_until<=clock_timestamp())
                AND NOT EXISTS (SELECT FROM ac_workspace_jobs WHERE node_id=%s
                    AND finished_at IS NULL AND cancelled_at IS NULL AND lease_until>clock_timestamp())
                ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED)
                UPDATE ac_workspace_jobs AS job SET node_id=%s, attempt=%s,
                    lease_until=clock_timestamp()+(30+job.hold_seconds)*interval '1 second'
                FROM candidate WHERE job.id=candidate.id
                RETURNING job.id,job.attempt,candidate.attempt AS prior_attempt,
                    candidate.node_id AS prior_node,candidate.automatic,job.hold_seconds""",
                (node_id, supports_hold, node_id, node_id, uuid4()),
            ).fetchone()
            if claimed is None:
                return None
            if claimed["prior_attempt"] is not None:
                self._workspace_expired(
                    db,
                    claimed["id"],
                    claimed["prior_node"],
                    claimed["prior_attempt"],
                    claimed["automatic"],
                )
            self._event(
                db,
                "workspace",
                "running",
                job_id=claimed["id"],
                node_id=node_id,
                attempt=claimed["attempt"],
            )
            job = {"id": claimed["id"], "attempt": claimed["attempt"]}
            if claimed["hold_seconds"]:
                job["hold_seconds"] = claimed["hold_seconds"]
            return job

    def _workspace_expired(
        self,
        db: psycopg.Connection[Any],
        job_id: UUID,
        node_id: UUID | None,
        attempt: UUID,
        automatic: bool,
    ) -> None:
        self._event(
            db,
            "workspace",
            "expired",
            job_id=job_id,
            node_id=node_id,
            attempt=attempt,
            reason="lease_timeout",
        )
        self._event(
            db,
            "workspace",
            "pending",
            job_id=job_id,
            node_id=None if automatic else node_id,
            attempt=attempt,
            reason="lease_timeout",
        )

    def submit_automatic(self, job_id: UUID) -> bool:
        with psycopg.connect(self.dsn) as db:
            inserted = db.execute(
                "INSERT INTO ac_workspace_jobs(id,automatic) VALUES (%s,true) ON CONFLICT(id) DO NOTHING",
                (job_id,),
            )
            if inserted.rowcount == 1:
                self._event(db, "workspace", "pending", job_id=job_id)
            return (
                db.execute(
                    "SELECT 1 FROM ac_workspace_jobs WHERE id=%s AND automatic",
                    (job_id,),
                ).fetchone()
                is not None
            )

    def cancel(self, job_id: UUID) -> bool:
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            cancelled = db.execute(
                """UPDATE ac_workspace_jobs SET cancelled_at=clock_timestamp()
                   WHERE id=%s AND finished_at IS NULL AND cancelled_at IS NULL
                   RETURNING node_id,attempt,automatic,lease_until<=cancelled_at AS expired""",
                (job_id,),
            ).fetchone()
            if cancelled is None:
                return (
                    db.execute(
                        "SELECT 1 FROM ac_workspace_jobs WHERE id=%s AND cancelled_at IS NOT NULL",
                        (job_id,),
                    ).fetchone()
                    is not None
                )
            if cancelled["expired"] and cancelled["attempt"] is not None:
                self._workspace_expired(
                    db,
                    job_id,
                    cancelled["node_id"],
                    cancelled["attempt"],
                    cancelled["automatic"],
                )
            self._event(
                db,
                "workspace",
                "cancelled",
                job_id=job_id,
                node_id=cancelled["node_id"],
                attempt=cancelled["attempt"],
            )
            return True

    def finish(self, node_id: UUID, job_id: UUID, result: WorkspaceResult) -> bool:
        with psycopg.connect(self.dsn) as db:
            changed = (
                db.execute(
                    """UPDATE ac_workspace_jobs SET finished_at=clock_timestamp(),available_bytes=%s
                WHERE id=%s AND node_id=%s AND attempt=%s AND finished_at IS NULL
                AND cancelled_at IS NULL AND lease_until>clock_timestamp()""",
                    (result.available_bytes, job_id, node_id, result.attempt),
                ).rowcount
                == 1
            )
            if changed:
                self._event(
                    db,
                    "workspace",
                    "failed" if result.available_bytes is None else "succeeded",
                    job_id=job_id,
                    node_id=node_id,
                    attempt=result.attempt,
                )
            return changed

    def job(self, job_id: UUID) -> dict[str, Any] | None:
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            return db.execute(
                """SELECT id, CASE WHEN automatic AND finished_at IS NULL AND cancelled_at IS NULL
                    AND (lease_until IS NULL OR lease_until<=statement_timestamp())
                    THEN NULL ELSE node_id END AS node_id,
                created_at,finished_at,available_bytes,
                CASE WHEN cancelled_at IS NOT NULL THEN 'cancelled'
                WHEN finished_at IS NOT NULL THEN CASE WHEN available_bytes IS NULL THEN 'failed' ELSE 'succeeded' END
                WHEN lease_until>statement_timestamp() THEN 'running' ELSE 'pending' END AS status
                FROM ac_workspace_jobs WHERE id=%s""",
                (job_id,),
            ).fetchone()

    def activity(self) -> dict[str, list[dict[str, Any]]]:
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            active_by_node = db.execute(
                """SELECT CASE WHEN automatic AND (lease_until IS NULL OR
                    lease_until <= transaction_timestamp()) THEN NULL ELSE node_id END AS assigned_node,
                    count(*) FILTER (WHERE lease_until > transaction_timestamp()) AS running,
                    count(*) FILTER (WHERE lease_until IS NULL OR
                        lease_until <= transaction_timestamp()) AS pending
                FROM ac_workspace_jobs WHERE finished_at IS NULL AND cancelled_at IS NULL
                GROUP BY assigned_node"""
            ).fetchall()
            for row in active_by_node:
                row["node_id"] = row.pop("assigned_node")
            recent = db.execute(
                """SELECT job.id, job.node_id, node.inventory->'identity'->>'hostname' AS hostname,
                    COALESCE(job.finished_at,job.cancelled_at) AS finished_at, job.available_bytes,
                    CASE WHEN job.cancelled_at IS NOT NULL THEN 'cancelled'
                         WHEN job.available_bytes IS NULL THEN 'failed' ELSE 'succeeded' END AS status
                FROM ac_workspace_jobs AS job LEFT JOIN ac_nodes AS node ON node.node_id=job.node_id
                WHERE job.finished_at IS NOT NULL OR job.cancelled_at IS NOT NULL
                ORDER BY finished_at DESC, job.id DESC LIMIT 10"""
            ).fetchall()
            worker_jobs = db.execute(
                """SELECT * FROM (SELECT job.id, job.kind,
                    node.inventory->'identity'->>'hostname' AS hostname,
                    job.created_at, job.finished_at, job.failure_reason, job.retry_at,
                    CASE WHEN job.finished_at IS NOT NULL THEN
                            CASE WHEN job.output IS NULL THEN 'failed' ELSE 'succeeded' END
                         WHEN job.retry_at > transaction_timestamp() THEN 'deferred'
                         WHEN job.lease_until <= transaction_timestamp() THEN 'expired'
                         WHEN job.attempt IS NOT NULL THEN 'running' ELSE 'pending' END AS status,
                    row_number() OVER (PARTITION BY kind ORDER BY created_at DESC,id DESC) AS recent_rank
                FROM ac_review_jobs AS job LEFT JOIN ac_nodes AS node ON node.node_id = job.node_id
                ) AS ranked WHERE recent_rank<=10 ORDER BY created_at DESC,id DESC"""
            ).fetchall()
            node_jobs = db.execute(
                """WITH assigned AS (
                    SELECT id, node_id, 'workspace' AS kind, created_at,
                        COALESCE(finished_at,cancelled_at) AS ended_at,
                        NULL::timestamptz AS retry_at,
                        CASE WHEN cancelled_at IS NOT NULL THEN 'cancelled'
                             WHEN finished_at IS NOT NULL THEN
                                 CASE WHEN available_bytes IS NULL THEN 'failed' ELSE 'succeeded' END
                             ELSE 'running' END AS status
                    FROM ac_workspace_jobs
                    WHERE node_id IS NOT NULL AND (finished_at IS NOT NULL OR cancelled_at IS NOT NULL
                        OR lease_until > transaction_timestamp())
                    UNION ALL
                    SELECT id, node_id,
                        CASE WHEN kind='review' AND request ? 'structured' THEN 'diff_review'
                             ELSE kind END, created_at,
                        COALESCE(finished_at,CASE WHEN lease_until <= transaction_timestamp()
                            THEN lease_until END), retry_at,
                        CASE WHEN finished_at IS NOT NULL THEN
                                 CASE WHEN output IS NULL THEN 'failed' ELSE 'succeeded' END
                             WHEN retry_at > transaction_timestamp() THEN 'deferred'
                             WHEN lease_until <= transaction_timestamp() THEN 'expired'
                             ELSE 'running' END
                    FROM ac_review_jobs
                    WHERE node_id IS NOT NULL AND (finished_at IS NOT NULL OR lease_until IS NOT NULL
                        OR retry_at > transaction_timestamp())
                ), ranked AS (
                    SELECT *, row_number() OVER (PARTITION BY node_id, ended_at IS NULL
                        ORDER BY ended_at DESC, created_at DESC, id DESC) AS position
                    FROM assigned
                )
                SELECT id, node_id, kind, created_at, ended_at, retry_at, status
                FROM ranked WHERE ended_at IS NULL OR position <= 3
                ORDER BY node_id, ended_at DESC NULLS FIRST, created_at DESC, id DESC"""
            ).fetchall()
            issue_runs = self._issue_activity(db)
        result: dict[str, list[dict[str, Any]]] = {
            "active_by_node": active_by_node,
            "recent": recent,
            "reviews": [],
            "compose": [],
            "inference": [],
            "node_jobs": node_jobs,
            "issue_runs": issue_runs,
        }
        for job in worker_jobs:
            kind = job.pop("kind")
            job.pop("recent_rank")
            result[_JOB_SECTION[kind]].append(job)
        return result

    @staticmethod
    def _workflow_jobs(run_id: UUID, workflow: Workflow) -> dict[str, dict[str, Any]]:
        return {
            step.name: {
                "id": uuid5(run_id, step.name),
                "kind": step.kind,
                "node_id": step.request.node_id if step.kind == "workspace" else None,
            }
            for step in workflow.steps
        }

    def _issue_activity(self, db: psycopg.Connection[Any]) -> list[dict[str, Any]]:
        runs = db.execute("""SELECT id,manifest::text AS manifest,states,created_at,finished_at
            FROM ac_workflows WHERE jsonb_typeof(manifest->'origin')='object'
            ORDER BY (finished_at IS NULL) DESC,created_at DESC,id DESC LIMIT 10""").fetchall()
        review_ids = []
        results = []
        for run in runs:
            workflow = Workflow.model_validate_json(run.pop("manifest"))
            assert workflow.origin is not None
            source = workflow.origin.issue_url
            provider = {"github.com": "github", "dev.azure.com": "ado"}.get(
                source.host or ""
            )
            number = (source.path or "").rstrip("/").rsplit("/", 1)[-1]
            run["provider"] = provider
            run["number"] = (
                number if provider and number.isascii() and number.isdecimal() else None
            )
            run["jobs"] = self._workflow_jobs(run["id"], workflow)
            review_ids.append(run["jobs"]["review"]["id"])
            results.append(run)
        if results:
            assignments = {
                row["id"]: row["node_id"]
                for row in db.execute(
                    "SELECT id,node_id FROM ac_review_jobs WHERE kind='review' AND id=ANY(%s::uuid[])",
                    (review_ids,),
                )
            }
            for run in results:
                review = run["jobs"]["review"]
                review["node_id"] = assignments.get(review["id"])
        return results

    def submit_worker_job(
        self,
        job_id: UUID,
        request: ReviewRequest | ComposeRequest | InferenceRequest,
        kind: JobKind,
    ) -> bool:
        document = Jsonb(request.model_dump(mode="json", exclude_none=True))
        with psycopg.connect(self.dsn) as db:
            inserted = db.execute(
                "INSERT INTO ac_review_jobs(id,request,kind) VALUES (%s,%s,%s) ON CONFLICT(id) DO NOTHING",
                (job_id, document, kind),
            )
            if inserted.rowcount == 1:
                self._event(db, kind, "pending", job_id=job_id)
            return (
                db.execute(
                    "SELECT 1 FROM ac_review_jobs WHERE id=%s AND request=%s AND kind=%s",
                    (job_id, document, kind),
                ).fetchone()
                is not None
            )

    def claim_worker_job(
        self,
        node_id: UUID,
        kind: JobKind,
        route: str | None = None,
        *,
        structured: bool = False,
    ) -> dict[str, Any] | None:
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            registered = db.execute(
                "SELECT 1 FROM ac_nodes WHERE node_id=%s FOR UPDATE", (node_id,)
            ).fetchone()
            if registered is None:
                return None
            if (
                kind == "review"
                and db.execute(
                    "SELECT 1 FROM ac_review_cooldowns WHERE node_id=%s AND until_at>clock_timestamp()",
                    (node_id,),
                ).fetchone()
            ):
                return None
            claimed = db.execute(
                """WITH candidate AS (SELECT id,retry_at FROM ac_review_jobs WHERE attempt IS NULL AND kind=%s
                    AND (retry_at IS NULL OR retry_at<=clock_timestamp())
                    AND (%s::text IS NULL OR request->>%s::text=%s)
                    AND (%s OR NOT request ? 'structured')
                    AND NOT EXISTS (SELECT FROM ac_review_jobs WHERE node_id=%s
                        AND kind=%s AND finished_at IS NULL AND lease_until>clock_timestamp())
                    ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED)
                UPDATE ac_review_jobs AS job SET node_id=%s, attempt=%s,
                    lease_until=clock_timestamp()+%s, retry_at=NULL, failure_reason=NULL
                FROM candidate WHERE job.id=candidate.id
                RETURNING job.id,job.attempt,job.request,job.kind,job.lease_until,
                    '1' AS protocol_version,candidate.retry_at AS prior_retry""",
                (
                    kind,
                    route,
                    _ROUTING_FIELD[kind],
                    route,
                    structured,
                    node_id,
                    kind,
                    node_id,
                    uuid4(),
                    timedelta(seconds=_LEASE_SECONDS[kind]),
                ),
            ).fetchone()
            if claimed is None:
                return None
            if (retry_at := claimed.pop("prior_retry")) is not None:
                self._event(
                    db,
                    kind,
                    "pending",
                    job_id=claimed["id"],
                    retry_at=retry_at,
                    reason="quota_limit",
                )
            self._event(
                db,
                kind,
                "running",
                job_id=claimed["id"],
                node_id=node_id,
                attempt=claimed["attempt"],
            )
            return claimed

    def finish_worker_job(
        self,
        node_id: UUID,
        job_id: UUID,
        result: JobResult,
        kind: JobKind,
        route: str | None = None,
    ) -> bool:
        if result.retry_at is not None:
            return kind == "review" and self._defer_review(node_id, job_id, result)
        with psycopg.connect(self.dsn) as db:
            changed = (
                db.execute(
                    """UPDATE ac_review_jobs SET finished_at=clock_timestamp(),output=%s,failure_reason=%s
                WHERE id=%s AND node_id=%s AND attempt=%s AND finished_at IS NULL
                AND kind=%s AND (%s::text IS NULL OR request->>%s::text=%s)
                AND lease_until>clock_timestamp()""",
                    (
                        result.output,
                        result.failure_reason,
                        job_id,
                        node_id,
                        result.attempt,
                        kind,
                        route,
                        _ROUTING_FIELD[kind],
                        route,
                    ),
                ).rowcount
                == 1
            )
            if changed:
                self._record_attempt(db, node_id, job_id, result)
                self._event(
                    db,
                    kind,
                    "failed" if result.output is None else "succeeded",
                    job_id=job_id,
                    node_id=node_id,
                    attempt=result.attempt,
                    reason=result.failure_reason,
                )
            return changed

    @staticmethod
    def _record_attempt(
        db: psycopg.Connection[Any], node_id: UUID, job_id: UUID, result: JobResult
    ) -> None:
        usage = (
            Jsonb(result.usage.model_dump(exclude_none=True)) if result.usage else None
        )
        db.execute(
            """INSERT INTO ac_worker_attempts(attempt,job_id,node_id,failure_reason,usage)
               VALUES (%s,%s,%s,%s,%s)""",
            (result.attempt, job_id, node_id, result.failure_reason, usage),
        )

    def _defer_review(self, node_id: UUID, job_id: UUID, result: JobResult) -> bool:
        with psycopg.connect(self.dsn) as db:
            db.execute("SELECT 1 FROM ac_nodes WHERE node_id=%s FOR UPDATE", (node_id,))
            deadline = db.execute(
                """SELECT greatest(statement_timestamp()+interval '30 seconds',
                    least(%s::timestamptz, statement_timestamp()+interval '6 hours'))""",
                (result.retry_at,),
            ).fetchone()
            assert deadline is not None
            retry_at = deadline[0]
            deferred = db.execute(
                """UPDATE ac_review_jobs SET failure_reason='quota_limit',retry_count=retry_count+1,
                    finished_at=CASE WHEN retry_count>=3 THEN statement_timestamp() END,
                    retry_at=CASE WHEN retry_count<3 THEN %s::timestamptz END,
                    attempt=NULL, lease_until=NULL
                WHERE id=%s AND node_id=%s AND attempt=%s AND kind='review'
                    AND finished_at IS NULL AND lease_until>clock_timestamp()
                RETURNING retry_at""",
                (retry_at, job_id, node_id, result.attempt),
            ).fetchone()
            if deferred is None:
                return False
            self._record_attempt(db, node_id, job_id, result)
            self._event(
                db,
                "review",
                "failed" if deferred[0] is None else "deferred",
                job_id=job_id,
                node_id=node_id,
                attempt=result.attempt,
                retry_at=deferred[0],
                reason="quota_limit",
            )
            db.execute(
                """INSERT INTO ac_review_cooldowns(node_id,until_at) VALUES (%s,%s)
                ON CONFLICT(node_id) DO UPDATE SET until_at=greatest(ac_review_cooldowns.until_at,excluded.until_at)""",
                (node_id, retry_at),
            )
            return True

    def worker_job(self, job_id: UUID, kind: JobKind) -> dict[str, Any] | None:
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            return db.execute(
                """SELECT id,node_id,created_at,finished_at,output,retry_at,retry_count,failure_reason,
                    COALESCE((SELECT jsonb_agg(to_jsonb(a)-'job_id' ORDER BY reported_at,attempt)
                        FROM ac_worker_attempts a WHERE a.job_id=ac_review_jobs.id),'[]'::jsonb) AS attempts,
                    CASE WHEN finished_at IS NOT NULL THEN
                            CASE WHEN output IS NULL THEN 'failed' ELSE 'succeeded' END
                         WHEN retry_at>statement_timestamp() THEN 'deferred'
                         WHEN lease_until<=statement_timestamp() THEN 'expired'
                         WHEN attempt IS NOT NULL THEN 'running' ELSE 'pending' END AS status
                FROM ac_review_jobs WHERE id=%s AND kind=%s""",
                (job_id, kind),
            ).fetchone()

    def submit_workflow(self, run_id: UUID, workflow: Workflow) -> bool:
        with psycopg.connect(self.dsn) as db:
            return self._store_workflow(db, run_id, workflow)

    @staticmethod
    def _store_workflow(
        db: psycopg.Connection[Any], run_id: UUID, workflow: Workflow
    ) -> bool:
        exclude = {"origin"} if workflow.origin is None else None
        manifest = Jsonb(workflow.model_dump(mode="json", exclude=exclude))
        state = Jsonb(dict.fromkeys((step.name for step in workflow.steps), "waiting"))
        db.execute(
            "INSERT INTO ac_workflows(id,manifest,states) VALUES (%s,%s,%s) ON CONFLICT(id) DO NOTHING",
            (run_id, manifest, state),
        )
        return (
            db.execute(
                "SELECT 1 FROM ac_workflows WHERE id=%s AND manifest=%s",
                (run_id, manifest),
            ).fetchone()
            is not None
        )

    def submit_issue_run(
        self, run_id: UUID, issue: IssueRunRequest, enrolled_nodes: list[UUID]
    ) -> Literal["accepted", "conflict", "no_nodes", "too_many_nodes"]:
        with psycopg.connect(self.dsn) as db:
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(run_id),)
            )
            previous = db.execute(
                "SELECT manifest::text FROM ac_workflows WHERE id=%s", (run_id,)
            ).fetchone()
            review = ReviewStep(name="review", kind="review", request=issue.review)
            if previous is not None:
                workflow = Workflow.model_validate_json(previous[0])
                return (
                    "accepted"
                    if workflow.origin == issue.origin and workflow.steps[0] == review
                    else "conflict"
                )
            nodes = db.execute(
                """SELECT node_id FROM ac_nodes WHERE node_id=ANY(%s::uuid[])
                   AND last_seen > statement_timestamp() - %s ORDER BY node_id LIMIT %s""",
                (enrolled_nodes, self.threshold, MAX_STEPS),
            ).fetchall()
            if not nodes:
                return "no_nodes"
            if len(nodes) >= MAX_STEPS:
                return "too_many_nodes"
            workspace = tuple(
                WorkspaceStep(
                    name=f"workspace-{node_id}",
                    kind="workspace",
                    request=WorkspaceRequest(protocol_version="1", node_id=node_id),
                )
                for (node_id,) in nodes
            )
            workflow = Workflow(steps=(review, *workspace), origin=issue.origin)
            return (
                "accepted" if self._store_workflow(db, run_id, workflow) else "conflict"
            )

    def workflow(self, run_id: UUID) -> dict[str, Any] | None:
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            result = db.execute(
                "SELECT id,manifest::text AS manifest,states,created_at,finished_at FROM ac_workflows WHERE id=%s",
                (run_id,),
            ).fetchone()
        if result is None:
            return None
        workflow = Workflow.model_validate_json(result.pop("manifest"))
        result["origin"] = workflow.origin
        result["jobs"] = self._workflow_jobs(run_id, workflow)
        return result

    def advance_workflow(self) -> None:
        def submit(step: JobStep, job_id: UUID, request: JobRequest) -> None:
            if step.kind == "workspace":
                accepted = self.submit(
                    step.request.node_id, job_id, step.request.hold_seconds
                )
            else:
                assert not isinstance(request, WorkspaceRequest)
                accepted = self.submit_worker_job(job_id, request, step.kind)
            if not accepted:
                raise ValueError("workflow job definition conflict")

        def inspect(step: JobStep, job_id: UUID) -> dict[str, Any]:
            row = (
                self.job(job_id)
                if step.kind == "workspace"
                else self.worker_job(job_id, step.kind)
            )
            if row is None:
                raise ValueError("workflow job record missing")
            return row

        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            run = db.execute("""SELECT id,manifest::text AS manifest,states FROM ac_workflows WHERE finished_at IS NULL
                ORDER BY checked_at,created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED""").fetchone()
            if run is None:
                return
            state: dict[str, str] = run["states"]
            workflow = Workflow.model_validate_json(run["manifest"])
            try:
                advance(workflow, run["id"], state, submit, inspect)
            except ValueError:
                # Deterministic data errors should not prevent other workflows from progressing.
                state = {
                    name: status if settled({name: status}) else "failed"
                    for name, status in state.items()
                }
            db.execute(
                """UPDATE ac_workflows SET states=%s,checked_at=statement_timestamp(),
                finished_at=CASE WHEN %s THEN statement_timestamp() END WHERE id=%s""",
                (Jsonb(state), settled(state), run["id"]),
            )
