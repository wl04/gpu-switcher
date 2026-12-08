#!/usr/bin/env bash
set -euo pipefail

if (( $# < 2 )); then
    printf 'Usage: %s UBUNTU_SOURCES PACKAGE...\n' "$0" >&2
    exit 2
fi

ubuntu_sources=$1
shift
work=$(mktemp -d)
trap 'sudo rm -rf -- "$work"' EXIT
chmod 755 "$work"
sed -E 's|^URIs:.*|URIs: https://archive.ubuntu.com/ubuntu/|' \
    "$ubuntu_sources" > "$work/canonical.sources"

for mirror in canonical runner-default; do
    sources=$ubuntu_sources
    if [[ "$mirror" == canonical ]]; then
        sources=$work/canonical.sources
    fi

    cache_dir=$work/$mirror
    mkdir -p "$cache_dir/lists" "$cache_dir/archives"
    apt_options=(
        -o "Dir::Etc::sourcelist=$sources"
        -o 'Dir::Etc::sourceparts=-'
        -o "Dir::State::lists=$cache_dir/lists"
        -o "Dir::Cache::archives=$cache_dir/archives"
        -o 'Dir::Cache::pkgcache='
        -o 'Dir::Cache::srcpkgcache='
        -o 'Acquire::Retries=0'
    )

    printf 'Fetching CI dependencies via %s\n' "$mirror" >&2
    if sudo timeout --kill-after=10s 120s apt-get "${apt_options[@]}" \
        -o APT::Update::Error-Mode=any update &&
        sudo timeout --kill-after=10s 180s apt-get "${apt_options[@]}" \
            --download-only install -y "$@"; then
        # Retry fetching, never a partially applied installation.
        sudo apt-get "${apt_options[@]}" --no-download install -y "$@"
        exit 0
    else
        fetch_status=$?
        printf 'Fetching via %s failed (exit %d)\n' "$mirror" "$fetch_status" >&2
    fi
done

exit "$fetch_status"
