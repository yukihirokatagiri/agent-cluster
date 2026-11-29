"""Tests for the allowlist export, release gates and bundle verification.

Strings that the scanners must detect are assembled at run time so that this
file, which is itself published, never contains them literally.
"""

import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("publish", ROOT / "scripts/publish.py")
assert _spec is not None and _spec.loader is not None
publish = importlib.util.module_from_spec(_spec)
sys.modules["publish"] = publish
_spec.loader.exec_module(publish)

MANIFEST = """
schema_version = 1
product = "demo"
public_repository = "owner/demo"
public_branch = "main"
project_license = "{license}"
required_files = ["LICENSE", "README.md"]
required_workflows = ["ci.yml", "scan.yml"]

[files]
include = ["README.md", "LICENSE", "pyproject.toml", "src/**", "docs/*.md", "missing/**"]
exclude = ["src/internal/**"]

[[files.map]]
source = "release/receive.yml"
target = ".github/workflows/receive.yml"

[scan]
forbidden_strings = ["secret-project"]
allowed_email_domains = ["example.test"]
allowed_ado_organizations = ["ORG"]

[[scan.allow]]
path = "src/net.py"
rule = "internal-ipv4"
reason = "documented private ranges"
"""

BASE_FILES = {
    "README.md": "# Demo\n\nSee [docs](docs/guide.md).\n",
    "LICENSE": "license text\n",
    "pyproject.toml": '[project]\nname = "demo"\nversion = "1.2.3"\nlicense = "MIT"\n',
    "src/app.py": "print('hello')\n",
    "src/internal/plan.py": "internal = True\n",
    "docs/guide.md": "Guide.\n",
    "docs/private/notes.md": "private notes\n",
    "AGENTS.md": "agent instructions\n",
    "src/AGENTS.md": "nested agent instructions\n",
    ".env": "TOKEN=1\n",
    "src/deploy.key": "not a real key\n",
    "release/receive.yml": "name: receive\n",
    "unknown.txt": "new file nobody allowlisted\n",
}


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def make_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    run_git(path, "init", "-q", "-b", "main")
    run_git(path, "config", "user.name", "Test")
    run_git(path, "config", "user.email", "test@example.test")
    run_git(path, "config", "core.autocrlf", "false")
    for rel, text in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    run_git(path, "add", "-A")
    run_git(path, "commit", "-q", "-m", "fixture")
    return path


def write_manifest(path: Path, license_id: str = "MIT", extra: str = "") -> Any:
    path.write_text(MANIFEST.format(license=license_id) + extra, encoding="utf-8")
    return publish.load_manifest(path)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "source", BASE_FILES)


@pytest.fixture
def manifest(tmp_path: Path) -> Any:
    return write_manifest(tmp_path / "manifest.toml")


def exported(root: Path) -> set[str]:
    return set(publish.tree_index(root))


def test_export_publishes_only_allowlisted_committed_files(
    repo: Path, manifest: Any, tmp_path: Path
) -> None:
    (repo / "src/app.py").write_text("uncommitted edit\n", encoding="utf-8")
    (repo / "src/untracked.py").write_text("untracked\n", encoding="utf-8")
    report = publish.export_tree(repo, "HEAD", manifest, tmp_path / "out")

    assert exported(tmp_path / "out") == {
        "README.md",
        "LICENSE",
        "pyproject.toml",
        "src/app.py",
        "docs/guide.md",
        ".github/workflows/receive.yml",
    }
    assert (tmp_path / "out/src/app.py").read_text() == "print('hello')\n"
    assert not (tmp_path / "out/.git").exists()
    reasons = {item["path"]: item["reason"] for item in report["excluded"]}
    assert reasons["AGENTS.md"] == reasons["src/AGENTS.md"] == "hard-deny"
    assert reasons[".env"] == reasons["src/deploy.key"] == "hard-deny"
    assert reasons["src/internal/plan.py"] == "excluded"
    assert (
        reasons["unknown.txt"] == reasons["docs/private/notes.md"] == "not-allowlisted"
    )
    assert "release/receive.yml" not in reasons
    assert report["unmatched_include"] == ["missing/**"]
    assert report["source_sha"] == run_git(repo, "rev-parse", "HEAD").strip()
    mapped = next(f for f in report["files"] if f["path"].startswith(".github/"))
    assert mapped["source"] == "release/receive.yml"


