#!/usr/bin/env bash
# Prepare a versioned draft PR, or publish an already verified commit on main.
set -euo pipefail
umask 022

usage() {
  printf '%s\n' 'Usage: tools/release.sh prepare <version> <bullets-file> [--dry-run]' \
    '       tools/release.sh publish <version> [--dry-run]' >&2
  exit 2
}
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

(( $# >= 2 )) || usage
mode=$1 version=$2 dry=false
shift 2
if [[ $mode == prepare ]]; then
  (( $# >= 1 )) || usage
  bullets=$(realpath -e -- "$1") || die 'cannot read the changelog bullets file'
  [[ -f $bullets && -s $bullets ]] || die 'expected a nonempty bullets file'
  awk '!/^  \* .+/ {exit 1}' "$bullets" || die "each line must start with '  * ' followed by text"
  shift
elif [[ $mode != publish ]]; then
  usage
fi
if (( $# )); then
  [[ $# == 1 && $1 == --dry-run ]] || usage
  dry=true
fi
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9]+)?$ ]] || die "invalid version: $version"

cd "$(dirname "$0")/.."
root=$PWD
status=$(git status --porcelain)
[[ -z $status ]] || die 'the working tree must be clean'
commit=$(git rev-parse HEAD)
tag="v$version"
branch="release/$version"
label=release-candidate
asset="gpu-switcher_${version}_all.deb"
if [[ -x $root/.venv/bin/python ]]; then
  export PYTHON="$root/.venv/bin/python" PATH="$root/.venv/bin:$PATH"
fi

require_main_tip() {
  local current head remote push_urls
  current=$(git -C "$root" branch --show-current)
  head=$(git -C "$root" rev-parse HEAD)
  remote=$(git ls-remote --exit-code origin refs/heads/main) || die 'cannot read origin/main'
  [[ $current == main && $head == "$commit" && ${remote%%[[:space:]]*} == "$commit" ]] || die 'start from a clean main at the exact tip of origin/main'
  push_urls=$(git remote get-url --push --all origin)
  [[ $push_urls == "$origin_url" ]] || die 'origin must have one push URL identical to its fetch URL'
}

require_unused_tag() {
  local remote
  if git rev-parse --verify --quiet "refs/tags/$tag" >/dev/null; then die "tag $tag already exists locally"; fi
  if [[ $mode == publish || $dry == false ]]; then
    remote=$(git ls-remote origin "refs/tags/$tag") || die 'cannot check remote tags'
    [[ -z $remote ]] || die "tag $tag already exists on origin"
  fi
}

current_version=$(dpkg-parsechangelog -S Version)
if [[ $mode == prepare ]]; then
  dpkg --compare-versions "$version" gt "$current_version" || die "version must be greater than $current_version"
else
  [[ $version == "$current_version" ]] || die "the committed changelog names $current_version, not $version"
fi
require_unused_tag
candidate=''
if [[ $mode == publish || $dry == false ]]; then
  origin_url=$(git remote get-url origin)
  require_main_tip
  repo=$(gh repo view "$origin_url" --json nameWithOwner --jq .nameWithOwner)
  [[ -n $repo ]] || die 'could not identify the GitHub repository for origin'
  if [[ $mode == prepare ]]; then
    remote_branch=$(git ls-remote origin "refs/heads/$branch")
    if [[ -n $remote_branch ]]; then
      number=$(gh pr list --repo "$repo" --base main --head "$branch" --state open --json number,isCrossRepository,labels \
        --jq '[.[] | select(.isCrossRepository == false and any(.labels[]; .name == "release-candidate"))][0].number // empty')
      [[ -n $number ]] || die "existing $branch has no open, labeled candidate PR; inspect the branch before adopting it"
      git fetch --no-tags --no-recurse-submodules origin "refs/heads/$branch"
      candidate=$(git rev-parse FETCH_HEAD)
      git merge-base --is-ancestor "$commit" "$candidate" || die "bring $branch up to date with origin/main before preparing it"
    fi
  fi
fi

scratch=$(mktemp -d)
worktree="$scratch/source"
cleanup() {
  cd "$root"
  if [[ -e $worktree/.git ]]; then git worktree remove --force "$worktree"; fi
  rm -rf -- "$scratch"
}
trap cleanup EXIT
git worktree add --quiet --detach "$worktree" "$commit"
cd "$worktree"

prepare_version() {
  local maintainer stamp epoch entry mode_and_blob urgency=${URGENCY:-low}
  [[ $urgency =~ ^(low|medium|high|emergency|critical)$ ]] || die "invalid Debian urgency: $urgency"
  stamp=$(LC_ALL=C date -u -R)
  if [[ -n $candidate ]]; then
    entry="$scratch/candidate-changelog"
    mode_and_blob=$(git ls-tree "$candidate" -- debian/changelog)
    [[ $mode_and_blob == '100644 blob '* ]] || die 'unexpected candidate changelog type'
    git show "$candidate:debian/changelog" > "$entry"
    [[ $(dpkg-parsechangelog -F debian -l"$entry" -S Version) == "$version" ]] || die "existing $branch is not a candidate for $version"
    sed '1,/^ -- /d' "$entry" | tail -n +2 | cmp -s - debian/changelog || die 'unexpected changes to changelog history'
    epoch=$(dpkg-parsechangelog -F debian -l"$entry" -S Timestamp)
    [[ $epoch =~ ^[0-9]+$ ]] || die 'invalid candidate changelog timestamp'
    stamp=$(LC_ALL=C date -u -R -d "@$epoch")
  fi
  maintainer=$(sed -n 's/^Maintainer: //p' debian/control)
  [[ -n $maintainer ]] || die 'no Maintainer in debian/control'
  {
    printf 'gpu-switcher (%s) unstable; urgency=%s\n\n' "$version" "$urgency"
    awk '{print}' "$bullets"
    printf '\n -- %s  %s\n\n' "$maintainer" "$stamp"
    cat debian/changelog
  } > "$scratch/changelog"
  mv -- "$scratch/changelog" debian/changelog
  sed -i "s/^version = .*/version = \"${version%-*}\"/" pyproject.toml
  sed -i "s/^__version__ = .*/__version__ = \"${version%-*}\"/" src/gpu_switcher/__init__.py
  git add -- debian/changelog pyproject.toml src/gpu_switcher/__init__.py
  if [[ -n $candidate ]] && ! git diff --cached --quiet "$candidate" -- . ':(exclude)debian/changelog'; then
    die "unexpected changes on $branch; review them separately rather than replacing them"
  fi
}

check_and_build() {
  local catalog
  grep -Fxq "version = \"${version%-*}\"" pyproject.toml && \
    grep -Fxq "__version__ = \"${version%-*}\"" src/gpu_switcher/__init__.py || die 'upstream version metadata does not match the changelog'
  make test lint lint-shell typecheck coverage
  for catalog in po/gpu-switcher-*.po; do msgfmt -c -o /dev/null "$catalog"; done
  make package
  [[ -s $scratch/$asset ]] || die "build did not produce $asset"
  lintian "$scratch/$asset"
  cp -- "$scratch/$asset" "$root/../$asset"
}

open_candidate() {
  local existing parent=${candidate:-$commit} tip tree
  # Parent the trusted, locally generated tree to the candidate without checking out remote code.
  tree=$(git write-tree)
  tip=$parent
  if [[ $tree != "$(git rev-parse "$parent^{tree}")" ]]; then
    tip=$(git commit-tree "$tree" -p "$parent" -m "Release: $version")
  fi
  require_main_tip
  existing=$(gh label list --repo "$repo" --search "$label" --json name --jq '.[] | select(.name == "release-candidate") | .name')
  if [[ -z $existing ]]; then
    gh label create "$label" --repo "$repo" --color 1d76db --description 'Versioned PR eligible for desktop preflight'
  fi
  git push --no-follow-tags origin "$tip:refs/heads/$branch"
  if [[ -n $candidate ]]; then
    printf 'Prepared %s at %s (PR #%s)\n' "$branch" "$tip" "$number"
  else
    gh pr create --repo "$repo" --base main --head "$branch" --draft --label "$label" \
      --title "Release $version" --body 'Review the version and changelog before merging. Routine CI and desktop preflight must pass on the merged commit before publication.'
  fi
}

if [[ $mode == prepare ]]; then
  prepare_version
  check_and_build
  if $dry; then echo "dry-run: prepared $version; no branch, PR or tag published"; else open_candidate; fi
  exit 0
fi

check_and_build
python3 tools/verify_release_checks.py "$repo" "$commit"

digest=$(sha256sum < "$scratch/$asset")
digest=${digest%% *}
{
  previous=$(awk '/^gpu-switcher \(/ && ++n == 2 {gsub(/[()]/, "", $2); print $2; exit}' debian/changelog)
  printf "## What's new%s\n\n" "${previous:+ (since $previous)}"
  dpkg-parsechangelog -S Changes | sed -n '/^  \* /p'
  printf '\n## Install\n\n```sh\nsudo apt install ./%s\n```\n' "$asset"
  printf '\napt resolves missing dependencies. Offline, with all dependencies present, `sudo dpkg -i` also works.\n'
  printf '\n## Checksum\n\n```\nsha256  %s\nfile    %s\n```\n' "$digest" "$asset"
} > "$scratch/notes"
require_unused_tag
require_main_tip
if $dry; then echo "dry-run: $tag can be published at $commit; no tag or release created"; exit 0; fi
git tag -a "$tag" "$commit" -m "Release $version" -m "sha256  $digest"
git push --no-follow-tags origin "refs/tags/$tag"
gh release create "$tag" "$scratch/$asset" --repo "$repo" --verify-tag --title "$version" --notes-file "$scratch/notes"
