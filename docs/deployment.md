# Ubuntu cluster deployment

Run Ansible from a trusted Linux control host with access to the local inventory. Choose one inventory host for the Controller and PostgreSQL. That host needs Docker Engine and Compose. The initial runtime build targets Ubuntu x86-64. Keep deployment state, credentials, and backups in private directories outside the repository.

## Prepare a release

From the repository root, build on a compatible Linux machine with the pinned uv installed.

```sh
bash deploy/build-runtime.sh /path/to/release
sha256sum /path/to/release/runtime.tar.gz
```

Place that archive and a checkout of the matching revision on the Ansible control host. Create the enrollment state with the Controller's inventory IPv4 and every node's inventory alias.

```sh
python3 deploy/enroll.py --state /path/to/private-state --address CONTROLLER_IPV4 NODE_ALIAS_1 NODE_ALIAS_2
```

Keep this state across redeployments. It contains the CA, server key, credentials, and a stable UUID for each node. Keep the CA key on the trusted control host. The Controller receives only token digests for the reader, operator and agents. Each agent receives its own token and the CA certificate. The Controller's HTTPS listener binds to the selected inventory IPv4 on port 8443. PostgreSQL is reachable only on the internal Compose network.

Create a private variables file containing `ac_controller` (inventory alias), `ac_state` (absolute path to enrollment state), `ac_archive` (absolute path to the runtime archive), and `ac_release` (the archive's lowercase SHA-256 digest).

```sh
cd ansible
ansible-playbook -i inventories/local/cluster.yml -e @/path/to/vars.json -K \
  playbooks/agentcluster.yml playbooks/agentcluster.yml playbooks/accept-registry.yml
```

This installs the Controller and database, enables a non-root systemd agent on each node, repeats the deployment, and checks one agent's offline and recovery states. The acceptance playbook also restarts the Controller and confirms the offline record persists, then dispatches one workspace check per node. Use the server's existing sudo policy. The become password prompt applies to that invocation.

## Inspect the registry

Use the release's Python and packages with the private `reader.json`.

```sh
PYTHONPATH=/opt/agentcluster/releases/RELEASE/packages \
  /opt/agentcluster/releases/RELEASE/python/bin/python3 -m agentcluster.client \
  --config /path/to/private-state/reader.json
```

Open the HTTPS listener in a browser that trusts the local CA and enter the read-only token at the login prompt. Import only the CA certificate after checking its fingerprint on the trusted control host. The page keeps the token in memory and clears it on disconnect or reload.

For a trusted private IPv4 network, set `ac_dashboard_network` to its CIDR in the private deployment variables. Browsers that connect directly from that range open the node list and activity automatically. The allowlist uses the TCP peer address. Other viewers use the read-only token. Operator operations and review text still require their existing credentials.

The dashboard refreshes every five seconds. The per-node activity table shows the node's connection state, current AgentCluster jobs, assigned workspace checks waiting to run, Claude reviews waiting for quota to recover, and up to three recent results. It covers workspace checks, code reviews, Compose checks, and GPU inference. The cluster history also shows unassigned jobs. Job details in the dashboard are limited to metadata. Processes started outside AgentCluster are outside this view.

The **動作確認** panel shows the current node connection count and the latest visible record for each job type and issue provider. Each record links to its job timeline or run details. An unverified state means the dashboard has no recent record for that operation. A review success means the worker returned a report. The Azure DevOps project selector shows PAT readiness for the selected project separately from previous workflow outcomes.

Select a node name or job name in the dashboard to open its timeline. The job timeline shows the assigned node, recorded time, and elapsed waiting and execution time when both endpoints are available. Open older events from the same panel. Jobs that ran before history recording may have an empty timeline.

Expand an entry in the Issue and Work Item panel to see the run's jobs, assigned nodes, and timelines. The viewer panel displays provider, item number, run status, and job metadata. The operator status command returns the original issue and PR URLs.

The Controller records job and node events in PostgreSQL. The read-only `GET /v1/events` endpoint uses the same access rules as the dashboard. Filter by `job_id`, `node_id`, or `kind`. Use `limit` (1–200, default 100) and pass the last returned `id` as `before_id` to read older events. Results are ordered by descending event ID and include the recorded time, kind, status, relevant IDs, and retry time or reason where applicable. The API excludes job text, results, credentials, and attempt IDs.

A `running` event records the moment the worker successfully claims the job. Job submissions, claims, results, cancellations, and quota deferrals are recorded atomically with the job update. The Controller periodically records expired leases, jobs eligible to retry, and heartbeat-based changes in node availability. Time-driven events record when the Controller detected the change. A timed-out workspace attempt can return to the queue. An expired model attempt keeps its existing expiry behavior. Events start at deployment and the Controller records the initial observed state of existing nodes.

The Controller keeps idle HTTPS connections for 75 seconds and the clients drop theirs after 2 seconds. With both at the library default of 5 seconds, an agent reporting every 5 seconds could hit a connection being closed and log `Controller request failed (RemoteProtocolError)`. These settings are meant to avoid that one cause, and redeploying the Controller alone is expected to help older agents too. They do not rule out other communication failures, such as a network interruption, a restarting Controller or a proxy with a shorter idle timeout, so agents still need their retries.

Back up and verify PostgreSQL before deploying the Controller. The event log uses schema v10 and integration settings use schema v11. A prior Controller requires a database on its matching schema to restart.

### Configure issue integrations

Launch **連携設定** with a trusted SSH account that can read the private operator configuration on the control host:

```powershell
.\deploy\windows\open-integration-settings.ps1 -SshHost user@controller `
  -OperatorConfig /path/to/private-state/operator.json
```

The launcher uses the already enrolled SSH key and opens the default browser. The one-time link is valid for 60 seconds and opens a 30-minute settings session. Use **設定操作を終了** to end it immediately. Commands and automation can still use their existing operator configuration. The browser session authorizes integration settings and submission of the fixed Azure DevOps review and workspace-check workflow.

GitHub saves a repository and default reasoning effort. Azure DevOps saves an organization, project, repository, and default reasoning effort. The settings API stores these non-secret values in PostgreSQL.

For Azure DevOps, save the connection scope first. Enter an organization-scoped PAT with Code and Work Items read permissions under **Azure DevOpsの認証**, then select **PATを確認して保存**. The Controller verifies both API scopes before accepting the token. The dashboard displays credential status. It supports replacing the PAT by submitting a new one. Changes to the organization, project, or repository require a PAT verified for that scope.

The Controller stores the PAT in its private credential directory outside PostgreSQL. Ansible provisions `/etc/agentcluster-controller/integration-secrets` with mode `0700` and mounts it into the service container. Files written by the Controller use mode `0600`. Enter the PAT again if recovering on a different host from a PostgreSQL backup. GitHub authentication uses GitHub CLI on the submitting workstation.

The `agentcluster-issue` command reads the selected provider's saved defaults if repository scope flags are omitted. Specify the scope flags to override the saved scope for a run. Azure DevOps still needs the local Git `--checkout` path on the submitting workstation.

Workspace checks are targeted at enrolled UUIDs and report free disk space in bytes. The agent uses its configured workspace. The Controller persists the attempt and result. An expired attempt can be claimed again, and stale attempts cannot overwrite a result. The current operation is a fixed read-only check.

The workspace-check CLI can also submit to the shared queue. An online agent with a free slot claims the oldest eligible check. An expired automatic assignment can move to another agent. Cancellation prevents a later result from being accepted. A workspace check that has already started may still finish its local disk query.

```sh
agentcluster-workspace-check --config /path/to/private-state/operator.json submit
agentcluster-workspace-check --config /path/to/private-state/reader.json status JOB_ID
agentcluster-workspace-check --config /path/to/private-state/operator.json cancel JOB_ID
```

## Claude review worker

Use `deploy/enroll.py --review-worker NODE_ALIAS` when enrolling a node that will run Claude reviews. Pass the same node in the positional inventory aliases. The generated worker token is distinct from the node, reader, and operator tokens. Deploy the Controller's matching runtime and apply `ansible/playbooks/review-worker.yml` with `ac_review_host` set to the worker alias and `ac_review_binary` set to the absolute path to a trusted standalone Linux Claude executable on the Ansible control host.

Sign in directly under the review identity, then enable its service.

```sh
sudo -u agentcluster-review -H /opt/agentcluster/claude auth login --claudeai
sudo systemctl daemon-reload
sudo systemctl enable --now agentcluster-review
```

Submit an explicitly selected UTF-8 source file with the operator config. Claude receives the file contents. Review input and output are stored in PostgreSQL. The Web console shows job metadata, and the operator CLI retrieves the review text. An expired attempt stays expired to avoid an automatic repeat provider charge.

When Claude explicitly reports its five-hour limit, the Controller stores a retry time for the same job and pauses claims on that Claude worker until the reset. It waits one minute after the advertised reset. If the reset time is missing or invalid, it waits five hours and one minute from detection. The job gets up to three automatic retries, with a fresh attempt ID each time. Ordinary provider failures are reported separately. Other job types continue during the Claude cooldown.

```sh
agentcluster-review-worker --config /path/to/private-state/operator.json submit sample.py --effort low
agentcluster-review-worker --config /path/to/private-state/operator.json status REVIEW_ID
```

To review a PR diff, supply its base commit (the merge base for a GitHub-style PR comparison), head commit, and approved acceptance criteria. Include the API contract when the change affects it.

```sh
agentcluster-review-worker --config /path/to/private-state/operator.json \
  submit-diff /path/to/repository BASE_COMMIT HEAD_COMMIT --criteria acceptance.txt \
  --api-contract api-contract.txt
```

The operator CLI resolves both revisions to commit IDs and submits their diff and the supplied text. The inputs are limited to 64 KiB of UTF-8 after serialization. The diff comes from committed trees, including when the checkout has pending edits. Submit materials approved for sending to Claude. GitHub access is optional because the command uses the local checkout.

The dashboard lists the job as PR diff review. Open its timeline and select **レビュー結果を表示** in an SSH-authenticated settings session to read the report. Viewer access alone grants access to the timeline. With the operator config, `status REVIEW_ID` returns the JSON-encoded report in `output` on success. It contains a summary, findings with severity, path, base/head side, line number and evidence, and a list of limitations. An empty findings list records a completed review without reported findings. Review findings still need human verification. The attempt records contain the provider-reported usage when available.

Upgrade the Controller before the Claude review worker. Workers advertise support for the structured report when claiming jobs, so existing workers continue to claim text reviews. The updated runtime uses Claude Code's [structured output option](https://code.claude.com/docs/en/headless#get-structured-output).

### Submit from GitHub

Run the command on an operator workstation with an authenticated GitHub CLI. Use an approved repository with `acceptance.txt` and `api-contract.txt` committed at the PR's merge base. Use an empty `api-contract.txt` when no API contract applies.

```sh
agentcluster-review-worker --config /path/to/private-state/operator.json \
  submit-github https://github.com/OWNER/REPO/pull/123 --allow-repo OWNER/REPO
```

The command uses read-only GitHub requests and accepts open PRs from branches in the explicitly named `github.com` repository. It pins the diff to the commit IDs obtained from GitHub and reads the criteria and contract at the merge base. GitHub credentials stay on the operator workstation. The Controller and the worker receive the same review request as `submit-diff`.

Submitting identical inputs with the same effort returns the same job ID. A new head commit, changed inputs, or changed effort creates a new job. Use `status REVIEW_ID` to retrieve the current state and report.

### Run a task from a GitHub issue

Use the same approved repository and PR setup. Add these fields to an open issue. Keep the full PR head SHA in the issue so an updated PR requires an explicit revision change.

```markdown
- PR: `https://github.com/OWNER/REPO/pull/123`
- Head commit: `0123456789abcdef0123456789abcdef01234567`
- Jobs: `pr-diff-review, workspace-checks-online`
```

```sh
agentcluster-issue --config /path/to/private-state/operator.json \
  submit https://github.com/OWNER/REPO/issues/124 --allow-repo OWNER/REPO
agentcluster-issue --config /path/to/private-state/operator.json status RUN_ID
```

The operator CLI reads the issue and PR from GitHub. The Controller stores one run, dispatches the review and a workspace check for each enrolled node that was online when the run was accepted, and continues after the submitting client exits. The template accepts these two job types. GitHub requests are read-only and GitHub credentials stay on the operator workstation.

Submitting the same issue with identical review inputs returns the same run ID and retains the original node selection. The run supports up to 31 online nodes. A check targeted at a node that disconnects can wait for that node to return. Run status includes the issue URL, PR URL, pinned revision, and the child job IDs and states. Use a child job ID with `/v1/events?job_id=JOB_ID` for its timeline, and use the review status command for findings and token usage.

Finish active issue runs before switching back to a Controller release that predates workspace workflow steps.

### Run a task from an Azure DevOps Work Item

Use an authorized Azure DevOps Services project and an active PR from a branch in its approved repository. Put the same three task fields in the Work Item description, using the Azure Repos PR URL. Use an operator checkout containing the PR source and target commits and their merge base. Put `acceptance.txt` and `api-contract.txt` at that merge base.

The CLI uses the Controller's saved PAT to read Work Item and PR metadata when using saved settings. The operator workstation builds the pinned diff from the Git checkout. For explicit scope overrides or for a configuration without a saved PAT, set `ADO_ACCESS_TOKEN` for Microsoft Entra or `ADO_PAT` for a PAT on the workstation. [Work Item API](https://learn.microsoft.com/en-us/rest/api/azure/devops/wit/work-items/get-work-item?view=azure-devops-rest-7.1) · [Pull Request API](https://learn.microsoft.com/en-us/rest/api/azure/devops/git/pull-requests/get-pull-request?view=azure-devops-rest-7.1)

```sh
agentcluster-issue --config /path/to/private-state/operator.json \
  submit-ado https://dev.azure.com/ORG/PROJECT/_workitems/edit/124 \
  --checkout /path/to/repository
```

Follow the run and child jobs through the same `status` command and dashboard used for GitHub runs.

### Run a Work Item from the dashboard

Open the integration settings with the SSH-authenticated launcher. Under Azure DevOps Work Item execution, select an approved organization, project and repository, save a PAT with **Code (Read)** and **Work Items (Read)**, and submit the Work Item edit URL. The Work Item uses the same description fields as the CLI. Its PR must belong to the selected repository. The **Issue・Work Itemの進捗** panel shows each child job, its assigned node and its timeline. Submission requires the settings session. Viewing progress uses the dashboard's existing read access.

The dashboard includes the default Azure DevOps integration and optional additions defined by the operator in private Ansible variables. The standalone Controller accepts the same array as JSON in `AC_ADO_PROJECTS`. Keep PATs out of both configurations. Additional credentials are stored independently in the Controller's private integration directory.

For an unconfigured project in the same organization, select **保存済みPATを使う** to reuse the default integration's PAT. The Controller verifies both read permissions for the selected project and keeps the PAT on the server. Each registration is stored separately. After rotating a PAT, update each scope that uses it.

```yaml
ac_ado_projects:
  - provider: ado
    organization: example-org
    project: review-sandbox
    repository: sample-app
    effort: low
```

The dashboard reads the merge base and text file changes through Azure Repos. It supports up to 20 reported changes and a 64 KiB input budget and requires `acceptance.txt` and `api-contract.txt` at the merge base. It rejects truncated, non-text and unsupported changes. Retrying the same dashboard inputs returns the same run ID. The CLI continues to use the operator's Git checkout.

## Disposable local Compose check

On a Linux or WSL development host with local Docker Compose, run unittest against a committed tree. Use a trusted, already available Python image pinned by digest.

```sh
agentcluster-compose-check /path/to/repository --revision HEAD --image IMAGE@sha256:DIGEST --timeout 60
```

The checker creates a unique Compose project, mounts the tracked tree read-only, runs with a non-root container user and no network, and removes its container on success or timeout.

For a cluster worker, enroll the repo alias and host with `--compose-worker REPOSITORY=NODE`. Deploy the matching Controller and apply `ansible/playbooks/compose-worker.yml` on the worker. Provide `ac_compose_host`, `ac_compose_alias`, an absolute path to the approved Git bundle as `ac_compose_bundle`, and the pinned Python image as `ac_compose_image`. The dedicated account runs its own rootless Docker engine. The agent only gets jobs for its enrolled repo alias.

```sh
agentcluster-compose-worker --config /path/to/private-state/operator.json submit REPOSITORY COMMIT_SHA
agentcluster-compose-worker --config /path/to/private-state/operator.json status JOB_ID
```

## Local inference and dependent jobs

Enroll an approved model alias with `--inference-worker MODEL_ALIAS=NODE`. Deploy the matching Controller and `ansible/playbooks/inference-worker.yml`. Supply `ac_inference_host`, `ac_inference_alias`, the local Ollama model tag as `ac_inference_model`, and the verified Ollama archive's absolute path and digest as `ac_ollama_archive` and `ac_ollama_sha256`. The model service listens on loopback. A successful inference reports nonzero GPU memory allocation; a CPU-only response fails the job.

```sh
agentcluster-inference-worker --config /path/to/private-state/operator.json submit MODEL_ALIAS prompt.txt
agentcluster-inference-worker --config /path/to/private-state/operator.json status JOB_ID
```

The operator can run a JSON workflow with `agentcluster-workflow --config /path/to/private-state/operator.json workflow.json`. Each step has a unique `name`, a `kind` of `review`, `compose` or `inference`, a matching API `request`, and an optional array of dependency names in `needs`. Independent steps can execute in parallel. A failed or expired step blocks its dependents. An inference step can reference one direct dependency via `artifact_from`. Its text output is appended within the local model's prompt limit. The CLI drives the workflow and prints the workflow ID. To resume after interruption, pass that ID to `--run-id` with the same manifest. Job IDs are deterministic and submission is idempotent.

Add `--detach` to submit a persisted workflow and exit. The Controller advances it from the stored state, including after a restart. Use `--controller --run-id ID` with the same manifest to wait for a run. A Claude cooldown remains a nonterminal state and holds dependent steps until the review succeeds.

Generate a sample workflow that runs the same read-only workspace check in parallel on every online node. By default each job stays in progress for at least 30 seconds while the agent continues sending heartbeats:

```sh
agentcluster-nodes --config /path/to/private-state/reader.json --json \
  | python examples/workspace-fanout.py > workspace-checks.json
agentcluster-workflow --config /path/to/private-state/operator.json \
  --controller workspace-checks.json
```

Set `--seconds` from 0 to 60 to change the demonstration duration. A duration of 0 runs the ordinary immediate check. Upgrade the Controller and participating agents before submitting a duration above 0. Older agents can still claim immediate checks. Pass `--include-offline` to also queue checks for offline enrolled nodes. Those steps can remain pending until their node reconnects. A workflow supports up to 32 steps. Select a check under **ノードごとの動き** to see its measured execution time in the dashboard.

Run `ansible/playbooks/backup-registry.yml` on the Controller inventory host. It dumps PostgreSQL into a root-private backup, restores into a disposable database, checks the registry tables, and retains the original dump only after verification. Copy verified backups to your normal off-host storage as part of operations.

### Routine runtime updates without a sudo prompt

An administrator can install `runtime-updater.yml` once, after `agentcluster.yml` has configured the stable agent runtime link. Set `ac_deploy_user` to the trusted operator account in private inventory variables. This grants password-free execution of the fixed, root-owned `/usr/local/sbin/agentcluster-update-runtime` command with no arguments. The uploader can publish the code run by the AgentCluster service identities. The updater unpacks the archive as a separate unprivileged account.

After building a trusted runtime, use a Linux shell on the control host to send its binary archive to each enrolled host through SSH. Check that the cluster has no active jobs before applying a runtime update.

```sh
ssh -T operator@controller sudo -n /usr/local/sbin/agentcluster-update-runtime \
  < runtime.tar.gz
ssh -T operator@node sudo -n /usr/local/sbin/agentcluster-update-runtime \
  < runtime.tar.gz
```

Apply to the Controller first, then the agents. The updater restarts only the local AgentCluster services and saves a private PostgreSQL dump on the Controller before switching its runtime. Deployment and recovery for changes to Compose, enrollment, or system services still use the administrator playbooks. Take and verify a separate database backup before a schema migration.

## Native Windows

Use `uv run --locked agentcluster-discover --workspace .` to inspect a native host. On Windows, the Python Agent has been exercised with a separately issued node credential, a pinned CA and a workspace directory. It can run as a foreground process using `uv run --locked agentcluster-agent --config PATH`. Keep the node secret and CA path in a private file. Use host-native paths for the workspace and CA. Linux systemd provisioning targets Ubuntu.

To run the Windows agent at sign-in, sync the package on Windows and register the task from the repository root in PowerShell. It uses the current user's interactive session with limited privileges and needs no stored Windows password.

```powershell
uv sync --locked
.\deploy\windows\install-agent-task.ps1 -AgentPath .\.venv\Scripts\agentcluster-agent.exe -ConfigPath C:\path\to\private\agent.json
Start-ScheduledTask -TaskName 'AgentCluster Agent'
```

The agent starts on future logons and stops when that user logs off. Run `Stop-ScheduledTask -TaskName 'AgentCluster Agent'` to stop the current instance. Run `Unregister-ScheduledTask -TaskName 'AgentCluster Agent'` to remove the logon task.

For recovery, back up the enrollment state separately from the PostgreSQL data. Run `sudo docker compose exec -T db pg_dump -U postgres -Fc agentcluster` in the Controller's Compose directory and redirect the output to a private file. Test restoration into a separate PostgreSQL instance before relying on a backup. PostgreSQL's named volume preserves registry and job data across container recreation.

## Acceptance performed

On four Ubuntu x86-64 nodes, the deployment produced four distinct identities and real CPU, memory, and PCI inventory. The same release reapplied with no changed tasks. The browser rendered four records and rejected an invalid token. Stopping one agent produced an offline record that survived a Controller restart. The agent recovered with its original ID, and all four agents completed their workspace check. GPU compute readiness and a full host reboot were outside this acceptance run.
