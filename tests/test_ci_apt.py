"""Tests for the Debian CI dependency installer without a network or root access."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[1] / "tools" / "install-ci-dependencies.sh"

FAKE_APT_GET = """#!/usr/bin/env bash
set -euo pipefail
stage=
for arg do
    case "$arg" in
        Dir::Etc::sourcelist=*) sources=${arg#*=} ;;
        update) stage=update ;;
        --download-only) stage=download ;;
        --no-download) stage=install ;;
    esac
done
grep -Fxq 'Suites: resolute resolute-updates' "$sources"
grep -Fxq 'Suites: resolute-security' "$sources"
[[ $(grep -Fxc 'Signed-By: /example/ubuntu-archive-keyring.gpg' "$sources") == 2 ]]
mapfile -t uris < <(awk '/^URIs:/ {print $2}' "$sources")
[[ ${#uris[@]} == 2 ]]
uri=${uris[0]}
case "$uri" in
    https://archive.ubuntu.com/ubuntu/) [[ ${uris[1]} == "$uri" ]] ;;
    https://runner.example/ubuntu/) [[ ${uris[1]} == https://security.example/ubuntu/ ]] ;;
    *) exit 1 ;;
esac
case "$stage" in
    update) [[ ${APT_DEADLINE:-} == 120s ]] ;;
    download) [[ ${APT_DEADLINE:-} == 180s ]] ;;
    install) [[ -z ${APT_DEADLINE:-} ]] ;;
    *) exit 1 ;;
esac
printf '%s %s\\n' "$uri" "$stage" >> "$APT_LOG"
case "$uri $stage" in
    "https://archive.ubuntu.com/ubuntu/ $CANONICAL_FAILURE") exit 124 ;;
    "https://runner.example/ubuntu/ $DEFAULT_FAILURE") exit 124 ;;
    *' install') exit "$INSTALL_STATUS" ;;
esac
"""

CANONICAL = "https://archive.ubuntu.com/ubuntu/"
DEFAULT = "https://runner.example/ubuntu/"


class InstallCiDependenciesTests(unittest.TestCase):
    def setUp(self) -> None:
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.workspace = Path(workspace)
        self.sources = self.workspace / "ubuntu.sources"
        self.sources.write_text(
            f"Types: deb\nURIs: {DEFAULT}\n"
            "Suites: resolute resolute-updates\n"
            "Signed-By: /example/ubuntu-archive-keyring.gpg\n\n"
            "Types: deb\nURIs: https://security.example/ubuntu/\n"
            "Suites: resolute-security\n"
            "Signed-By: /example/ubuntu-archive-keyring.gpg\n",
            encoding="utf-8",
        )
        self.log = self.workspace / "apt.log"
        for name, script in {
            "sudo": '#!/usr/bin/env bash\nSIMULATED_ROOT=1 exec "$@"\n',
            "timeout": (
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                "[[ ${SIMULATED_ROOT:-} == 1 && $1 == --kill-after=10s ]]\n"
                'export APT_DEADLINE=$2\nshift 2\nexec "$@"\n'
            ),
            "apt-get": FAKE_APT_GET,
        }.items():
            command = self.workspace / name
            command.write_text(script, encoding="utf-8")
            command.chmod(0o700)

    def run_installer(
        self,
        *,
        canonical_failure: str = "",
        default_failure: str = "",
        install_status: int = 0,
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        result = subprocess.run(
            ["bash", str(INSTALLER), str(self.sources), "gettext"],
            env={
                **os.environ,
                "PATH": f"{self.workspace}:{os.environ['PATH']}",
                "APT_LOG": str(self.log),
                "CANONICAL_FAILURE": canonical_failure,
                "DEFAULT_FAILURE": default_failure,
                "INSTALL_STATUS": str(install_status),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        calls = (
            self.log.read_text(encoding="utf-8").splitlines()
            if self.log.exists()
            else []
        )
        return result, calls

    def test_install_uses_canonical_mirror_when_download_succeeds(self) -> None:
        result, calls = self.run_installer()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            calls,
            [f"{CANONICAL} update", f"{CANONICAL} download", f"{CANONICAL} install"],
        )

    def test_install_falls_back_before_installing_when_download_times_out(self) -> None:
        result, calls = self.run_installer(canonical_failure="download")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            calls,
            [
                f"{CANONICAL} update",
                f"{CANONICAL} download",
                f"{DEFAULT} update",
                f"{DEFAULT} download",
                f"{DEFAULT} install",
            ],
        )

    def test_install_reports_failure_when_neither_index_refresh_succeeds(self) -> None:
        result, calls = self.run_installer(
            canonical_failure="update", default_failure="update"
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [f"{CANONICAL} update", f"{DEFAULT} update"])

    def test_install_does_not_retry_when_local_install_fails(self) -> None:
        result, calls = self.run_installer(install_status=42)

        self.assertEqual(result.returncode, 42)
        self.assertEqual(
            calls,
            [f"{CANONICAL} update", f"{CANONICAL} download", f"{CANONICAL} install"],
        )