def test_export_rejects_symlinks_and_refuses_hard_denied_mappings(
    repo: Path, tmp_path: Path
) -> None:
    blob = (
        subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
            input=b"../../etc/passwd",
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    run_git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},src/link")
    run_git(repo, "commit", "-q", "-m", "symlink")
    manifest = write_manifest(tmp_path / "m.toml")
    with pytest.raises(publish.PublishError, match="symlinks"):
        publish.export_tree(repo, "HEAD", manifest, tmp_path / "out")

    mapped = write_manifest(
        tmp_path / "m2.toml",
        extra='\n[[files.map]]\nsource = "AGENTS.md"\ntarget = "docs/agents.txt"\n',
    )
    with pytest.raises(publish.PublishError, match="hard-denied"):
        publish.export_tree(repo, "HEAD~1", mapped, tmp_path / "out2")


@pytest.mark.parametrize(
    "path", ["../x", "/abs", "a/../b", "a//b", ".git/config", "C:/x", "a\\b"]
)
def test_unsafe_paths_are_rejected(path: str) -> None:
    with pytest.raises(publish.PublishError):
        publish.safe_relpath(path)


def test_glob_semantics() -> None:
    assert publish.matches(["**/AGENTS.md"], "AGENTS.md")
    assert publish.matches(["**/AGENTS.md"], "a/b/AGENTS.md")
    assert publish.matches(["src/**"], "src/a/b.py")
    assert not publish.matches(["docs/*.md"], "docs/private/notes.md")
    assert not publish.matches(["src/**"], "srcx/a.py")


def clean_tree(root: Path) -> Path:
    files = {
        "README.md": "# Demo\n\nSee [guide](docs/guide.md#start) and [site](https://example.test).\n",
        "LICENSE": "license text\n",
        "pyproject.toml": BASE_FILES["pyproject.toml"],
        "docs/guide.md": "Contact: maintainer@example.test\n",
        "src/net.py": "NETWORKS = ['10.0." + "0.0/8']\n",
        "src/app.py": "# Copyright 2026 Example Contributors\nHOST = '127.0.0.1'\n",
    }
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


def test_check_passes_a_clean_tree(manifest: Any, tmp_path: Path) -> None:
    tree = clean_tree(tmp_path / "tree")
    report = publish.check_tree(tree, manifest, [], version="1.2.3")
    assert report["findings"] == []
    assert report["passed"]
    assert report["allowed"][0]["rule"] == "internal-ipv4"
    assert report["copyright_notices"] == [{"path": "src/app.py", "line": 1}]


