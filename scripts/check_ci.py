"""
Local CI Parity Runner & Remote GitHub Actions / GitLab Pipeline Watcher.

Usage:
    python scripts/check_ci.py --local           # Run Ruff, AST health check, Alembic head check, Pytest
    python scripts/check_ci.py --watch           # Poll GitHub Actions (and GitLab if GITLAB_TOKEN set) for HEAD
    python scripts/check_ci.py --local --watch   # Run local CI checks then watch remote run
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def _run_step(cmd: list[str], label: str) -> None:
    print(f"\n==> {label}: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=ROOT)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)


def _detect_github_repo() -> str:
    override = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if override:
        return override
    try:
        url = subprocess.check_output(
            ["git", "remote", "get-url", "origin"], cwd=ROOT, text=True
        ).strip()
        m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def _detect_gitlab_api() -> str:
    override = os.environ.get("GITLAB_API_PROJECT_URL", "").strip()
    if override:
        return override
    try:
        url = subprocess.check_output(
            ["git", "remote", "get-url", "gitlab"], cwd=ROOT, text=True
        ).strip()
        m = re.search(r"(?:@|https?://)([^/:]+)[:/](.+?)(?:\.git)?$", url)
        if m:
            host, path = m.group(1), urllib.parse.quote(m.group(2), safe="")
            return f"https://{host}/api/v4/projects/{path}/pipelines"
    except Exception:
        pass
    return ""


def run_local_checks() -> None:
    py = sys.executable
    _run_step([py, "-m", "ruff", "check", "."], "Ruff Lint")
    _run_step([py, "scripts/health_check.py"], "Hexagonal Boundary Health Check")

    heads_out = subprocess.check_output(
        [py, "-m", "alembic", "heads"], cwd=ROOT, text=True
    ).strip().splitlines()
    if len(heads_out) != 1:
        print(f"ERROR: Expected single Alembic head, found {len(heads_out)}: {heads_out}")
        raise SystemExit(1)
    print(f"==> Alembic Single Head Verified: {heads_out[0]}")

    _run_step(
        [py, "-m", "pytest", "tests/", "-q", "--no-header", "-p", "no:cacheprovider"],
        "Full Pytest Suite",
    )


def _http_json(url: str, headers: dict[str, str] | None = None) -> dict | list:
    req_headers = {"User-Agent": "event-manager-ci-watcher", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _print_github_jobs(jobs_url: str) -> None:
    try:
        jobs_data = _http_json(jobs_url)
    except Exception as exc:
        print(f"  (could not fetch job details: {exc})")
        return

    for job in jobs_data.get("jobs", []):
        print(f"  Job [{job.get('name')}]: status={job.get('status')} conclusion={job.get('conclusion')}")
        for step in job.get("steps", []):
            if step.get("conclusion") not in (None, "success", "skipped"):
                print(
                    f"    -> FAILED step #{step.get('number')} '{step.get('name')}': "
                    f"{step.get('conclusion')}"
                )


def watch_github_actions(head_sha: str, timeout_s: int = 360, poll_s: int = 10) -> int:
    github_repo = _detect_github_repo()
    if not github_repo:
        print("ERROR: Could not detect GitHub repository from 'origin' remote or GITHUB_REPOSITORY.")
        return 1

    print(f"\n==> Watching GitHub Actions ({github_repo}) for commit {head_sha[:7]}...")
    url = f"https://api.github.com/repos/{github_repo}/actions/runs?per_page=10"
    deadline = time.monotonic() + timeout_s
    last_state = ""

    while time.monotonic() < deadline:
        try:
            payload = _http_json(url)
        except urllib.error.HTTPError as exc:
            print(f"GitHub API HTTP {exc.code}: {exc.reason}")
            time.sleep(poll_s)
            continue
        except Exception as exc:
            print(f"GitHub API error: {exc}")
            time.sleep(poll_s)
            continue

        matching = [r for r in payload.get("workflow_runs", []) if r.get("head_sha") == head_sha]
        if not matching:
            if last_state != "waiting_for_run":
                print("  Waiting for GitHub Actions workflow run to appear...")
                last_state = "waiting_for_run"
            time.sleep(poll_s)
            continue

        run = matching[0]
        status = run.get("status")
        conclusion = run.get("conclusion")
        state_key = f"{status}:{conclusion}"
        if state_key != last_state:
            print(
                f"  Run #{run.get('run_number')} ({run.get('name')}): "
                f"status={status}, conclusion={conclusion}\n  URL: {run.get('html_url')}"
            )
            last_state = state_key

        if status == "completed":
            _print_github_jobs(run["jobs_url"])
            return 0 if conclusion == "success" else 1

        time.sleep(poll_s)

    print("ERROR: Timed out waiting for GitHub Actions completion.")
    return 1


def check_gitlab_optional(head_sha: str) -> None:
    token = os.environ.get("GITLAB_TOKEN", "").strip()
    gitlab_url = _detect_gitlab_api()
    if not token or not gitlab_url:
        print("\n==> GitLab pipeline check skipped (GITLAB_TOKEN not set; private repo requires token).")
        return
    try:
        pipelines = _http_json(f"{gitlab_url}?sha={head_sha}", headers={"PRIVATE-TOKEN": token})
        if isinstance(pipelines, list) and pipelines:
            p = pipelines[0]
            print(f"\n==> GitLab Pipeline #{p.get('id')}: status={p.get('status')} ({p.get('web_url')})")
        else:
            print(f"\n==> GitLab: no pipeline found yet for {head_sha[:7]}")
    except Exception as exc:
        print(f"\n==> GitLab API check failed: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run local CI parity checks and watch remote CI status.")
    parser.add_argument("--local", action="store_true", help="Run Ruff, health check, Alembic head check, and Pytest.")
    parser.add_argument("--watch", action="store_true", help="Poll GitHub Actions until HEAD commit completes.")
    parser.add_argument("--sha", type=str, default="", help="Override commit SHA (defaults to git HEAD).")
    parser.add_argument("--timeout", type=int, default=360, help="Max wait seconds for --watch.")
    args = parser.parse_args()

    if not args.local and not args.watch:
        args.local = True

    if args.local:
        run_local_checks()

    if args.watch:
        sha = args.sha.strip() or subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        check_gitlab_optional(sha)
        return watch_github_actions(sha, timeout_s=args.timeout)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
