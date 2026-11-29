# AgentCluster

**Turn the machines you already own into a self-hosted platform for AI agents and distributed workloads.**

AgentCluster is a work in progress toward a provider-independent orchestration platform for running AI agents, development tools, and applications across heterogeneous machines. Manage a personal lab, a development team’s infrastructure, or an isolated organizational cluster through the same API, CLI, and web console.

> **Project status:** Early development. The v0.1 implementation provides a Controller, a PostgreSQL-backed registry and job queue, an Ubuntu reporting agent, CLIs and a web console. Nodes can run a small set of job types: workspace checks, Claude Code reviews, Compose checks and local model inference. The architecture below describes the intended system, which goes well beyond this; the [roadmap](#roadmap) shows what exists.

## Why AgentCluster?

AI-assisted development increasingly involves multiple agents working in parallel: implementing features, reviewing code, running tests, and deploying applications. Managing individual terminals, machines, credentials, and execution environments does not scale well.

AgentCluster aims to make a collection of existing computers behave like a unified execution platform without requiring a dedicated cloud or a Kubernetes cluster for the initial deployment.

- **Bring your own compute:** reuse desktops, mini PCs, servers, and GPU-equipped workstations.
- **Bring your own AI runtime:** choose Claude Code, Codex CLI, other agent tools, or local and remote LLMs.
- **Declare the work, not the machine:** specify the runtime, model, reasoning effort, resource requirements, and task; let the scheduler select an eligible node.
- **One operational experience:** use the same interfaces across independently managed environments.
- **Beyond AI agents:** run builds, tests, automation, and development applications on the same infrastructure.

## Target architecture

```mermaid
flowchart TB
    subgraph UI["Management Interface"]
        Web["Web Console"]
        CLI["CLI / External API clients"]
    end
    subgraph CP["Control Plane"]
        API["Controller API"]
        Registry["Node Registry"]
        Scheduler["Scheduler"]
        Jobs["Job Manager"]
        Health["Health Monitor"]
        DB[("PostgreSQL / Job Queue")]
        API --> Registry
        API --> Jobs
        API --> Health
        Jobs --> Scheduler
        Scheduler --> Registry
        Jobs --> DB
        Registry --> DB
        Health --> Registry
    end
    subgraph EP["Execution Plane"]
        A["Node Agent - worker-01"]
        B["Node Agent - worker-02"]
        C["Node Agent - gpu-worker-01"]
        AR["Agent CLI / Process / Container"]
        BR["Agent CLI / Build / Test"]
        CR["Local LLM / GPU Workload"]
        A --> AR
        B --> BR
        C --> CR
    end
    Web --> API
    CLI --> API
    A <-->|"Registration / Heartbeat / Jobs / Results"| API
    B <--> API
    C <--> API
    IaC["Infrastructure Management - Ansible / SSH"] -.-> A
    IaC -.-> B
    IaC -.-> C
    IaC -.-> API
```

| Layer | Responsibility |
| --- | --- |
| Management Interface | Submit jobs, inspect resources and execution state, manage configurations and retrieve results. |
| Control Plane | Register nodes, maintain cluster state, schedule work, track execution, and enforce policies. |
| Execution Plane | Discover local capabilities, claim assigned work, execute runtime adapters, report health, logs, and results. |
| Infrastructure | Provision operating environments, install dependencies and services, and maintain reproducible configuration. |

The Ansible control node and the AgentCluster controller are separate roles. They may share a machine in a small deployment, but neither role is tied to a specific hostname.

### Heterogeneous nodes and resource discovery

Nodes are not required to have identical hardware, operating systems, or installed tools. Each Node Agent is intended to discover its own capabilities at startup and report updated information through periodic heartbeats.

| Resource | Example discovery data |
| --- | --- |
| Identity | Stable node ID, hostname, OS, architecture, agent version |
| CPU | Model, physical and logical cores, utilization |
| Memory | Total and available memory |
| GPU | Vendor, model, VRAM, utilization, driver and runtime availability |
| Storage | Total and available capacity for relevant workspaces |
| Runtime | Installed agent CLIs, versions, supported models and options where discoverable, container runtime |
| Health | Last heartbeat, running jobs, readiness and available execution slots |

Capabilities that cannot be discovered reliably, including provider authorization, model entitlements and operator policies, must be configured or validated explicitly. An unknown GPU or runtime capability is not treated as available.

An illustrative cluster might contain:

| Node | Logical CPU cores | RAM | GPU | Intended workloads |
| --- | ---: | ---: | --- | --- |
| worker-01 | 8 | 16 GiB | None | Agent CLI jobs |
| worker-02 | 16 | 32 GiB | None | Builds, tests, agent jobs |
| gpu-worker-01 | 16 | 64 GiB | Discrete GPU, 16 GiB VRAM | Local inference and GPU workloads |

These are fictional examples, not hardware requirements.

### Runtime and model independence

A common job specification is translated by runtime adapters into provider- or tool-specific execution requests. An AI agent CLI, a direct LLM inference endpoint, and an application process are distinct execution types.

Candidate integrations. Claude Code (code review) and Ollama (inference) have narrow first workers; a general adapter interface and the other integrations are planned:

| Runtime / integration | Purpose |
| --- | --- |
| Claude Code | Coding, research, and tool-using agent workloads |
| Codex CLI | Coding, review, and tool-using agent workloads |
| Gemini CLI / OpenCode | Additional agent runtimes |
| LLM API / SDK adapters | Remote models and custom agents, including provider endpoints such as Microsoft Foundry |
| Ollama / local inference adapters | Local language model inference |
| Native process / Docker | Scripts, builds, tests, applications and custom workloads |

Model selection and reasoning effort are job-level options, not permanent node assignments. Adapters must validate provider-specific options and fail explicitly when requested settings are unsupported rather than silently substituting them. Remote models generally do not require a local GPU; local inference may require an accelerator depending on the model and configuration.

### Declarative jobs

The following is a conceptual job specification. It is not yet an executable manifest or a finalized API contract.

```yaml
job:
  name: implement-api
  runtime: claude-code
  model: sonnet
  effort: high
  task: Implement the API and add integration tests.
  repository:
    url: https://example.com/org/sample-app.git
    ref: main
  requirements:
    cpu_cores: 4
    memory_mib: 4096
    capabilities:
      - git
      - docker
      - claude-code
  timeout_seconds: 3600
```

The intended lifecycle is:

1. Submit a job through the API, CLI, or web console.
2. Persist the job and its execution requirements.
3. Filter eligible nodes by health, capabilities, policies, and available resources.
4. Reserve resources and assign the job to a suitable node.
5. Execute the job in an isolated workspace using the selected runtime adapter.
6. Report progress, logs, and results; release reservations on completion.

GPU-required jobs should only be assigned to nodes with compatible and sufficient accelerator resources. GPU-free jobs should preferentially use non-GPU nodes when practical, preserving scarce accelerators. If no node satisfies a job's requirements, the job should remain pending with a visible reason.

Scheduling should also account for provider-wide budgets, rate limits, concurrent execution limits, and credentials. Adding machines does not automatically increase a shared provider's quota.

### Workflows and application workloads

The long-term goal is to support dependent and parallel jobs, for example:

```mermaid
flowchart LR
    Design["Design"] --> Frontend["Implement frontend"]
    Design --> Backend["Implement backend"]
    Frontend --> Review["Review and integrate"]
    Backend --> Review
    Review --> Test["Build and E2E test"]
    Test --> Deploy["Deploy development environment"]
```

Short-lived jobs and long-running application services have different lifecycle and recovery needs. The planned application execution backend will support frontend, backend, and database development environments, initially through existing container tools rather than implementing a general-purpose container orchestrator.

## Design principles

- **Self-hosted by design.** The control plane and execution infrastructure run on user-managed machines. Remote LLM providers may still process data when explicitly selected.
- **Provider and hardware independence.** Use adapters, capability discovery, and explicit resource requirements rather than hardcoding particular AI products or machines.
- **Separate configuration from runtime.** Ansible provisions the infrastructure; Node Agents execute jobs and report live state. Job execution must not require access to infrastructure administration credentials.
- **Distribute compute, persist state deliberately.** Use PostgreSQL for initial cluster metadata and the job queue, with durable storage and backups. Keep job workspaces isolated and disposable where possible; retain required artifacts and logs separately.
- **Start simple, integrate existing infrastructure.** Begin with native processes and Docker/Compose. Consider Kubernetes or other execution backends when workload scale and reliability requirements justify them.
- **Security and environment isolation.** Keep credentials outside source control. Use authenticated and encrypted node communication, least-privilege execution identities, isolated workspaces, explicit permission boundaries, and independently managed environments. Avoid sharing secrets across jobs or trust boundaries.
- **Observable and recoverable execution.** Track node health, job transitions, attempts, logs, and resource usage. Design for cancellation, timeouts, failure recovery and explicit retry semantics.

## Deployment model

A small installation can use a single machine for the Controller API, PostgreSQL, and Web Console, with Node Agents deployed across available machines. More demanding installations can separate these services and introduce dedicated storage or execution backends.

Different environments should use independent inventories, databases, credentials, and access policies while sharing the same code and interfaces. A single cross-network cluster is not required.

The initial deployment is intentionally not highly available. A controller or database failure may interrupt scheduling and management. High availability and disaster recovery are future concerns; database backups and recovery procedures should be part of any persistent deployment.

## Proposed technology stack

| Component | Initial direction |
| --- | --- |
| Controller / API | Python, FastAPI, Pydantic |
| Node Agent | Python, psutil, platform-specific discovery adapters |
| State / job queue | PostgreSQL |
| Web Console | React, TypeScript |
| CLI | Python, Typer |
| Execution | Native processes, Docker / Docker Compose |
| Ubuntu service management | systemd |
| Infrastructure provisioning | Ansible, SSH |
| Testing / CI | pytest, Playwright, GitHub Actions |

These choices are initial design directions and may evolve.

## Roadmap

| Milestone | Scope | Status |
| --- | --- | --- |
| Infrastructure baseline | Ubuntu provisioning, SSH/Python connectivity, inventory, name resolution, peer reachability | Implemented |
| Node discovery | Hardware and runtime inventory, registration, heartbeat, node health | Implemented for the Ubuntu deployment |
| Cluster management | Controller API, persistent node registry, CLI and resource dashboard | Implemented |
| Job execution | Queue, resource-aware scheduling, leases, execution lifecycle | Partial: queue, claims and leases for the current job types; resource-aware scheduling is planned |
| AI runtimes | Claude Code, Codex CLI and extensible agent/model adapters | Partial: Claude Code review and local inference workers |
| Application workloads | Docker/Compose and development environments | Partial: Compose checks |
| Multi-platform | macOS and Windows support alongside Ubuntu | Partial: node discovery on Windows and macOS |
| Advanced orchestration | Workflows, recovery, observability, quotas and cost controls | Partial: dependent job workflows |
| Public release | Documentation, testing, security hardening and license selection | In progress |

## Deploy a cluster

The [Ubuntu deployment guide](docs/deployment.md) covers the TLS Controller, PostgreSQL, non-root reporting agents, CLI and web console. It includes a per-node workspace check for acceptance.

External dashboards and other read-only clients use the [viewer API](docs/viewer-api-v1.md) (proposed contract).

## Inspect one node

From the repository root, run the command below after [setting up uv](CONTRIBUTING.md). It writes one JSON document to stdout. It works offline after dependency installation and runs as an ordinary user.

```sh
uv run --locked agentcluster-discover --workspace .
```

The report includes OS and architecture, CPU topology, memory, capacity and free space on the selected filesystem, GPU probe status, and runtime records. Omit `--workspace` to measure the current directory. Unknown values appear as `null`. The command also succeeds with partial results when a probe or workspace is inaccessible.

- Memory and disk sizes use bytes. Linux values describe the resources visible to the process. In a VM, container, or WSL environment these may differ from the physical host or its workload limits.
- On x86-64 Linux the GPU probe enumerates PCI display-class devices. If NVIDIA's system `nvidia-smi` recognizes a matching device, discovery adds its model, driver, VRAM, and utilization. Other devices can still report PCI IDs and unknown measurements. A successful empty list means no matching PCI device was found. DXG-based WSL graphics and other architectures report `unsupported`. Compute readiness requires a separate inference test.
- The first runtime probes report the running Python interpreter and the Docker CLI in `/usr/local/bin` or `/usr/bin`. For Docker, `absent` applies to those directories. A version probe timeout leaves the version unknown. Docker daemon access and AI model entitlements require separate checks.
- On Windows and macOS, discovery reports native CPU and memory information, workspace disk, and the running Python version. GPU and Docker CLI availability remain unknown on those platforms. Production services and automatic provisioning target Ubuntu.

## Python development

From a fresh clone with uv 0.13.10 installed, run these commands at the repository root. uv selects the Python patch version in `.python-version` and installs development dependencies from `uv.lock`.

```sh
uv sync --locked
uv run --locked --extra controller pytest
```

See [Contributing](CONTRIBUTING.md) for the tool installation, formatting, type checks, wheel build, and Ansible checks used in development.

## Quick start — current Ansible baseline

On an Ubuntu control node:

```sh
sudo apt update
sudo apt install -y ansible-core git
git clone https://github.com/yukihirokatagiri/agent-cluster.git
cd agent-cluster/ansible
mkdir -p inventories/local
cp inventories/example/hosts.yml inventories/local/hosts.yml
```

Edit the local inventory with your own node names, fixed IPv4 addresses and SSH usernames. It is ignored by Git. Prepare OpenSSH Server and Python 3 on every managed node, including the controller if managing it over SSH. Verify the SSH host key fingerprint locally before accepting each host key, and use `ssh-copy-id` to provision your controller's public key. Do not share private keys.

```sh
ansible-inventory -i inventories/local/hosts.yml --graph
ansible cluster -i inventories/local/hosts.yml -m ansible.builtin.ping
ansible-playbook -i inventories/local/hosts.yml playbooks/preflight.yml
ansible-playbook -i inventories/local/hosts.yml playbooks/bootstrap.yml --check --diff -K
ansible-playbook -i inventories/local/hosts.yml playbooks/bootstrap.yml -K
```

For separate environments, create inventory files under `inventories/local/` and explicitly select the desired file with `-i`. Run from the ansible directory.

See [Ansible operations](ansible/README.md) for optional managed host resolution and all-to-all IPv4/ICMP verification. The baseline does not change network configuration, firewall rules, or SSH authentication policy.

Never commit credentials, SSH private keys, or environment-specific inventories.

## License

AgentCluster is licensed under the [Apache License 2.0](LICENSE). Dependencies keep their own licenses; see [third-party notices](THIRD_PARTY_NOTICES.md).

AgentCluster is in early development and is not approved for production use. See the [security policy](SECURITY.md).
