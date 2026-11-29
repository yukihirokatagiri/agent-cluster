import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agentcluster.git_review import diff_source
from agentcluster.review import (
    ClaudeQuotaError,
    claude_result,
    claude_retry_at,
    command,
    run_review,
)


@pytest.mark.skipif(
    os.name != "posix", reason="review launcher uses POSIX process groups"
)
def test_review_process_streams_and_enforces_deadline() -> None:
    binary = [sys.executable, "-I", "-c"]
    assert (
        run_review(
            binary + ["import sys; print(sys.stdin.read().endswith('review me'))"],
            b"review me",
            5,
        )
        == "True\n"
    )
    with pytest.raises((TimeoutError, subprocess.TimeoutExpired)):
        run_review(binary + ["import time; time.sleep(10)"], b"test", 1)
    with pytest.raises(ValueError, match="output exceeded"):
        run_review(binary + ["print('x' * 2_000_000)"], b"test", 5)


def test_review_command_uses_explicit_model_and_no_shell() -> None:
    binary = Path("/usr/bin/model")
    codex = command("codex", binary, "example", "medium")
    assert "--ignore-user-config" in codex
    assert codex[-1] == "-"
    claude = command("claude", binary, "example", "medium")
    assert "--restricted" in claude
    assert claude[claude.index("--tools") + 1] == ""


def test_diff_review_pins_commits_and_ignores_worktree_changes(tmp_path: Path) -> None:
    git = [
        "git",
        "-C",
        str(tmp_path),
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run(git + ["init", "-q"], check=True)
    source = tmp_path / "sample.py"
    for line in ("committed base", "committed head"):
        source.write_text(line + "\n", encoding="utf-8")
        subprocess.run(git + ["add", "sample.py"], check=True)
        subprocess.run(git + ["commit", "-qm", line], check=True)
    source.write_text("uncommitted\n", encoding="utf-8")
    inputs = json.loads(diff_source(tmp_path, "HEAD^", "HEAD", "AC1", "HTTP 410"))
    expected = subprocess.check_output(
        git + ["rev-parse", "HEAD^", "HEAD"], text=True
    ).splitlines()
    assert [inputs["base_commit"], inputs["head_commit"]] == expected
    assert (
        inputs["acceptance_criteria"] == "AC1" and inputs["api_contract"] == "HTTP 410"
    )
    assert "+committed head" in inputs["diff"] and "uncommitted" not in inputs["diff"]
    with pytest.raises(ValueError, match="nonempty diff"):
        diff_source(tmp_path, "HEAD", "HEAD", "AC1", "")


def test_structured_review_validates_response_and_preserves_usage() -> None:
    details = {"summary": "Reviewed", "findings": [], "limitations": ["No API tests"]}
    output, usage = claude_result(
        json.dumps({"structured_output": details, "usage": {"input_tokens": 12}}),
        report=True,
    )
    assert json.loads(output) == details
    assert usage is not None and usage.input_tokens == 12
    with pytest.raises(ValueError):
        claude_result('{"result":"unexpected plain text"}', report=True)


def test_claude_reset_clock_crosses_midnight_and_falls_back() -> None:
    now = datetime(2026, 11, 28, 14, 55, tzinfo=UTC)
    assert claude_retry_at(
        "You've hit your 5-hour limit · resets 12:05am (Asia/Tokyo) · out of usage credits",
        now,
    ) == now + timedelta(minutes=11)
    assert claude_retry_at("You've hit your 5-hour limit", now) == now + timedelta(
        hours=5, minutes=1
    )
    assert claude_retry_at("Authentication failed", now) is None


@pytest.mark.skipif(
    os.name != "posix", reason="review launcher uses POSIX process groups"
)
def test_nonzero_claude_process_signals_known_quota() -> None:
    with pytest.raises(ClaudeQuotaError):
        run_review(
            [
                sys.executable,
                "-c",
                'import sys; print("You\'ve hit your 5-hour limit"); sys.exit(1)',
                "--restricted",
            ],
            b"review me",
            5,
        )
