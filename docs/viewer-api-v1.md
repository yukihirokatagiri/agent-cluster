# Viewer API v1

The read-only HTTP interface between the Controller and external viewers: dashboards, status boards, and other clients that display cluster activity. [agent-office](https://github.com/yukihirokatagiri/agent-office) is the first such client. The contract is not specific to it.

**Status:** proposed. It describes endpoints implemented as of commit `a382e7a`, written from the source code. No contract test pins these shapes yet.

## Scope

A viewer observes. It uses `GET` requests only and holds no credential that can change the cluster.

| Endpoint | Content |
| --- | --- |
| `GET /health` | `{"status": "ok"}`. No authentication. Shows that the process answers, not that the database does. |
| `GET /v1/nodes` | Registered nodes with inventory, latest sample, and liveness |
| `GET /v1/activity` | Current and recent jobs, and issue runs |
| `GET /v1/events` | History of job and node state changes |

Other endpoints are outside this contract, including those that accept the reader token today. Review text, job requests, job output, token usage, workflow detail, and integration settings need operator or settings credentials and are not available to a viewer.

## Connection and authentication

- HTTPS only. The Controller certificate is issued by the deployment's private CA. Trust that CA certificate explicitly. Do not disable certificate verification.
- Send `Authorization: Bearer <reader token>`. Never give a viewer the operator, node, or worker tokens.
- A deployment can set a dashboard network, which lets clients connecting from that range call the three `/v1` endpoints above without a token. A viewer must not depend on this. When an `Authorization` header is present it is checked even from that range.
- Keep the token on the server side of a viewer. A viewer with a browser front end reads the API from its own server and does not pass the token to the browser. The Controller sends no CORS headers.
- `401` means a missing or wrong credential. Retrying with the same token does not help. `422` means an invalid query parameter.

## Common rules

- Responses are JSON. IDs are UUID strings, except the integer event `id`. Times are ISO 8601 strings with a UTC offset.
- `null` means unknown or not applicable. An absent measurement is not zero.
- The API has no push mechanism. Poll. The built-in console polls every 5 seconds, and a viewer should not poll more often than every 2 seconds.
- On a failed request, keep the failure visible. Do not present the last response as current.

## Job states

| State | Meaning | Where it appears |
| --- | --- | --- |
| `waiting` | An issue run step whose dependencies have not finished | `issue_runs[].states` |
| `pending` | Queued | jobs, events, steps |
| `running` | Claimed by a node and within its lease | jobs, events, steps |
| `deferred` | Waiting for provider quota. `retry_at` gives the earliest retry | model jobs, events, steps |
| `succeeded` | The worker returned a result | jobs, events, steps |
| `failed` | The job ended without a result | jobs, events, steps |
| `expired` | The lease ran out | model jobs, events, steps |
| `cancelled` | Cancelled by an operator | workspace jobs, events, steps |
| `blocked` | An earlier step did not succeed | `issue_runs[].states` |

- `succeeded` says only that a result came back. A succeeded review can contain serious findings.
- An expired workspace attempt returns to the queue: events show `expired` then `pending`. An expired `review`, `compose`, or `inference` job stays `expired`.
- Event `reason` is `null`, `lease_timeout`, `quota_limit`, `provider_error`, or `timeout`. The `failure_reason` of a job is `null` or one of the last three.

## `GET /v1/nodes`

An array ordered by node ID.

| Field | Content |
| --- | --- |
| `protocol_version` | `"1"`, the [node protocol](node-protocol-v1.md) version |
| `identity`, `hardware`, `runtimes`, `snapshot` | As defined by the node protocol |
| `ready` | Execution readiness from the last heartbeat. `true`, `false`, or `null` |
| `last_seen` | Controller receipt time of the last registration or heartbeat |
| `online` | `true` when `last_seen` is within the offline threshold (30 seconds by default) |

`identity.hostname` is deployment information. A viewer whose screen is shared or captured should be able to hide it.

## `GET /v1/activity`

An object with the following keys. Each is an array and can be empty. This is a window onto current and recent work, not a complete job list. Use events for history.

| Key | Item fields | Coverage |
| --- | --- | --- |
| `active_by_node` | `node_id`, `running`, `pending` (counts) | Unfinished **workspace** jobs only. `node_id` is `null` for automatic jobs not yet held by a node |
| `recent` | `id`, `node_id`, `hostname`, `finished_at`, `available_bytes`, `status` | The latest 10 finished or cancelled **workspace** jobs |
| `reviews`, `compose`, `inference` | `id`, `hostname`, `created_at`, `finished_at`, `failure_reason`, `retry_at`, `status` | The latest 10 jobs of each kind by creation time. No `node_id` |
| `node_jobs` | `id`, `node_id`, `kind`, `created_at`, `ended_at`, `retry_at`, `status` | Per node: every job it currently holds and up to 3 ended ones |
| `issue_runs` | See below | Up to 10 runs, unfinished first, then newest |

`node_jobs[].kind` is `workspace`, `review`, `diff_review`, `compose`, or `inference`. `diff_review` is a review of a structured diff. Events report the same job as `review`.

An issue run item:

| Field | Content |
| --- | --- |
| `id`, `created_at`, `finished_at` | The run. `finished_at` is `null` until all steps settle |
| `provider` | `github`, `ado`, or `null` |
| `number` | Issue or Work Item number as a string, or `null`. No title or URL |
| `states` | Object from step name to job state |
| `jobs` | Object from step name to `{"id", "kind", "node_id"}` |

A step's job does not exist while its state is `waiting` or `blocked`. `node_id` can be `null`.

Workflows submitted without an issue origin do not appear as groups. Their jobs appear individually.

## `GET /v1/events`

An array in descending `id` order.

| Query | Meaning |
| --- | --- |
| `limit` | 1–200, default 100 |
| `before_id` | Return events with a smaller `id`, for older pages |
| `job_id`, `node_id` | Filter |
| `kind` | `workspace`, `review`, `compose`, `inference`, or `node` |

| Field | Content |
| --- | --- |
| `id` | Integer. Use it to remove duplicates |
| `occurred_at` | When the Controller recorded the change. Time-driven changes are recorded when detected |
| `kind` | As for the query parameter |
| `status` | A job state, or `online` / `offline` for `node` |
| `job_id`, `node_id` | `null` where not applicable |
| `retry_at`, `reason` | `null` where not applicable |

There is no `after_id`. To follow new events, read the newest page and page back with `before_id` until reaching events already seen. Concurrent writes can make a lower `id` visible after a higher one, so re-read an overlap (for example the last 50 IDs) and deduplicate.

## Compatibility

Within `/v1`:

- The Controller may add response keys, fields, and query parameters. Viewers ignore what they do not know.
- The Controller may add values to `status`, `kind`, `reason`, and `provider`. Viewers show an unknown value as unknown and keep working.
- Removing or renaming a field, changing its type, unit, or meaning, or requiring a new credential for these endpoints needs a new API version.

This differs from the node protocol, where consumers reject unknown fields. A change to the node protocol version also changes `GET /v1/nodes` and needs the same review.

## Not provided

Candidates for later additive changes. None is implemented or promised.

| Wanted by a viewer | Current state |
| --- | --- |
| A short human-readable label for a job | Jobs have no title. Requests are not exposed |
| Issue or Work Item title and URL | Only provider and number |
| Number of review findings by severity, without their text | Requires operator or settings credentials |
| `node_id` on `reviews`, `compose`, and `inference` items | Only `hostname`. Join through `node_jobs` or events |
| Unfinished job counts for model jobs | `active_by_node` covers workspace jobs |
| `after_id` on events | Page back from the newest |
| Progress within a job, or a question awaiting a person | The cluster records neither |

Anything added for these should be general read access under the rules above, with a decision on whether the content is safe for the reader role.

Planned additions will be documented here once they are agreed.
