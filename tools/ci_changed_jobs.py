"""Select conditional CI jobs from the files changed in the checked-out tree."""

import re
import subprocess
import sys

DOCS = {b"AGENTS.md", b"CONTRIBUTING.md", b"DESIGN.md", b"README.md", b"ROADMAP.md"}
NIX_ONLY = {b"flake.nix", b"flake.lock"}
DEBIAN_ONLY = {
    b"debian/control",
    b"debian/gpu-switcher.lintian-overrides",
    b"debian/gpu-switcher.manpages",
    b"debian/postinst",
    b"debian/postrm",
    b"debian/rules",
    b"debian/source/format",
    b"tools/build-deb.sh",
    b"tools/install-ci-dependencies.sh",
}


def select_jobs(base: str) -> tuple[bool, bool]:
    """Return whether to build Debian packages and run the NixOS VM, respectively."""
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        print("No usable diff base; running both jobs", file=sys.stderr)
        return True, True
    try:
        # Compare with the tree CI actually tests. Treat renames as deletion and addition.
        diff = subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD", "--"]
        )
    except (OSError, subprocess.CalledProcessError):
        print("Could not determine changed paths; running both jobs", file=sys.stderr)
        return True, True

    packages = vm = False
    for path in filter(None, diff.split(b"\0")):
        if path in DOCS or path.startswith(b"docs/"):
            continue
        if path in NIX_ONLY or path.startswith(b"nix/"):
            vm = True
        elif path in DEBIAN_ONLY:
            packages = True
        else:
            return True, True
    return packages, vm


if __name__ == "__main__":
    packages, vm = select_jobs(sys.argv[1])
    print(f"packages={str(packages).lower()}\nnixos_switching={str(vm).lower()}")
