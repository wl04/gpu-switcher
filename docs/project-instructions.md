# Project instructions

## CI maintenance

- Keep `check` (including headless and private Xvfb coverage) and `nix-package` on every PR and push to `main`. Neither requires Docker. Keep Debian packaging and the NixOS VM conditional at the job level, not behind workflow path filters.
- When changing build inputs, review `tools/ci_changed_jobs.py` and its tests. Add a skip exception only for a path proven irrelevant to that job. Shared and unknown paths, renames out of shared paths, and unavailable diffs must not suppress checks. `debian/changelog`, `debian/copyright`, and `debian/gpu-switcher-helper.service` are shared inputs, not Debian-only files.
- Keep the `packages` and `nixos-switching` job names and their release evidence in sync with `tools/verify_release_checks.py`. A release diff must run both jobs on the push to `main`; test both selection and rejection of missing, skipped, failed, or wrong-SHA evidence when changing the policy.

## Release maintenance

- Use the Python interpreter and pinned tools described in [Contributing](../CONTRIBUTING.md#setup). Run the [routine checks](../CONTRIBUTING.md#checks) for ordinary changes.
- Reserve `make test-desktops` for the **merged** commit of a same-repository `release-candidate` PR into `main`, or an explicit maintainer dispatch. PR updates and ordinary `main` pushes must not start Docker. A changelog change alone is not proof of a release merge. Keep both compositors isolated from the host; simulated switching does not prove a physical GPU switch.
- Prepare version and changelog changes on the release PR before release verification. Publish only from clean `main` at `origin/main`, with passing routine Debian packaging, NixOS VM, and desktop preflight for the **exact commit being tagged**. A skipped job, an earlier SHA, a superseded attempt, or an API failure cannot authorize publication. Keep the desktop workflow and `tools/verify_release_checks.py` in sync when changing what constitutes a passing preflight.
- Build candidates locally from trusted `main`, not by executing a fetched PR tree. Only update an existing labeled release PR with the expected version-only changes. Keep Git and GitHub pointed at the same repository; recheck `origin/main` after hosted verification and before tagging.
- Follow the [release runbook](../CONTRIBUTING.md#releasing). Test release changes with disposable Git remotes and simulated GitHub responses. Never use a production tag, release, or merge to exercise the tooling.
