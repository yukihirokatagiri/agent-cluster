# Ansible operations

Run commands from this directory. Ansible is only required on the control node; SSH server and Python 3 must already be available on managed nodes. The example inventory uses documentation-only IP addresses and must be copied and edited before use.

## Bootstrap and safety

- Use a fixed IPv4 address on each node, excluded from DHCP allocation or reserved appropriately.
- Verify SSH fingerprints before accepting keys. Provision public keys using ssh-copy-id and verify SSH access as the intended user.
- Preflight verifies Ubuntu, unique inventory addresses and local address presence; it does not establish that DHCP is disabled or that IP addresses persist after reboot.
- Bootstrap installs packages serially. It never edits network, SSH daemon or firewall settings. Run with --check --diff first. Use -K for sudo password or configure an approved become mechanism; if passwords differ, use securely supplied per-host variables or run one host at a time.
- Do not use --limit on the baseline playbooks when validating the entire cluster. For one-host maintenance, do not interpret the results as full-cluster validation.

## Name resolution (optional)

```sh
ansible-playbook -i inventories/local/hosts.yml playbooks/hosts.yml --check --diff -K
ansible-playbook -i inventories/local/hosts.yml playbooks/hosts.yml -K
ansible-playbook -i inventories/local/hosts.yml playbooks/verify.yml
```

The hosts playbook refuses to modify a node when cluster aliases already exist outside its managed block. Review and reconcile manual entries first, including any 127.0.1.1 mapping for a cluster alias. Preserve localhost, unrelated entries and the system's ability to resolve its own hostname. Keep a backup and console access. The playbook creates a backup when changing /etc/hosts. Do not apply if a dry run fails.

Verification checks directed ICMP reachability from each inventory IP and the first resolved IPv4 for every alias. ICMP can be filtered even when TCP works. Controller-to-node SSH/Python is checked separately using the Ansible ping module. Peer-to-peer SSH authentication is not provisioned automatically; provision only keys needed by the workload.

## Acceptance

- All nodes return pong to Ansible ping.
- Preflight passes and the operator verifies fixed IPv4 persistence and absence of address conflicts.
- Bootstrap succeeds and a second run has no package changes (APT cache refresh may occur).
- All directed peer pings and hostname checks succeed.

## Future

Add roles as services are introduced. Keep control plane and workers separate from the Ansible controller role. Never store private keys, tokens or real environment inventory in this repository.
