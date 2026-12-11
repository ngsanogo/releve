#!/usr/bin/env sh
# Validate a commit message file against Conventional Commits 1.0.0
# https://www.conventionalcommits.org/en/v1.0.0/
#
# Usage: validate-conventional-commit.sh <path-to-commit-msg-file>
set -eu

msg_file="${1:-}"
if [ -z "$msg_file" ] || [ ! -f "$msg_file" ]; then
  echo "usage: $0 <commit-msg-file>" >&2
  exit 2
fi

# Strip comment lines (# ...) that git may leave in the message file.
subject="$(
  grep -v '^#' "$msg_file" | sed '/./,$!d' | head -n 1 | tr -d '\r'
)"

if [ -z "$subject" ]; then
  echo "error: empty commit message" >&2
  exit 1
fi

# Allow automated merge / revert wrappers to skip the subject grammar.
skip_subject=0
case "$subject" in
  "Merge "*|"Revert "*|"fixup! "*|"squash! "*)
    skip_subject=1
    ;;
esac

if [ "$skip_subject" -eq 0 ]; then

# <type>[optional scope][optional !]: <description>
# Types follow the Angular convention.
# Description must be non-empty and must not end with a period.
if ! printf '%s\n' "$subject" | grep -Eq \
  '^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([a-zA-Z0-9][a-zA-Z0-9._/-]*\))?(!)?: [^[:space:]].*$'
then
  cat >&2 <<'EOF'
error: commit message does not follow Conventional Commits 1.0.0

  <type>[optional scope][optional !]: <description>

  [optional body]

  [optional footer(s)]

Allowed types: feat, fix, docs, style, refactor, perf, test, build, ci, chore, revert

Examples:
  feat(gateway): reserve quota before every call
  fix(store): keep richer upserts over poorer answers
  docs: document the release dry-run
  chore(deps)!: drop support for an old exporter

  BREAKING CHANGE: the exporter is removed.

Spec: https://www.conventionalcommits.org/en/v1.0.0/
EOF
  echo >&2
  echo "got: $subject" >&2
  exit 1
fi

# Prefer imperative, no trailing period on the subject (Angular convention).
if printf '%s\n' "$subject" | grep -Eq '\.$'; then
  echo "error: subject must not end with a period" >&2
  echo "got: $subject" >&2
  exit 1
fi

# The same script runs in the commit hook and in CI.
if [ "${#subject}" -gt 100 ]; then
  echo "error: header must be at most 100 characters" >&2
  echo "got (${#subject}): $subject" >&2
  exit 1
fi
fi

# The lines under the header, at most 100 characters each.
# A line that holds an address is left whole.
long="$(
  grep -v '^#' "$msg_file" | sed '/./,$!d' | tail -n +2 | tr -d '\r' |
    grep -v '://' | awk 'length($0) > 100' | head -n 1
)"
if [ -n "$long" ]; then
  echo "error: a line under the header must be at most 100 characters" >&2
  echo "got (${#long}): $long" >&2
  exit 1
fi

# This repository does not record AI or other tools as co-authors.
if grep -vi '^#' "$msg_file" | grep -Eq '^[[:space:]]*[Cc]o-[Aa]uthored-[Bb]y:'; then
  echo "error: Co-authored-by trailers are not used in this repository" >&2
  exit 1
fi

exit 0
