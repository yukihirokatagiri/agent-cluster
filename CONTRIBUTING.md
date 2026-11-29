# Developing AgentCluster

## Python environment

The first validation target is Ubuntu 24.04 x86-64. WSL Ubuntu can run the same checks. Keep the clone on the Linux filesystem when working in WSL. The application targets CPython 3.12, with its development patch version in `.python-version`. Ansible-managed hosts continue to use their inventory-selected Python.

Install uv 0.13.10. On Ubuntu with `python3-venv` available, the following creates an isolated tool environment. Run the remaining commands from the repository root in the same shell.

```sh
python3 -m venv "$HOME/.local/share/agentcluster-tools"
"$HOME/.local/share/agentcluster-tools/bin/python" -m pip install uv==0.13.10
export PATH="$HOME/.local/share/agentcluster-tools/bin:$PATH"
uv sync --locked
```

The first sync requires access to the Python distribution and package index. Runtime dependencies belong in `project.dependencies`. Formatting, type checks, and tests use the `dev` group. To change a dependency, edit `pyproject.toml`, run `uv lock`, review the lock diff and rerun the checks. Update the uv pin in the manifest, setup instructions, and CI together.

## Before a pull request

```sh
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked --extra controller mypy
uv run --locked --extra controller pytest
uv build --wheel
```

CI also installs the locked runtime dependencies and built wheel in a separate environment, then imports the v1 node protocol in isolated Python mode. The source package lives under `src/agentcluster/`. Add subpackages when introducing working features.

Set `AGENTCLUSTER_TEST_DSN` to a disposable PostgreSQL database to run the registry integration test. The test creates and removes an isolated schema. Without a DSN, pytest skips that test.

## Ansible checks

On Ubuntu install `ansible-core` using APT. From a trusted checkout, run the following in Bash. The example inventory requires no SSH keys or managed nodes for these checks.

```sh
cd ansible
export ANSIBLE_CONFIG=./ansible.cfg
export ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED=true
ansible-config dump --only-changed
ansible-inventory -i inventories/example/hosts.yml --graph
for playbook in playbooks/*.yml; do
  ansible-playbook -i inventories/example/hosts.yml --syntax-check "$playbook" || exit 1
done
```

Confirm that `CONFIG_FILE()` resolves to the checkout's `ansible/ansible.cfg` and the graph contains hosts in the `cluster` group. Ansible skips automatic config discovery in a world-writable directory, which can occur on WSL Windows mounts. For live administration, use a trusted Linux checkout with restricted write access and follow the [operational acceptance checks](ansible/README.md).
