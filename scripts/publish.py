"""Export, check, bundle and verify the public release tree of a repository.

The release tree is built from Git objects at one commit using an explicit
allowlist, so unknown files are never published and no Git history or metadata
is copied. Only the standard library is used: the receiving workflow runs this
file before installing any project dependencies.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import ipaddress
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
BUNDLE_MANIFEST = "publish-manifest.json"
BUNDLE_TREE = "tree/"
REGULAR_MODES = {"100644": 0o644, "100755": 0o755}

# Never exported, whatever a product manifest says.
HARD_DENY = (
    "**/.git/**",
    "**/.env",
    "**/.env.*",
    "**/*.pem",
    "**/*.key",
    "**/id_rsa*",
    "**/id_ecdsa*",
    "**/id_ed25519*",
    "**/*.pfx",
    "**/*.p12",
    "**/.vault_pass*",
    "**/*.log",
    "**/*.jsonl",
    "**/.claude/**",
    "**/.codex/**",
    "**/.cursor/**",
    "**/.mcp.json",
    "**/CLAUDE.md",
    "**/CLAUDE.local.md",
    "**/AGENTS.md",
    "ansible/inventories/local/**",
)

# Files whose content defines what gets published. The receiving side pins
# their combined digest, so changing any of them needs a human-reviewed update.
POLICY_PATHS = (
    ".github/**",
    "AGENTS.md",
    "CLAUDE.md",
    "REPOSITORY_POLICY.md",
    "docs/release/dependency-license-reviews.json",
    "publishing/**",
    "scripts/audit_dependency_licenses.py",
    "scripts/publish.py",
)

ASSET_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".ico",
    ".svg",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".pdf",
    ".mp3",
    ".mp4",
    ".wav",
    ".zip",
    ".gz",
    ".whl",
}

SECRET_RULES = (
    ("private-key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    (
        "github-token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})"),
    ),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("api-key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}")),
    ("slack-token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+"),
    ),
)
UNALLOWABLE_RULES = {
    "private-key",
    "private-denylist",
    "private-denylist-missing",
    "project-license-undecided",
}
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
INTERNAL_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
) + (ipaddress.ip_network("169.254.0.0/16"),)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})")
ADO_ORG = re.compile(r"dev\.azure\.com/([^/\s\"'<>)`]+)")
VSTS_ORG = re.compile(r"\b([A-Za-z0-9-]+)\.visualstudio\.com")
WINDOWS_HOME = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+([^\\/\s\"'<>`]+)", re.I)
POSIX_HOME = re.compile(r"(?<![\w.])/home/([A-Za-z_][A-Za-z0-9_.-]*)")
# Assembled so that this published file does not match its own rules.
BLOCKER_MARKER = "RELEASE" + "-BLOCKER"
SPDX = re.compile("SPDX-License-" + r"Identifier:\s*([^\s*][^*\n]*?)\s*(?:\*/|-->|$)")
SPDX_EXPRESSION = re.compile(
    r"^[A-Za-z0-9.+-]+(?: (?:AND|OR|WITH) [A-Za-z0-9.+-]+)*$|^LicenseRef-[A-Za-z0-9.-]+$"
)
COPYRIGHT = re.compile(r"\bCopyright\b\s*(?:\(c\)|©|\d{4})", re.I)
MARKDOWN_LINK = re.compile(r"\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
URL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
SEMVER = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class PublishError(Exception):
    """A release tree cannot be produced or verified."""


def glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate a repository-relative glob; ``**`` crosses directories."""
    out: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(out) + r"\Z")


def matches(patterns: Iterable[str], path: str) -> bool:
    return any(glob_regex(pattern).match(path) for pattern in patterns)


def safe_relpath(path: str) -> str:
    parts = path.split("/")
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or "\0" in path
        or re.match(r"^[A-Za-z]:", path)
        or any(part in ("", ".", "..") for part in parts)
        or parts[0] == ".git"
    ):
        raise PublishError(f"unsafe path: {path!r}")
    return path


@dataclass(frozen=True)
class Allow:
    path: str
    rule: str
    reason: str


@dataclass(frozen=True)
class Asset:
    path: str
    license: str
    source: str


