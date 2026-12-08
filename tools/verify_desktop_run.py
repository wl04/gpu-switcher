"""Verify GitHub's desktop test evidence for the commit being tagged."""

import json
import subprocess
import sys
from typing import Any

WORKFLOW = "desktop-preflight.yml"


def _api_rows(endpoint: str, field: str) -> list[dict[str, Any]]:
    try:
        rows = json.loads(subprocess.check_output(["gh", "api", endpoint]))[field]
    except (
        OSError,
        subprocess.CalledProcessError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        raise ValueError(f"could not read {field} from GitHub Actions") from exc
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"unexpected GitHub Actions response for {field}")
    return rows


def verify_desktop_run(repo: str, commit: str) -> str:
    """Return the passing run URL or raise ValueError if publication must stop."""
    api = f"repos/{repo}/actions"
    listing = f"{api}/workflows/{WORKFLOW}/runs?head_sha={commit}&per_page=1"
    runs = _api_rows(listing, "workflow_runs")
    if not runs:
        raise ValueError(f"no {WORKFLOW} run for {commit}")
    run = runs[0]
    url = f"https://github.com/{repo}/actions/runs/{run['id']}"
    main_push = run["event"] == "push" and run["head_branch"] == "main"
    if not (
        run["path"] == f".github/workflows/{WORKFLOW}"
        and (main_push or run["event"] == "workflow_dispatch")
        and (run["head_repository"] or {}).get("full_name") == repo
        and run["head_sha"] == commit
        and run["status"] == "completed"
        and run["conclusion"] == "success"
    ):
        raise ValueError(f"{url} is not a successful desktop run for {commit}")

    attempt = f"{api}/runs/{run['id']}/attempts/{run['run_attempt']}/jobs"
    jobs = _api_rows(attempt, "jobs")
    for job in jobs:
        if (
            job["name"] == "desktops"
            and job["head_sha"] == commit
            and job["status"] == "completed"
            and job["conclusion"] == "success"
            and any(
                step["name"] == f"Test desktops at {commit}"
                and step["status"] == "completed"
                and step["conclusion"] == "success"
                for step in job["steps"]
            )
        ):
            return url
    raise ValueError(f"{url} has no passing desktop test step for {commit}")


if __name__ == "__main__":
    try:
        print(verify_desktop_run(sys.argv[1], sys.argv[2]))
    except (ValueError, KeyError, TypeError) as exc:
        sys.exit(f"desktop preflight not verified: {exc}")
