"""Verify hosted test evidence for the commit being tagged."""

import json
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

DESKTOP_WORKFLOW = "desktop-preflight.yml"
CI_WORKFLOW = "ci.yml"
REQUIRED_CI_JOBS = {"packages", "nixos-switching"}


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


@dataclass(frozen=True)
class VerifiedRun:
    url: str
    listing: str
    run_id: int
    attempt: int

    def verify_current(self) -> None:
        """Reject evidence superseded by a new run or rerun."""
        runs = _api_rows(self.listing, "workflow_runs")
        if not runs or (
            runs[0]["id"],
            runs[0]["run_attempt"],
            runs[0]["status"],
            runs[0]["conclusion"],
        ) != (self.run_id, self.attempt, "completed", "success"):
            raise ValueError(
                f"{self.url} changed during release verification; try again"
            )


def _passing_run_jobs(
    repo: str, commit: str, workflow: str, *, allow_dispatch: bool = False
) -> tuple[VerifiedRun, list[dict[str, Any]]]:
    api = f"repos/{repo}/actions"
    filters = "" if allow_dispatch else "&event=push&branch=main"
    listing = f"{api}/workflows/{workflow}/runs?head_sha={commit}{filters}&per_page=1"
    runs = _api_rows(listing, "workflow_runs")
    if not runs:
        raise ValueError(f"no {workflow} run for {commit}")
    run = runs[0]
    url = f"https://github.com/{repo}/actions/runs/{run['id']}"
    main_push = run["event"] == "push" and run["head_branch"] == "main"
    dispatch = allow_dispatch and run["event"] == "workflow_dispatch"
    if not (
        run["path"] == f".github/workflows/{workflow}"
        and (main_push or dispatch)
        and (run["head_repository"] or {}).get("full_name") == repo
        and run["head_sha"] == commit
        and run["status"] == "completed"
        and run["conclusion"] == "success"
    ):
        raise ValueError(f"{url} is not a successful {workflow} run for {commit}")

    attempt = f"{api}/runs/{run['id']}/attempts/{run['run_attempt']}/jobs"
    return VerifiedRun(url, listing, run["id"], run["run_attempt"]), [
        job
        for job in _api_rows(attempt, "jobs")
        if job["head_sha"] == commit
        and job["status"] == "completed"
        and job["conclusion"] == "success"
    ]


def verify_desktop_run(repo: str, commit: str) -> VerifiedRun:
    """Return the passing desktop run evidence or raise ValueError."""
    run, jobs = _passing_run_jobs(repo, commit, DESKTOP_WORKFLOW, allow_dispatch=True)
    if any(
        job["name"] == "desktops"
        and any(
            step["name"] == f"Test desktops at {commit}"
            and step["status"] == "completed"
            and step["conclusion"] == "success"
            for step in job["steps"]
        )
        for job in jobs
    ):
        return run
    raise ValueError(f"{run.url} has no passing desktop test step for {commit}")


def verify_ci_run(repo: str, commit: str) -> VerifiedRun:
    """Return the passing main CI evidence or raise ValueError."""
    run, jobs = _passing_run_jobs(repo, commit, CI_WORKFLOW)
    missing = sorted(REQUIRED_CI_JOBS - {job["name"] for job in jobs})
    if missing:
        raise ValueError(
            f"{run.url} has no passing {', '.join(missing)} job(s) for {commit}"
        )
    return run


if __name__ == "__main__":
    try:
        desktop = verify_desktop_run(sys.argv[1], sys.argv[2])
        ci = verify_ci_run(sys.argv[1], sys.argv[2])
        desktop.verify_current()
        ci.verify_current()
        print(f"Desktop preflight: {desktop.url}\nRoutine CI: {ci.url}")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        sys.exit(f"release checks not verified: {exc}")
