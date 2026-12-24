#!/usr/bin/env bash
# The standing signal of the daily scan of the published image: one open issue
# while it fails, closed by the first scan that passes again. A red scheduled
# run is easy to miss; an open issue is not.
#
#   scripts/scan-issue.sh open  <title> <run-url>   open the issue, once
#   scripts/scan-issue.sh close <title> <run-url>   close it, if it is open
#
# Needs `gh` and `jq`, GH_TOKEN with issues: write, and GITHUB_REPOSITORY.
set -euo pipefail

action="${1:?usage: scripts/scan-issue.sh open|close <title> <run-url>}"
title="${2:?missing the issue title}"
run_url="${3:?missing the run URL}"
repository="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set}"

# The open issue with exactly this title, if any.
number="$(gh issue list --repo "$repository" --state open --limit 100 --json number,title |
  jq --raw-output --arg title "$title" 'map(select(.title == $title)) | first | .number // empty')"

case "$action" in
  open)
    if [ -n "$number" ]; then
      echo "issue #$number is already open"
      exit 0
    fi
    gh issue create --repo "$repository" --title "$title" --body "The daily scan of \`ghcr.io/$repository:latest\` failed: $run_url

Most often Debian has fixed a package the published image still carries, and a patch release rebuilds it (\`CONTRIBUTING.md\`, *Releases*). The run's log says which package, or whether the scan itself broke.

This issue closes by itself with the first scan that passes again."
    ;;
  close)
    if [ -z "$number" ]; then
      echo "no open issue to close"
      exit 0
    fi
    gh issue close "$number" --repo "$repository" --comment "The scan passes again: $run_url"
    ;;
  *)
    echo "unknown action: $action" >&2
    exit 2
    ;;
esac