def test_check_reports_each_blocking_rule(manifest: Any, tmp_path: Path) -> None:
    tree = clean_tree(tmp_path / "tree")
    (tree / "LICENSE").unlink()
    lines = [
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
        "token = 'gh" + "p_" + "A" * 36 + "'",
        "server = '192.168." + "7.20'",
        "owner = 'alice" + "@corp.invalid'",
        "work = 'https://dev.azure.com/" + "acme/project'",
        "path = 'C:\\\\Users\\\\" + "alice\\\\repo'",
        "home = '/home/" + "alice/repo'",
        "name = 'Secret-Project'",
        "host = 'lab-gpu-01.internal'",
        "# RELEASE" + "-BLOCKER: notices incomplete",
        "# SPDX-License-" + "Identifier: GPL-3.0-only",
    ]
    (tree / "src/bad.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (tree / "docs/links.md").write_text("[gone](../missing.md)\n", encoding="utf-8")
    (tree / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\0")
    denylist = tmp_path / "deny.txt"
    denylist.write_text("# comment\nlab-gpu-01\nre:corp\\.invalid\n", encoding="utf-8")

    report = publish.check_tree(
        tree, manifest, publish.load_denylist(denylist), version="2.0.0"
    )

    rules = {(item["path"], item["rule"]) for item in report["findings"]}
    assert {
        ("src/bad.py", "private-key"),
        ("src/bad.py", "github-token"),
        ("src/bad.py", "internal-ipv4"),
        ("src/bad.py", "email-address"),
        ("src/bad.py", "azure-devops-organization"),
        ("src/bad.py", "user-home-path"),
        ("src/bad.py", "forbidden-string"),
        ("src/bad.py", "private-denylist"),
        ("src/bad.py", "release-blocker"),
        ("src/bad.py", "foreign-spdx-license"),
        ("docs/links.md", "broken-link"),
        ("logo.png", "unreviewed-asset"),
        ("LICENSE", "missing-required-file"),
        ("pyproject.toml", "version-mismatch"),
    } <= rules
    assert not report["passed"]
    serialized = json.dumps(report)
    assert "alice" not in serialized and "lab-gpu" not in serialized


def test_check_blocks_missing_denylist_and_undecided_license(tmp_path: Path) -> None:
    tree = clean_tree(tmp_path / "tree")
    undecided = write_manifest(tmp_path / "m.toml", license_id="")
    rules = {
        item["rule"] for item in publish.check_tree(tree, undecided, None)["findings"]
    }
    assert {"private-denylist-missing", "project-license-undecided"} <= rules

    other = write_manifest(tmp_path / "m2.toml", license_id="Apache-2.0")
    rules = {item["rule"] for item in publish.check_tree(tree, other, [])["findings"]}
    assert "package-license-mismatch" in rules


def test_allow_entries_cannot_waive_private_keys(tmp_path: Path) -> None:
    extra = (
        '\n[[scan.allow]]\npath = "src/**"\nrule = "private-key"\nreason = "no"\n'
        '\n[[scan.allow]]\npath = "src/**"\nrule = "email-address"\nreason = "ok"\n'
    )
    manifest = write_manifest(tmp_path / "m.toml", extra=extra)
    tree = clean_tree(tmp_path / "tree")
    key = "-----BEGIN " + "RSA PRIVATE KEY-----"
    (tree / "src/k.py").write_text(f"{key}\nx = 'bob" + "@corp.invalid'\n", "utf-8")
    report = publish.check_tree(tree, manifest, [])
    assert [item["rule"] for item in report["findings"]] == ["private-key"]
    assert [item["rule"] for item in report["allowed"]] == [
        "email-address",
        "internal-ipv4",
    ]


def test_bundle_round_trip_and_tamper_detection(
    repo: Path, manifest: Any, tmp_path: Path
) -> None:
    tree = tmp_path / "release"
    report = publish.export_tree(repo, "HEAD", manifest, tree)
    bundle = tmp_path / "bundle/publish-bundle.tar"
    metadata = {
        "version": "1.2.3",
        "source_sha": report["source_sha"],
        "public_repository": "owner/demo",
    }
    digest = publish.write_bundle(tree, metadata, bundle)
    assert (
        (tmp_path / "bundle/publish-bundle.tar.sha256").read_text().startswith(digest)
    )
    assert publish.write_bundle(tree, metadata, tmp_path / "b2.tar") == digest

    document = publish.verify_bundle(
        bundle, digest, tmp_path / "verified", report["source_sha"], "Owner/Demo"
    )
    assert document["version"] == "1.2.3"
    assert publish.compare_trees(tree, tmp_path / "verified") == []

    with pytest.raises(publish.PublishError, match="sha256 mismatch"):
        publish.verify_bundle(bundle, "0" * 64, tmp_path / "v2")
    with pytest.raises(publish.PublishError, match="source_sha"):
        publish.verify_bundle(bundle, digest, tmp_path / "v3", "f" * 40)
    with pytest.raises(publish.PublishError, match="different public repository"):
        publish.verify_bundle(bundle, digest, tmp_path / "v6", "", "owner/other")

    tampered = tmp_path / "tampered.tar"
    with tarfile.open(bundle) as source, tarfile.open(tampered, "w") as target:
        for member in source.getmembers():
            target.addfile(member, source.extractfile(member))
        extra = tarfile.TarInfo("tree/../escape.txt")
        extra.size = 1
        target.addfile(extra, io.BytesIO(b"x"))
    with pytest.raises(publish.PublishError, match="unsafe path"):
        publish.verify_bundle(tampered, publish.sha256_file(tampered), tmp_path / "v4")

    swapped = tmp_path / "swapped.tar"
    with tarfile.open(bundle) as source, tarfile.open(swapped, "w") as target:
        for member in source.getmembers():
            data = source.extractfile(member)
            assert data is not None
            payload = data.read()
            if member.name == "tree/src/app.py":
                payload = b"print('swapped')\n"
                member.size = len(payload)
            target.addfile(member, io.BytesIO(payload))
    with pytest.raises(publish.PublishError, match="does not match manifest"):
        publish.verify_bundle(swapped, publish.sha256_file(swapped), tmp_path / "v5")


def test_diff_reports_changes_against_public_tree(tmp_path: Path) -> None:
    public = make_repo(tmp_path / "public", {"README.md": "old\n", "gone.txt": "x\n"})
    tree = tmp_path / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "README.md").write_text("new\n", encoding="utf-8")
    (tree / "src/app.py").write_text("app\n", encoding="utf-8")
    changes = publish.diff_trees(public, tree, tmp_path / "diff")
    assert changes == {
        "added": ["src/app.py"],
        "removed": ["gone.txt"],
        "modified": ["README.md"],
    }
    patch = (tmp_path / "diff/public.diff").read_text(encoding="utf-8")
    assert "+new" in patch and "-old" in patch
    assert not (tmp_path / "diff/.compare").exists()

    empty = tmp_path / "empty"
    empty.mkdir()
    assert publish.diff_trees(empty, tree, tmp_path / "diff2")["added"] == [
        "README.md",
        "src/app.py",
    ]


def test_policy_digest_tracks_only_policy_files(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "repo",
        {"publishing/demo/manifest.toml": "a\n", "src/app.py": "x\n"},
    )
    first, paths = publish.policy_digest(repo, "HEAD")
    assert paths == ["publishing/demo/manifest.toml"]
    (repo / "src/app.py").write_text("y\n", encoding="utf-8")
    run_git(repo, "commit", "-qam", "code")
    assert publish.policy_digest(repo, "HEAD")[0] == first
    (repo / "publishing/demo/manifest.toml").write_text("b\n", encoding="utf-8")
    run_git(repo, "commit", "-qam", "policy")
    second = publish.policy_digest(repo, "HEAD")[0]
    assert second != first
    for rel in (".github/workflows/any.yml", "AGENTS.md", "REPOSITORY_POLICY.md"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("changed\n", encoding="utf-8")
        run_git(repo, "add", rel)
        run_git(repo, "commit", "-qm", rel)
        third = publish.policy_digest(repo, "HEAD")[0]
        assert third != second
        second = third


def test_apply_replaces_working_tree_and_keeps_git(tmp_path: Path) -> None:
    checkout = make_repo(tmp_path / "public", {"old.txt": "x\n", "dir/a.txt": "a\n"})
    tree = tmp_path / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "src/new.py").write_text("new\n", encoding="utf-8")
    publish.apply_tree(tree, checkout)
    assert exported(checkout) == {"src/new.py"}
    assert (checkout / ".git").is_dir()
    assert "old.txt" in run_git(checkout, "status", "--porcelain")


def test_ci_failures_requires_success_for_each_workflow() -> None:
    sha = "a" * 40
    runs = {
        "ci.yml": [{"head_sha": sha, "conclusion": "success"}],
        "scan.yml": [{"head_sha": sha, "conclusion": "failure"}],
    }

    def fetch(url: str, token: str) -> dict[str, Any]:
        assert token == "t" and "event=push" in url and f"head_sha={sha}" in url
        name = url.split("/workflows/")[1].split("/")[0]
        return {"workflow_runs": runs.get(name, [])}

    assert publish.ci_failures(
        "o/r", sha, "main", ["ci.yml", "scan.yml", "x.yml"], "t", fetch
    ) == [
        "scan.yml",
        "x.yml",
    ]


def test_record_validates_traceability_fields(tmp_path: Path) -> None:
    entry = {
        "version": "0.1.0",
        "source_sha": "a" * 40,
        "public_sha": "b" * 40,
        "bundle_sha256": "c" * 64,
        "prepare_run_id": "1",
        "receive_run_id": "2",
        "public_pull_request": "https://github.com/owner/demo/pull/3",
        "approved_by": "maintainer",
    }
    ledger = tmp_path / "releases.jsonl"
    publish.append_record(ledger, entry)
    assert json.loads(ledger.read_text())["bundle_sha256"] == "c" * 64
    with pytest.raises(publish.PublishError, match="public_sha"):
        publish.append_record(ledger, {**entry, "public_sha": "short"})


def test_manifest_rejects_unknown_keys(tmp_path: Path) -> None:
    with pytest.raises(publish.PublishError, match="unknown keys"):
        write_manifest(tmp_path / "m.toml", extra="\n[extra]\nx = 1\n")


PRODUCT_MANIFEST = ROOT / "publishing/agent-cluster/manifest.toml"


@pytest.mark.skipif(
    not PRODUCT_MANIFEST.exists(), reason="publishing policy is development-only"
)
def test_product_manifest_exports_this_repository(tmp_path: Path) -> None:
    manifest = publish.load_manifest(PRODUCT_MANIFEST)
    report = publish.export_tree(ROOT, "HEAD", manifest, tmp_path / "release")
    files = exported(tmp_path / "release")
    assert "src/agentcluster/__init__.py" in files
    assert ".github/workflows/publish-receive.yml" in files
    assert not any(
        path.startswith(("publishing/", "docs/release/")) or path.endswith("AGENTS.md")
        for path in files
    )
    assert ".github/workflows/publish-prepare.yml" not in files
    assert report["files"]


RECEIVE_WORKFLOW = ROOT / "publishing/public/publish-receive.yml"


@pytest.mark.skipif(
    not RECEIVE_WORKFLOW.exists(), reason="publishing policy is development-only"
)
def test_receive_workflow_keeps_source_details_out_of_public_logs() -> None:
    text = RECEIVE_WORKFLOW.read_text(encoding="utf-8")
    steps = text.split("      - name: ")
    checkout = next(s for s in steps if s.startswith("Check out the source commit"))
    assert "actions/checkout" not in checkout
    assert "> /dev/null 2>&1" in checkout
    # The source repository is never checked out by the verbose action.
    assert "ref: ${{ env.SOURCE_SHA }}" not in text
    export = text.split('export --manifest "source/$SOURCE_MANIFEST"')[1]
    assert "> /dev/null 2>&1" in export.split("compare")[0]