@dataclass(frozen=True)
class Manifest:
    product: str
    public_repository: str
    public_branch: str
    project_license: str
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    maps: tuple[tuple[str, str], ...]
    required_files: tuple[str, ...]
    required_workflows: tuple[str, ...]
    build_commands: tuple[tuple[str, ...], ...]
    forbidden_strings: tuple[str, ...] = ()
    allowed_email_domains: tuple[str, ...] = ()
    allowed_ado_organizations: tuple[str, ...] = ()
    allowed_user_names: tuple[str, ...] = ()
    allows: tuple[Allow, ...] = ()
    assets: tuple[Asset, ...] = field(default_factory=tuple)


def _strings(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise PublishError(f"manifest: {name} must be a list of non-empty strings")
    return tuple(value)


def _table(value: object, name: str, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PublishError(f"manifest: {name} must be a table")
    unknown = set(value) - keys
    if unknown:
        raise PublishError(f"manifest: unknown keys in {name}: {sorted(unknown)}")
    return value


def _records(value: object, name: str, keys: tuple[str, ...]) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise PublishError(f"manifest: {name} must be an array of tables")
    records = []
    for item in value:
        table = _table(item, name, set(keys))
        if set(table) != set(keys) or not all(
            isinstance(table[key], str) and table[key].strip() for key in keys
        ):
            raise PublishError(f"manifest: each {name} needs non-empty {keys}")
        records.append(table)
    return records


def load_manifest(path: Path) -> Manifest:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PublishError(f"manifest {path}: {exc}") from exc
    top = _table(
        data,
        "manifest",
        {
            "schema_version",
            "product",
            "public_repository",
            "public_branch",
            "project_license",
            "required_files",
            "required_workflows",
            "files",
            "build",
            "scan",
            "assets",
        },
    )
    if top.get("schema_version") != SCHEMA_VERSION:
        raise PublishError(f"manifest: schema_version must be {SCHEMA_VERSION}")
    for key in ("product", "public_repository", "public_branch"):
        if not isinstance(top.get(key), str) or not top[key]:
            raise PublishError(f"manifest: {key} must be a non-empty string")
    if not REPOSITORY.match(top["public_repository"]):
        raise PublishError("manifest: public_repository must be OWNER/NAME")
    license_id = top.get("project_license", "")
    if not isinstance(license_id, str):
        raise PublishError("manifest: project_license must be a string")
    files = _table(top.get("files"), "files", {"include", "exclude", "map"})
    maps = tuple(
        (safe_relpath(item["source"]), safe_relpath(item["target"]))
        for item in _records(files.get("map", []), "files.map", ("source", "target"))
    )
    build = _table(top.get("build", {}), "build", {"commands"})
    commands = build.get("commands", [])
    if not isinstance(commands, list):
        raise PublishError("manifest: build.commands must be a list")
    scan = _table(
        top.get("scan", {}),
        "scan",
        {
            "forbidden_strings",
            "allowed_email_domains",
            "allowed_ado_organizations",
            "allowed_user_names",
            "allow",
        },
    )
    return Manifest(
        product=top["product"],
        public_repository=top["public_repository"],
        public_branch=top["public_branch"],
        project_license=license_id.strip(),
        include=_strings(files.get("include"), "files.include"),
        exclude=_strings(files.get("exclude", []), "files.exclude"),
        maps=maps,
        required_files=tuple(
            safe_relpath(item)
            for item in _strings(top.get("required_files", []), "required_files")
        ),
        required_workflows=_strings(
            top.get("required_workflows", []), "required_workflows"
        ),
        build_commands=tuple(
            _strings(command, "build.commands[]") for command in commands
        ),
        forbidden_strings=_strings(
            scan.get("forbidden_strings", []), "scan.forbidden_strings"
        ),
        allowed_email_domains=tuple(
            item.lower()
            for item in _strings(
                scan.get("allowed_email_domains", []), "scan.allowed_email_domains"
            )
        ),
        allowed_ado_organizations=_strings(
            scan.get("allowed_ado_organizations", []), "scan.allowed_ado_organizations"
        ),
        allowed_user_names=_strings(
            scan.get("allowed_user_names", []), "scan.allowed_user_names"
        ),
        allows=tuple(
            Allow(**item)
            for item in _records(
                scan.get("allow", []), "scan.allow", ("path", "rule", "reason")
            )
        ),
        assets=tuple(
            Asset(
                path=safe_relpath(item["path"]),
                **{k: item[k] for k in ("license", "source")},
            )
            for item in _records(
                top.get("assets", []), "assets", ("path", "license", "source")
            )
        ),
    )


def git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=False
    )
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise PublishError(f"git {args[0]} failed: {message}")
    return result.stdout


def resolve_commit(repo: Path, rev: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").decode().strip()


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str
    obj: str
    path: str


def list_tree(repo: Path, commit: str) -> list[TreeEntry]:
    entries = []
    for record in git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, kind, obj = meta.decode().split()
        entries.append(TreeEntry(mode, kind, obj, path.decode("utf-8")))
    return entries


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _empty_dir(path: Path) -> None:
    if path.exists() and any(path.iterdir()):
        raise PublishError(f"output directory is not empty: {path}")
    path.mkdir(parents=True, exist_ok=True)


def _write_file(root: Path, rel: str, data: bytes, mode: int) -> None:
    dest = root.joinpath(*safe_relpath(rel).split("/"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    dest.chmod(mode)


def export_tree(repo: Path, rev: str, manifest: Manifest, out: Path) -> dict[str, Any]:
    """Write allowlisted blobs of one commit to ``out`` and describe the result."""
    commit = resolve_commit(repo, rev)
    entries = list_tree(repo, commit)
    by_path = {entry.path: entry for entry in entries}
    mapped_sources = {source for source, _ in manifest.maps}
    selected: dict[str, tuple[str, TreeEntry]] = {}
    excluded: list[dict[str, str]] = []
    used_patterns: set[str] = set()
    for entry in entries:
        path = entry.path
        hits = [
            pattern for pattern in manifest.include if glob_regex(pattern).match(path)
        ]
        used_patterns.update(hits)
        if matches(HARD_DENY, path):
            reason = "hard-deny"
        elif matches(manifest.exclude, path):
            reason = "excluded"
        elif not hits:
            reason = "not-allowlisted"
        else:
            reason = ""
        if reason:
            if path not in mapped_sources:
                excluded.append({"path": path, "reason": reason})
            continue
        if entry.mode not in REGULAR_MODES:
            raise PublishError(
                f"{path}: git mode {entry.mode} is not exportable "
                "(symlinks and submodules are never published)"
            )
        selected[path] = (path, entry)
    for source, target in manifest.maps:
        entry_or_none = by_path.get(source)
        if entry_or_none is None:
            raise PublishError(f"mapped source does not exist: {source}")
        if entry_or_none.mode not in REGULAR_MODES:
            raise PublishError(f"mapped source is not a regular file: {source}")
        if matches(HARD_DENY, source) or matches(HARD_DENY, target):
            raise PublishError(f"mapping {source} -> {target} is hard-denied")
        if target in selected and selected[target][0] != source:
            raise PublishError(f"mapping target already exported: {target}")
        selected[target] = (source, entry_or_none)
    _empty_dir(out)
    files = []
    for target in sorted(selected):
        source, entry = selected[target]
        data = git(repo, "cat-file", "blob", entry.obj)
        _write_file(out, target, data, REGULAR_MODES[entry.mode])
        record: dict[str, Any] = {
            "path": target,
            "mode": entry.mode,
            "sha256": sha256_bytes(data),
            "size": len(data),
        }
        if source != target:
            record["source"] = source
        files.append(record)
    return {
        "source_sha": commit,
        "files": files,
        "excluded": excluded,
        "unmatched_include": sorted(set(manifest.include) - used_patterns),
    }


def tree_index(root: Path) -> dict[str, tuple[str, str]]:
    """Map relative paths to (sha256, git mode), ignoring a top-level ``.git``."""
    index: dict[str, tuple[str, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        if current == root:
            dirnames[:] = [name for name in dirnames if name != ".git"]
        dirnames.sort()
        for name in sorted(filenames):
            path = current / name
            if path.is_symlink() or not path.is_file():
                raise PublishError(f"not a regular file: {path}")
            rel = path.relative_to(root).as_posix()
            mode = "100755" if os.stat(path).st_mode & 0o111 else "100644"
            index[rel] = (sha256_file(path), mode)
        for name in dirnames:
            if (current / name).is_symlink():
                raise PublishError(f"symlinked directory: {current / name}")
    return index


def load_denylist(path: Path) -> list[re.Pattern[str]]:
    patterns = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            try:
                patterns.append(re.compile(line[3:], re.I))
            except re.error as exc:
                raise PublishError(f"denylist line {number}: {exc}") from exc
        elif len(line) < 4:
            raise PublishError(f"denylist line {number}: literal shorter than 4")
        else:
            patterns.append(re.compile(re.escape(line), re.I))
    return patterns


def _domain_allowed(domain: str, allowed: Sequence[str]) -> bool:
    domain = domain.lower()
    return any(domain == item or domain.endswith("." + item) for item in allowed)


def _line_findings(
    line: str, manifest: Manifest, denylist: Sequence[re.Pattern[str]]
) -> set[str]:
    rules = {rule for rule, regex in SECRET_RULES if regex.search(line)}
    for match in IPV4.finditer(line):
        try:
            address = ipaddress.ip_address(match.group(0))
        except ValueError:
            continue
        if any(address in network for network in INTERNAL_NETWORKS):
            rules.add("internal-ipv4")
    for match in EMAIL.finditer(line):
        if not _domain_allowed(match.group(1), manifest.allowed_email_domains):
            rules.add("email-address")
    organizations = [
        urllib.parse.unquote(match.group(1)) for match in ADO_ORG.finditer(line)
    ] + [match.group(1) for match in VSTS_ORG.finditer(line)]
    if any(org not in manifest.allowed_ado_organizations for org in organizations):
        rules.add("azure-devops-organization")
    users = [match.group(1) for match in WINDOWS_HOME.finditer(line)] + [
        match.group(1) for match in POSIX_HOME.finditer(line)
    ]
    if any(user not in manifest.allowed_user_names for user in users):
        rules.add("user-home-path")
    lowered = line.lower()
    if any(item.lower() in lowered for item in manifest.forbidden_strings):
        rules.add("forbidden-string")
    if any(pattern.search(line) for pattern in denylist):
        rules.add("private-denylist")
    if BLOCKER_MARKER in line:
        rules.add("release-blocker")
    for match in SPDX.finditer(line):
        if match.group(1).strip() != manifest.project_license:
            rules.add("foreign-spdx-license")
    return rules


def _broken_links(rel: str, text: str, tree: Path) -> list[int]:
    lines = []
    base = posixpath.dirname(rel)
    for match in MARKDOWN_LINK.finditer(text):
        target = match.group(1)
        if URL_SCHEME.match(target) or target.startswith("#"):
            continue
        target = target.split("#", 1)[0].split("?", 1)[0]
        if not target:
            continue
        resolved = posixpath.normpath(
            target.lstrip("/")
            if target.startswith("/")
            else posixpath.join(base, target)
        )
        if (
            resolved.startswith("..")
            or not tree.joinpath(*resolved.split("/")).exists()
        ):
            lines.append(text.count("\n", 0, match.start()) + 1)
    return lines


def check_tree(
    tree: Path,
    manifest: Manifest,
    denylist: Sequence[re.Pattern[str]] | None,
    version: str = "",
) -> dict[str, Any]:
    """Run the content, license and documentation gates over a release tree."""
    raw: list[tuple[str, int, str]] = []
    notices: list[dict[str, Any]] = []
    assets = {asset.path for asset in manifest.assets}
    index = tree_index(tree)
    for rel in sorted(index):
        data = tree.joinpath(*rel.split("/")).read_bytes()
        is_asset = Path(rel).suffix.lower() in ASSET_SUFFIXES or b"\0" in data[:8192]
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            is_asset = True
            text = data.decode("latin-1")
        if is_asset:
            if rel not in assets:
                raw.append((rel, 0, "unreviewed-asset"))
            if denylist and any(pattern.search(text) for pattern in denylist):
                raw.append((rel, 0, "private-denylist"))
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for rule in sorted(_line_findings(line, manifest, denylist or ())):
                raw.append((rel, number, rule))
            if COPYRIGHT.search(line):
                notices.append({"path": rel, "line": number})
        if rel.endswith(".md"):
            raw.extend(
                (rel, number, "broken-link")
                for number in _broken_links(rel, text, tree)
            )
    for required in manifest.required_files:
        if required not in index:
            raw.append((required, 0, "missing-required-file"))
    for asset in manifest.assets:
        if asset.path not in index:
            raw.append((asset.path, 0, "declared-asset-missing"))
    if denylist is None:
        raw.append(("<configuration>", 0, "private-denylist-missing"))
    license_id = manifest.project_license
    if not license_id:
        raw.append(("<manifest>", 0, "project-license-undecided"))
    elif not SPDX_EXPRESSION.match(license_id):
        raw.append(("<manifest>", 0, "invalid-spdx-expression"))
    if "pyproject.toml" in index:
        project = tomllib.loads((tree / "pyproject.toml").read_text("utf-8")).get(
            "project", {}
        )
        if license_id and project.get("license") != license_id:
            raw.append(("pyproject.toml", 0, "package-license-mismatch"))
        if version and project.get("version") != version:
            raw.append(("pyproject.toml", 0, "version-mismatch"))
    if version and not SEMVER.match(version):
        raw.append(("<input>", 0, "invalid-version"))
    findings, allowed = [], []
    for path, lineno, rule in raw:
        grant = next(
            (
                allow
                for allow in manifest.allows
                if allow.rule == rule
                and rule not in UNALLOWABLE_RULES
                and glob_regex(allow.path).match(path)
            ),
            None,
        )
        item = {"path": path, "line": lineno, "rule": rule}
        if grant is None:
            findings.append(item)
        else:
            allowed.append({**item, "reason": grant.reason})
    return {
        "passed": not findings,
        "files_scanned": len(index),
        "findings": findings,
        "allowed": allowed,
        "copyright_notices": notices,
    }


def diff_trees(public: Path, tree: Path, out: Path) -> dict[str, list[str]]:
    """Describe and patch the change from the public tree to the release tree."""
    before, after = tree_index(public), tree_index(tree)
    changes = {
        "added": sorted(set(after) - set(before)),
        "removed": sorted(set(before) - set(after)),
        "modified": sorted(
            path for path in set(before) & set(after) if before[path] != after[path]
        ),
    }
    _empty_dir(out)
    work = out / ".compare"
    for name, source in (("public", public), ("release", tree)):
        dest = work / name
        dest.mkdir(parents=True)
        for rel in before if name == "public" else after:
            target = dest.joinpath(*rel.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source.joinpath(*rel.split("/")), target)
    result = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "diff",
            "--no-index",
            "--no-color",
            "--binary",
            "--no-renames",
            "public",
            "release",
        ],
        cwd=work,
        capture_output=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise PublishError(result.stderr.decode("utf-8", "replace").strip())
    (out / "public.diff").write_bytes(result.stdout)
    (out / "changes.json").write_text(json.dumps(changes, indent=2) + "\n", "utf-8")
    shutil.rmtree(work)
    return changes


def policy_digest(repo: Path, rev: str) -> tuple[str, list[str]]:
    commit = resolve_commit(repo, rev)
    entries = [
        entry for entry in list_tree(repo, commit) if matches(POLICY_PATHS, entry.path)
    ]
    lines = [
        f"{entry.mode} {sha256_bytes(git(repo, 'cat-file', 'blob', entry.obj))} {entry.path}\n"
        for entry in sorted(entries, key=lambda item: item.path)
    ]
    return sha256_bytes("".join(lines).encode()), [entry.path for entry in entries]


def write_bundle(tree: Path, metadata: dict[str, Any], out: Path) -> str:
    """Write a deterministic tar of ``tree`` plus its manifest and return sha256."""
    index = tree_index(tree)
    files = [
        {"path": rel, "mode": mode, "sha256": digest}
        for rel, (digest, mode) in sorted(index.items())
    ]
    document = {"schema_version": SCHEMA_VERSION, **metadata, "files": files}
    payload = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
    out.parent.mkdir(parents=True, exist_ok=True)

    def member(name: str, size: int, mode: int) -> tarfile.TarInfo:
        info = tarfile.TarInfo(name)
        info.size, info.mode, info.mtime = size, mode, 0
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        return info

    with tarfile.open(out, "w", format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(
            member(BUNDLE_MANIFEST, len(payload), 0o644), io.BytesIO(payload)
        )
        for item in files:
            data = tree.joinpath(*item["path"].split("/")).read_bytes()
            archive.addfile(
                member(
                    BUNDLE_TREE + item["path"], len(data), REGULAR_MODES[item["mode"]]
                ),
                io.BytesIO(data),
            )
    digest = sha256_file(out)
    out.with_name(out.name + ".sha256").write_text(f"{digest}  {out.name}\n", "ascii")
    return digest


def verify_bundle(
    bundle: Path,
    expected_sha256: str,
    out: Path,
    expect_source_sha: str = "",
    expect_public_repository: str = "",
) -> dict[str, Any]:
    """Check the bundle hash and every member, then extract the tree to ``out``."""
    expected = expected_sha256.strip().lower()
    if not HEX64.match(expected):
        raise PublishError("expected sha256 must be 64 lowercase hex characters")
    actual = sha256_file(bundle)
    if actual != expected:
        raise PublishError(f"bundle sha256 mismatch: got {actual}")
    with tarfile.open(bundle, "r:") as archive:
        members = archive.getmembers()
        names = [item.name for item in members]
        if not members or names[0] != BUNDLE_MANIFEST:
            raise PublishError("bundle manifest must be the first member")
        if len(set(names)) != len(names):
            raise PublishError("bundle has duplicate members")
        for item in members:
            if not item.isreg():
                raise PublishError(f"bundle member is not a regular file: {item.name}")
            if item.name != BUNDLE_MANIFEST:
                if not item.name.startswith(BUNDLE_TREE):
                    raise PublishError(f"unexpected bundle member: {item.name}")
                safe_relpath(item.name[len(BUNDLE_TREE) :])
        handle = archive.extractfile(members[0])
        assert handle is not None
        document: dict[str, Any] = json.loads(handle.read())
        if document.get("schema_version") != SCHEMA_VERSION:
            raise PublishError("unsupported bundle schema_version")
        declared = {item["path"]: item for item in document["files"]}
        present = {item.name[len(BUNDLE_TREE) :] for item in members[1:]}
        if set(declared) != present:
            raise PublishError("bundle members differ from its manifest")
        if expect_source_sha and document.get("source_sha") != expect_source_sha:
            raise PublishError("bundle source_sha differs from the verified source run")
        if (
            expect_public_repository
            and document.get("public_repository", "").lower()
            != expect_public_repository.lower()
        ):
            raise PublishError("bundle is destined for a different public repository")
        _empty_dir(out)
        for item in members[1:]:
            rel = item.name[len(BUNDLE_TREE) :]
            spec = declared[rel]
            content = archive.extractfile(item)
            assert content is not None
            data = content.read()
            if (
                sha256_bytes(data) != spec["sha256"]
                or spec["mode"] not in REGULAR_MODES
            ):
                raise PublishError(f"bundle file does not match manifest: {rel}")
            if (item.mode & 0o111 != 0) != (spec["mode"] == "100755"):
                raise PublishError(f"bundle file mode does not match manifest: {rel}")
            _write_file(out, rel, data, REGULAR_MODES[spec["mode"]])
    return document


def compare_trees(first: Path, second: Path) -> list[str]:
    a, b = tree_index(first), tree_index(second)
    return sorted(path for path in set(a) | set(b) if a.get(path) != b.get(path))


def apply_tree(tree: Path, checkout: Path) -> None:
    """Replace a Git checkout's working tree with ``tree``; ``.git`` is kept."""
    if not (checkout / ".git").exists():
        raise PublishError(f"not a git checkout: {checkout}")
    for child in checkout.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for rel, (_, mode) in tree_index(tree).items():
        target = checkout.joinpath(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tree.joinpath(*rel.split("/")), target)
        target.chmod(REGULAR_MODES[mode])


Fetch = Callable[[str, str], Any]


def _github_get(url: str, token: str) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def ci_failures(
    repository: str,
    sha: str,
    branch: str,
    workflows: Sequence[str],
    token: str,
    fetch: Fetch = _github_get,
) -> list[str]:
    """Return required workflows lacking a successful push run for ``sha``."""
    missing = []
    for workflow in workflows:
        query = urllib.parse.urlencode(
            {"head_sha": sha, "event": "push", "branch": branch, "per_page": 50}
        )
        url = (
            f"https://api.github.com/repos/{repository}/actions/workflows/"
            f"{urllib.parse.quote(workflow)}/runs?{query}"
        )
        runs = fetch(url, token).get("workflow_runs", [])
        if not any(
            run.get("head_sha") == sha and run.get("conclusion") == "success"
            for run in runs
        ):
            missing.append(workflow)
    return missing


def run_build(manifest: Manifest, tree: Path, workdir: Path) -> None:
    """Build and test a copy of ``tree`` so build output never enters the bundle."""
    if workdir.exists():
        raise PublishError(f"build workdir already exists: {workdir}")
    shutil.copytree(tree, workdir, symlinks=True)
    for command in manifest.build_commands:
        print("+", " ".join(command), flush=True)
        if subprocess.run(list(command), cwd=workdir, check=False).returncode != 0:
            raise PublishError(f"build command failed: {' '.join(command)}")


def append_record(ledger: Path, entry: dict[str, str]) -> dict[str, str]:
    checks = {
        "version": SEMVER,
        "source_sha": HEX40,
        "public_sha": HEX40,
        "bundle_sha256": HEX64,
        "prepare_run_id": re.compile(r"^\d+$"),
        "receive_run_id": re.compile(r"^\d+$"),
        "public_pull_request": re.compile(
            r"^https://github\.com/[\w.-]+/[\w.-]+/pull/\d+$"
        ),
        "approved_by": re.compile(r"^[A-Za-z0-9-]+$"),
    }
    for key, pattern in checks.items():
        if not pattern.match(entry.get(key, "")):
            raise PublishError(f"record: invalid {key}")
    record = {"recorded_at": datetime.now(UTC).isoformat(timespec="seconds"), **entry}
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    return record


def _write_json(path: Path | None, document: object) -> None:
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(document, indent=2, ensure_ascii=False) + "\n", "utf-8"
        )


def _summary(report: dict[str, Any]) -> str:
    lines = [
        f"{item['path']}:{item['line']}: {item['rule']}" for item in report["findings"]
    ]
    lines.append(
        f"{len(report['findings'])} finding(s), {len(report['allowed'])} allowed, "
        f"{report['files_scanned']} file(s) scanned"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("export", help="write the allowlisted tree of one commit")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--repo", type=Path, default=Path("."))
    p.add_argument("--rev", default="HEAD")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--report", type=Path)

    p = sub.add_parser("check", help="run content and license gates on a tree")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--tree", type=Path, required=True)
    p.add_argument("--denylist", type=Path, help="private identifiers, one per line")
    p.add_argument("--version", default="")
    p.add_argument("--report", type=Path)

    p = sub.add_parser("diff", help="compare a public checkout with a release tree")
    p.add_argument("--public", type=Path, required=True)
    p.add_argument("--tree", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)

    p = sub.add_parser("policy-digest", help="digest the publishing control files")
    p.add_argument("--repo", type=Path, default=Path("."))
    p.add_argument("--rev", default="HEAD")

    p = sub.add_parser("bundle", help="write the release bundle for approval")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--repo", type=Path, default=Path("."))
    p.add_argument("--rev", required=True)
    p.add_argument("--tree", type=Path, required=True)
    p.add_argument("--version", default="")
    p.add_argument("--source-repository", default="")
    p.add_argument("--run-id", default="")
    p.add_argument("--out", type=Path, required=True)

    p = sub.add_parser("verify", help="verify and extract an approved bundle")
    p.add_argument("--bundle", type=Path, required=True)
    p.add_argument("--sha256", required=True)
    p.add_argument("--expect-source-sha", default="")
    p.add_argument("--expect-public-repository", default="")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--manifest-out", type=Path)

    p = sub.add_parser("compare", help="fail unless two trees are identical")
    p.add_argument("first", type=Path)
    p.add_argument("second", type=Path)

    p = sub.add_parser("apply", help="replace a checkout's files with a tree")
    p.add_argument("--tree", type=Path, required=True)
    p.add_argument("--checkout", type=Path, required=True)

    p = sub.add_parser("ci-status", help="require successful CI runs for a commit")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--repository", required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--branch", default="main")

    p = sub.add_parser("build", help="run the manifest build commands on a copy")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--tree", type=Path, required=True)
    p.add_argument("--workdir", type=Path, required=True)

    p = sub.add_parser("show", help="print one manifest value")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("field", choices=["product", "public_repository", "public_branch"])

    p = sub.add_parser("record", help="append a published release to a ledger")
    p.add_argument("--ledger", type=Path, required=True)
    for name in (
        "version",
        "source-sha",
        "public-sha",
        "bundle-sha256",
        "prepare-run-id",
        "receive-run-id",
        "public-pull-request",
        "approved-by",
    ):
        p.add_argument(f"--{name}", required=True)

    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except PublishError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _dispatch(args: argparse.Namespace) -> int:
    command = args.command
    if command == "export":
        report = export_tree(
            args.repo, args.rev, load_manifest(args.manifest), args.out
        )
        _write_json(args.report, report)
        print(
            f"exported {len(report['files'])} file(s) from {report['source_sha']}; "
            f"{len(report['excluded'])} excluded, "
            f"{len(report['unmatched_include'])} unmatched include pattern(s)"
        )
    elif command == "check":
        denylist = load_denylist(args.denylist) if args.denylist else None
        report = check_tree(
            args.tree, load_manifest(args.manifest), denylist, args.version
        )
        _write_json(args.report, report)
        print(_summary(report))
        return 0 if report["passed"] else 1
    elif command == "diff":
        changes = diff_trees(args.public, args.tree, args.out)
        print(", ".join(f"{len(paths)} {kind}" for kind, paths in changes.items()))
    elif command == "policy-digest":
        print(policy_digest(args.repo, args.rev)[0])
    elif command == "bundle":
        manifest = load_manifest(args.manifest)
        commit = resolve_commit(args.repo, args.rev)
        if args.version and not SEMVER.match(args.version):
            raise PublishError("version must be a semantic version")
        digest = write_bundle(
            args.tree,
            {
                "product": manifest.product,
                "public_repository": manifest.public_repository,
                "version": args.version,
                "source_repository": args.source_repository,
                "source_sha": commit,
                "source_run_id": args.run_id,
                "policy_digest": policy_digest(args.repo, commit)[0],
            },
            args.out,
        )
        print(digest)
    elif command == "verify":
        document = verify_bundle(
            args.bundle,
            args.sha256,
            args.out,
            args.expect_source_sha,
            args.expect_public_repository,
        )
        _write_json(args.manifest_out, document)
        print(f"verified {len(document['files'])} file(s)")
    elif command == "compare":
        differences = compare_trees(args.first, args.second)
        for path in differences:
            print(f"differs: {path}")
        return 1 if differences else 0
    elif command == "apply":
        apply_tree(args.tree, args.checkout)
    elif command == "ci-status":
        if not HEX40.match(args.sha):
            raise PublishError("sha must be a full commit id")
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
        if not token:
            raise PublishError("GH_TOKEN or GITHUB_TOKEN is required")
        missing = ci_failures(
            args.repository,
            args.sha,
            args.branch,
            load_manifest(args.manifest).required_workflows,
            token,
        )
        for workflow in missing:
            print(f"no successful push run of {workflow} for {args.sha}")
        return 1 if missing else 0
    elif command == "build":
        run_build(load_manifest(args.manifest), args.tree, args.workdir)
    elif command == "show":
        print(getattr(load_manifest(args.manifest), args.field))
    elif command == "record":
        entry = {
            key: getattr(args, key)
            for key in (
                "version",
                "source_sha",
                "public_sha",
                "bundle_sha256",
                "prepare_run_id",
                "receive_run_id",
                "public_pull_request",
                "approved_by",
            )
        }
        print(json.dumps(append_record(args.ledger, entry), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
