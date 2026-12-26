#!/usr/bin/env bash
# Sync the fork with px86-dev/Encore-Lite and replay the iOS 15 port on top.
#
#   ios15/tools/sync_upstream.sh [--push] [--branch NAME] [--no-rebase]
#
# - Fetches upstream (branches only, no tags) and fast-forwards main to upstream/main.
# - Creates a timestamped backup branch, then rebases the port branch onto main.
# - --push: pushes main normally; pushes the rebased port branch with an explicit
#   --force-with-lease against the fetched remote tip, refusing if origin has commits
#   not reachable from any local branch.
# - --no-rebase: only fast-forward main (and push it with --push); the port branch is
#   not rebased or modified, but it is checked out at the end.
# - On a rebase conflict the script stops in the conflicted state and prints recovery steps.
set -euo pipefail

BRANCH=ios15-port
PUSH=0
REBASE=1
usage() {
  awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"
}
while [ $# -gt 0 ]; do
  case "$1" in
    --push) PUSH=1 ;;
    --branch)
      [ $# -ge 2 ] || { echo "--branch requires a branch name" >&2; exit 2; }
      case "$2" in
        ""|-*) echo "invalid branch name: $2" >&2; exit 2 ;;
      esac
      BRANCH="$2"
      shift
      ;;
    --no-rebase) REBASE=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$BRANCH" = "main" ]; then
  echo "the port branch must not be main" >&2
  exit 2
fi

ROOT=$(git rev-parse --show-toplevel)
cd "$ROOT"

git remote get-url upstream >/dev/null 2>&1 || \
  git remote add upstream https://github.com/px86-dev/Encore-Lite.git
git remote get-url origin >/dev/null 2>&1 || { echo "missing origin remote" >&2; exit 1; }

ORIGIN_URL=$(git remote get-url origin)
UPSTREAM_URL=$(git remote get-url upstream)
if [ "$ORIGIN_URL" = "$UPSTREAM_URL" ]; then
  echo "origin and upstream point to the same repository" >&2
  exit 1
fi
case "$ORIGIN_URL" in
  *px86-dev/Encore-Lite*) echo "origin must be your fork, not upstream" >&2; exit 1 ;;
esac

if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "working tree is dirty; commit or stash first" >&2
  exit 1
fi

MAIN_REF=refs/heads/main
PORT_REF="refs/heads/$BRANCH"
UPSTREAM_REF=refs/remotes/upstream/main

if ! git show-ref --verify --quiet "$PORT_REF"; then
  echo "local branch not found: $BRANCH" >&2
  exit 1
fi

ORIG_REF=$(git symbolic-ref --quiet --short HEAD || git rev-parse HEAD)
if git symbolic-ref --quiet HEAD >/dev/null; then
  ORIG_DETACHED=0
else
  ORIG_DETACHED=1
fi
restore_orig() {
  if [ "$ORIG_DETACHED" = 1 ]; then
    git checkout --detach "$ORIG_REF" >/dev/null 2>&1 || true
  elif [ "$(git branch --show-current)" != "$ORIG_REF" ]; then
    git switch "$ORIG_REF" >/dev/null 2>&1 || true
  fi
}

if ! git fetch upstream --prune --no-tags; then
  echo "failed to fetch upstream" >&2
  exit 1
fi
echo "upstream/main: $(git log -1 --format='%h %cs %s' "$UPSTREAM_REF")"

if ! git show-ref --verify --quiet "$MAIN_REF"; then
  if ! git branch main "$UPSTREAM_REF"; then
    echo "cannot create local main from upstream/main" >&2
    exit 1
  fi
fi

# Refuse before switching branches if an untracked file would be overwritten by
# checkout/merge/rebase of main or the port branch.
while IFS= read -r f; do
  [ -n "$f" ] || continue
  if [ -e "$f" ] && ! git ls-files --error-unmatch -- "$f" >/dev/null 2>&1; then
    echo "untracked file would be overwritten: $f" >&2
    exit 1
  fi
done < <(
  { git diff --name-only "$MAIN_REF..$UPSTREAM_REF" || true
    git diff --name-only "$MAIN_REF..$PORT_REF" || true
  } | sort -u
)

if ! git switch main; then
  restore_orig
  echo "cannot switch to main" >&2
  exit 1
fi
if ! git merge --ff-only "$UPSTREAM_REF"; then
  restore_orig
  echo "main has diverged from upstream/main; resolve it manually" >&2
  exit 1
fi

if [ "$PUSH" = 1 ]; then
  if ! git fetch origin --prune --no-tags; then
    restore_orig
    echo "failed to fetch origin" >&2
    exit 1
  fi
  if ! git push origin "refs/heads/main:refs/heads/main"; then
    restore_orig
    echo "failed to push main to origin" >&2
    exit 1
  fi
fi

if [ "$REBASE" = 1 ]; then
  BASE="${BRANCH}-backup-$(date +%Y%m%d-%H%M%S)"
  BACKUP="$BASE"
  n=1
  while git show-ref --verify --quiet "refs/heads/$BACKUP"; do
    BACKUP="${BASE}-${n}"
    n=$((n + 1))
  done
  git branch "$BACKUP" "$PORT_REF"
  echo "backup branch: $BACKUP"
  if ! git switch "$BRANCH"; then
    restore_orig
    echo "cannot switch to $BRANCH (is it checked out in another worktree?)" >&2
    exit 1
  fi
  if ! git rebase "$MAIN_REF"; then
    GIT_DIR=$(git rev-parse --git-dir)
    if [ -d "$GIT_DIR/rebase-merge" ] || [ -d "$GIT_DIR/rebase-apply" ]; then
      cat <<MSG

Rebase stopped on conflicts.
Fix the conflicts, then:
  git add <files>
  git rebase --continue
To abort the rebase and return to the pre-rebase port branch:
  git rebase --abort
MSG
    else
      echo "rebase failed without a conflict; the port branch was not updated." >&2
      echo "return with: git switch $BRANCH   (pre-rebase tip saved as $BACKUP)" >&2
    fi
    exit 1
  fi
  if [ "$PUSH" = 1 ]; then
    if git show-ref --verify --quiet "refs/remotes/origin/$BRANCH"; then
      REMOTE_SHA=$(git rev-parse "refs/remotes/origin/$BRANCH")
      if [ "$(git rev-list --count "$REMOTE_SHA" --not --branches)" -ne 0 ]; then
        echo "origin/$BRANCH has commits not in any local branch; refusing to force-push" >&2
        echo "pre-rebase tip saved as $BACKUP" >&2
        exit 1
      fi
      git push --force-with-lease="refs/heads/$BRANCH:$REMOTE_SHA" \
        origin "refs/heads/$BRANCH:refs/heads/$BRANCH"
    else
      git push -u origin "refs/heads/$BRANCH:refs/heads/$BRANCH"
    fi
  fi
else
  if ! git switch "$BRANCH"; then
    restore_orig
    echo "cannot switch back to $BRANCH" >&2
    exit 1
  fi
fi

echo "sync complete"
