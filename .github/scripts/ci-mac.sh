#!/usr/bin/env bash
# Runs the tests on one of GitHub's Macs, for ci.yml.
#
# GitHub cancels a job that has waited 15 minutes for a Mac, and that marks the
# whole run as failed whatever the run itself says: `continue-on-error` does not
# cover it. So the tests go in a run of their own, started from here, and if it
# has found no Mac just before then it is cancelled from here instead. This job
# then passes or fails as the tests did.
#
#   ci-mac.sh                run the tests
#   ci-mac.sh cancel         cancel whatever this run started
set -uo pipefail

api="repos/$GITHUB_REPOSITORY/actions"
parent="$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
poll=${POLL_SECONDS:-15}

# The run this one started: "id status". A run started through the API can only
# be recognised by its title, which ci.yml puts together.
started_run() {
  gh api "$api/workflows/ci.yml/runs?event=workflow_dispatch&per_page=50" \
    --jq "[.workflow_runs[] | select(.display_title == \"Tests for run $parent\")][0] // empty | \"\(.id) \(.status)\""
}

cancel() { gh api -X POST "$api/runs/$1/cancel" --silent; }

if [ "${1:-}" = cancel ]; then
  read -r id status < <(started_run) || exit 0
  [ "$status" = completed ] || { echo "Cancelling run $id"; cancel "$id"; }
  exit 0
fi

start() { # -> run id
  local ref id status
  # The branch or tag itself, so that a change to the workflow is tested by its
  # own pull request. An older branch does not know these inputs: main's does.
  for ref in "$HEAD_REF" "$DEFAULT_BRANCH"; do
    gh api -X POST "$api/workflows/ci.yml/dispatches" --silent -f ref="$ref" \
      -f "inputs[sha]=$GITHUB_SHA" -f "inputs[parent]=$parent" || continue
    for _ in $(seq 40); do
      sleep 3
      read -r id status < <(started_run) && { echo "$id"; return 0; }
    done
    return 1
  done
  return 1
}

# "status conclusion steps passed" of the job with the tests; nothing if GitHub
# did not answer, which is asked again rather than believed. The test steps are
# counted because one that was skipped leaves a job green.
job() {
  gh api "$api/runs/$1/jobs" --jq '.jobs[] | select(.name == "mac")
    | "\(.status) \(.conclusion) \(.steps | length) \([.steps[] | select((.name | startswith("Run unit tests")) and .conclusion == "success")] | length)"'
}

run_tests() { # 0 passed, 1 failed, 2 no Mac
  local deadline=$((SECONDS + MAC_WAIT_MINUTES * 60)) id url status conclusion steps passed
  id=$(start) || { echo "::error::Could not start the tests."; return 1; }
  url="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$id"
  echo "Asked for a Mac: $url"
  while :; do
    read -r status conclusion steps passed < <(job "$id") || status=
    if [ "$status" = completed ]; then
      [ "$conclusion" = success ] && [ "$passed" = 2 ] && { echo "Both test steps passed."; return 0; }
      [ "$conclusion" = cancelled ] && [ "$steps" = 0 ] && return 2
      echo "::error::The tests did not pass ($conclusion, $passed of 2 test steps): $url"
      return 1
    elif [ "$status" = in_progress ]; then
      deadline=
    elif [ -n "$deadline" ] && [ "$SECONDS" -ge "$deadline" ]; then
      echo "No Mac within $MAC_WAIT_MINUTES minutes."
      cancel "$id"
      return 2
    fi
    sleep "$poll"
  done
}

run_tests; result=$?
if [ "$result" = 0 ]; then
  echo "tested=true" >> "$GITHUB_OUTPUT"
  exit 0
fi
[ "$result" = 2 ] || exit 1

# No Mac says nothing about the code, so that is a warning, unless this run was
# due to publish a release (a tag, or a version on main that has none yet):
# nothing untested may ship, and a release that did not happen should be heard
# about.
releasing=false
if [ "$GITHUB_REF_TYPE" = tag ]; then
  releasing=true
elif [ "$GITHUB_EVENT_NAME" = push ]; then
  version=$(python3 -c 'import mediate; print(mediate.__version__)')
  gh api "repos/$GITHUB_REPOSITORY/git/ref/tags/v$version" >/dev/null 2>&1 || releasing=true
fi
if [ "$releasing" = true ]; then
  echo "::error::NOT RELEASED: GitHub had no free Mac to test this version. Re-run this job."
  exit 1
fi
echo "::warning::NOT TESTED: GitHub had no free Mac. Re-run this job to test this commit."
