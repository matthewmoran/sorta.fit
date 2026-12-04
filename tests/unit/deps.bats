#!/usr/bin/env bats
# Unit tests for core/deps.sh — dependency chain detection

TESTS_DIR="$(cd "$(dirname "$BATS_TEST_FILENAME")/.." && pwd)"
PROJECT_ROOT="$(cd "$TESTS_DIR/.." && pwd)"

load "${TESTS_DIR}/helpers/setup.sh"

setup() {
  setup_test_env
  source "$PROJECT_ROOT/core/utils.sh"

  # Mock board functions
  MOCK_GET_LINKS_CALLS=()
  MOCK_GET_LINKS_RESPONSES=()
  board_get_card_links() {
    MOCK_GET_LINKS_CALLS+=("$1")
    local key="$1"
    for entry in "${MOCK_GET_LINKS_RESPONSES[@]}"; do
      local entry_key="${entry%%=*}"
      local entry_val="${entry#*=}"
      if [[ "$entry_key" == "$key" ]]; then
        echo "$entry_val"
        return 0
      fi
    done
    return 0
  }

  board_get_card_comments() {
    echo "No comments"
  }

  MOCK_ADD_COMMENT_CALLS=()
  board_add_comment() {
    MOCK_ADD_COMMENT_CALLS+=("$1|$2")
  }

  # Mock board_get_card_status — returns STATUS_NAME|STATUS_ID
  MOCK_GET_STATUS_RESPONSES=()
  board_get_card_status() {
    local key="$1"
    for entry in "${MOCK_GET_STATUS_RESPONSES[@]}"; do
      local entry_key="${entry%%=*}"
      local entry_val="${entry#*=}"
      if [[ "$entry_key" == "$key" ]]; then
        echo "$entry_val"
        return 0
      fi
    done
    return 1
  }

  # Mock find_gh and gh
  find_gh() { echo "gh"; }

  # Default config
  export BOARD_PROJECT_KEY="TEST"
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="first"
  export SORTA_ROOT="$TEST_TEMP_DIR"
  export EVENT_LOGGING="on"
  export RUNNER_NAME="test"

  source "$PROJECT_ROOT/core/deps.sh"
}

teardown() {
  teardown_test_env
}

# ── log_dep_event ────────────────────────────────────────────────────────────

@test "log_dep_event: writes event via log_event" {
  export CYCLE_ID="test-cycle"
  log_dep_event "dep_blocked" "TEST-1" "blocked_by=TEST-2"

  local event_file="$SORTA_ROOT/.sorta/events.jsonl"
  [[ -f "$event_file" ]]

  run node -e "
    const fs = require('fs');
    const lines = fs.readFileSync(process.argv[1], 'utf8').trim().split('\n');
    const found = lines.some(l => {
      const e = JSON.parse(l);
      return e.event === 'dep_blocked' &&
             e.data && e.data.card_key === 'TEST-1' &&
             e.data.blocked_by === 'TEST-2';
    });
    if (!found) process.exit(1);
  " "$event_file"
  assert_success
}

# ── parse_done_statuses ──────────────────────────────────────────────────────

@test "parse_done_statuses: splits comma-separated status IDs" {
  export DEPS_DONE_STATUSES="10037,10038,10039"
  local result
  result=$(parse_done_statuses)
  [[ "$result" == *"10037"* ]]
  [[ "$result" == *"10038"* ]]
  [[ "$result" == *"10039"* ]]
}

@test "parse_done_statuses: falls back to RUNNER_MERGE_TO when DEPS_DONE_STATUSES is empty" {
  export DEPS_DONE_STATUSES=""
  export RUNNER_MERGE_TO="10099"
  local result
  result=$(parse_done_statuses)
  [[ "$result" == *"10099"* ]]
}

@test "parse_done_statuses: returns empty when both are unset" {
  export DEPS_DONE_STATUSES=""
  export RUNNER_MERGE_TO=""
  local result
  result=$(parse_done_statuses)
  [[ -z "$result" ]]
}

# ── is_status_done ───────────────────────────────────────────────────────────

@test "is_status_done: returns 0 for done status ID" {
  export DEPS_DONE_STATUSES="10037,10038"
  is_status_done "10037"
}

@test "is_status_done: returns 1 for non-done status ID" {
  export DEPS_DONE_STATUSES="10037,10038"
  run is_status_done "10000"
  assert_failure
}

@test "is_status_done: returns 1 when no done statuses configured" {
  export DEPS_DONE_STATUSES=""
  export RUNNER_MERGE_TO=""
  run is_status_done "10037"
  assert_failure
}

# ── is_card_blocked ──────────────────────────────────────────────────────────

@test "is_card_blocked: returns 0 (blocked) when dependency is in-progress" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  is_card_blocked "TEST-1"
}

@test "is_card_blocked: returns 1 (not blocked) when dependency is in done status" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|Done|10037")
  export DEPS_DONE_STATUSES="10037"
  run is_card_blocked "TEST-1"
  assert_failure
}

@test "is_card_blocked: returns 1 (not blocked) when card has no links" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=")
  run is_card_blocked "TEST-1"
  assert_failure
}

@test "is_card_blocked: returns 1 when board_get_card_links returns empty" {
  # No response configured for TEST-5 means empty output
  run is_card_blocked "TEST-5"
  assert_failure
}

@test "is_card_blocked: returns 0 when any blocker is not done" {
  # Two blockers: one done, one in progress
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|Done|10037
blocks|inward|TEST-3|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  is_card_blocked "TEST-1"
}

@test "is_card_blocked: returns 1 when all blockers are done" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|Done|10037
blocks|inward|TEST-3|Done|10037")
  export DEPS_DONE_STATUSES="10037"
  run is_card_blocked "TEST-1"
  assert_failure
}

@test "is_card_blocked: parent links skipped by default" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=parent|inward|TEST-PARENT|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  run is_card_blocked "TEST-1"
  assert_failure
}

@test "is_card_blocked: parent link blocks when DEPS_CHECK_PARENTS=true" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=parent|inward|TEST-PARENT|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_PARENTS="true"
  is_card_blocked "TEST-1"
}

@test "is_card_blocked: label-based dependency is detected when dep is not done" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=label|inward|TEST-99|Unknown|")
  MOCK_GET_STATUS_RESPONSES=("TEST-99=In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  is_card_blocked "TEST-1"
}

@test "is_card_blocked: label-based dependency is unblocked when dep is done" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=label|inward|TEST-99|Unknown|")
  MOCK_GET_STATUS_RESPONSES=("TEST-99=Done|10037")
  export DEPS_DONE_STATUSES="10037"
  run is_card_blocked "TEST-1"
  assert_failure
}

@test "is_card_blocked: blocked label with no linked key is detected" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=label|inward||Unknown|")
  export DEPS_DONE_STATUSES="10037"
  is_card_blocked "TEST-1"
}

@test "is_card_blocked: label-based dependency blocks when status lookup fails" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=label|inward|TEST-99|Unknown|")
  # No MOCK_GET_STATUS_RESPONSES entry for TEST-99 → board_get_card_status returns 1
  export DEPS_DONE_STATUSES="10037"
  is_card_blocked "TEST-1"
}

@test "is_card_blocked: cross-project label dep treated as unblocked" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=label|inward|OTHER-50|Unknown|")
  export DEPS_DONE_STATUSES="10037"
  export BOARD_PROJECT_KEY="TEST"
  run is_card_blocked "TEST-1"
  assert_failure
}

@test "is_card_blocked: outward block links are ignored (we only block on inward)" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|outward|TEST-2|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  run is_card_blocked "TEST-1"
  assert_failure
}

@test "is_card_blocked: subtask links are ignored (subtasks don't block parent)" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=subtask|outward|TEST-SUB|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  run is_card_blocked "TEST-1"
  assert_failure
}

@test "is_card_blocked: logs dep_blocked event when blocked" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  export CYCLE_ID="test-cycle"
  is_card_blocked "TEST-1"

  local event_file="$SORTA_ROOT/.sorta/events.jsonl"
  [[ -f "$event_file" ]]

  run node -e "
    const fs = require('fs');
    const lines = fs.readFileSync(process.argv[1], 'utf8').trim().split('\n');
    const found = lines.some(l => {
      const e = JSON.parse(l);
      return e.event === 'dep_blocked';
    });
    if (!found) process.exit(1);
  " "$event_file"
  assert_success
}

# ── build_dependency_graph ───────────────────────────────────────────────────

@test "build_dependency_graph: outputs correct graph structure" {
  MOCK_GET_LINKS_RESPONSES=(
    "TEST-1=blocks|inward|TEST-2|In Progress|10000"
    "TEST-3=blocks|inward|TEST-4|Done|10037"
  )
  run build_dependency_graph "TEST-1" "TEST-3"
  assert_success
  assert_output --partial "TEST-1|TEST-2|blocks|In Progress|10000"
  assert_output --partial "TEST-3|TEST-4|blocks|Done|10037"
}

@test "build_dependency_graph: handles cards with no links" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=")
  run build_dependency_graph "TEST-1"
  assert_success
  assert_output ""
}

@test "build_dependency_graph: detects circular dependencies" {
  MOCK_GET_LINKS_RESPONSES=(
    "TEST-A=blocks|inward|TEST-B|In Progress|10000"
    "TEST-B=blocks|inward|TEST-A|In Progress|10000"
  )
  run build_dependency_graph "TEST-A" "TEST-B"
  assert_success
  # Should still output both, but won't infinite loop since it's one-level deep
  assert_output --partial "TEST-A|TEST-B|blocks|In Progress|10000"
  assert_output --partial "TEST-B|TEST-A|blocks|In Progress|10000"
}

@test "build_dependency_graph: skips duplicate keys" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  run build_dependency_graph "TEST-1" "TEST-1"
  assert_success
  # Should only appear once
  local count
  count=$(echo "$output" | grep -c "TEST-1|TEST-2" || true)
  [[ "$count" -eq 1 ]]
}

# ── cross-project links ─────────────────────────────────────────────────────

@test "is_card_blocked: cross-project link treated as unblocked with warning" {
  # Cross-project link: different project prefix, no status available
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|OTHER-99||")
  export DEPS_DONE_STATUSES="10037"
  export BOARD_PROJECT_KEY="TEST"
  run is_card_blocked "TEST-1"
  assert_failure
}

# ── check_dependencies (integration with runner-lib pattern) ─────────────────

@test "check_dependencies: returns 0 (should skip) when card is blocked" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  check_dependencies "TEST-1"
}

@test "check_dependencies: returns 1 (proceed) when card is not blocked" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|Done|10037")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  run check_dependencies "TEST-1"
  assert_failure
}

@test "check_dependencies: returns 1 (proceed) when deps check is disabled" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  export DEPS_CHECK_ENABLED="false"
  run check_dependencies "TEST-1"
  assert_failure
}

@test "check_dependencies: posts comment on first detection in first mode" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="first"
  # Comments have no existing blocked message
  board_get_card_comments() { echo "No comments"; }
  check_dependencies "TEST-1"
  [[ ${#MOCK_ADD_COMMENT_CALLS[@]} -eq 1 ]]
  [[ "${MOCK_ADD_COMMENT_CALLS[0]}" == *"blocked"* ]]
}

@test "check_dependencies: skips comment when already commented in first mode" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="first"
  board_get_card_comments() { echo "Sorta.Fit: blocked by"; }
  check_dependencies "TEST-1"
  [[ ${#MOCK_ADD_COMMENT_CALLS[@]} -eq 0 ]]
}

@test "check_dependencies: always posts comment in always mode" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="always"
  board_get_card_comments() { echo "Sorta.Fit: blocked by TEST-2"; }
  check_dependencies "TEST-1"
  [[ ${#MOCK_ADD_COMMENT_CALLS[@]} -eq 1 ]]
}

@test "check_dependencies: never posts comment in never mode" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="never"
  check_dependencies "TEST-1"
  [[ ${#MOCK_ADD_COMMENT_CALLS[@]} -eq 0 ]]
}

@test "check_dependencies: comment includes blocker details" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|In Progress|10000")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="always"
  check_dependencies "TEST-1"
  [[ ${#MOCK_ADD_COMMENT_CALLS[@]} -eq 1 ]]
  [[ "${MOCK_ADD_COMMENT_CALLS[0]}" == *"TEST-2(In Progress)"* ]]
}

# ── resolved comment ───────────────────────────────────────────────────────────

@test "check_dependencies: posts resolved comment when previously blocked card is now clear" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|Done|10037")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="first"
  board_get_card_comments() { echo "Sorta.Fit: blocked by unresolved dependencies: TEST-2."; }
  check_dependencies "TEST-1" || true
  [[ ${#MOCK_ADD_COMMENT_CALLS[@]} -eq 1 ]]
  [[ "${MOCK_ADD_COMMENT_CALLS[0]}" == *"dependencies resolved"* ]]
}

@test "check_dependencies: does not post resolved comment when card was never blocked" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|Done|10037")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="first"
  board_get_card_comments() { echo "No comments"; }
  check_dependencies "TEST-1" || true
  [[ ${#MOCK_ADD_COMMENT_CALLS[@]} -eq 0 ]]
}

@test "check_dependencies: does not post resolved comment in never mode" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|Done|10037")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="never"
  board_get_card_comments() { echo "Sorta.Fit: blocked by unresolved dependencies: TEST-2."; }
  check_dependencies "TEST-1" || true
  [[ ${#MOCK_ADD_COMMENT_CALLS[@]} -eq 0 ]]
}

@test "check_dependencies: does not post resolved comment twice" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=blocks|inward|TEST-2|Done|10037")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_ENABLED="true"
  export DEPS_COMMENT_MODE="first"
  board_get_card_comments() {
    echo "Sorta.Fit: blocked by unresolved dependencies: TEST-2."
    echo "Sorta.Fit: dependencies resolved. Card is no longer blocked."
  }
  check_dependencies "TEST-1" || true
  [[ ${#MOCK_ADD_COMMENT_CALLS[@]} -eq 0 ]]
}

# ── parent opt-in ──────────────────────────────────────────────────────────────

@test "is_card_blocked: parent link with DEPS_CHECK_PARENTS=true respects done status" {
  MOCK_GET_LINKS_RESPONSES=("TEST-1=parent|inward|TEST-PARENT|Done|10037")
  export DEPS_DONE_STATUSES="10037"
  export DEPS_CHECK_PARENTS="true"
  run is_card_blocked "TEST-1"
  assert_failure
}

# ── startup misconfiguration warning ──────────────────────────────────────────

@test "deps.sh: warns when deps enabled but no done statuses configured" {
  run bash -c "
    exec 2>&1
    export DEPS_CHECK_ENABLED='true'
    export DEPS_DONE_STATUSES=''
    export RUNNER_MERGE_TO=''
    export SORTA_ROOT='$TEST_TEMP_DIR'
    export EVENT_LOGGING='off'
    export RUNNER_NAME='test'
    source '$PROJECT_ROOT/core/utils.sh'
    source '$PROJECT_ROOT/core/deps.sh'
  "
  assert_success
  assert_output --partial "no done statuses configured"
}

@test "deps.sh: no warning when deps enabled and done statuses are configured" {
  run bash -c "
    exec 2>&1
    export DEPS_CHECK_ENABLED='true'
    export DEPS_DONE_STATUSES='10037'
    export RUNNER_MERGE_TO=''
    export SORTA_ROOT='$TEST_TEMP_DIR'
    export EVENT_LOGGING='off'
    export RUNNER_NAME='test'
    source '$PROJECT_ROOT/core/utils.sh'
    source '$PROJECT_ROOT/core/deps.sh'
  "
  assert_success
  refute_output --partial "no done statuses configured"
}

@test "deps.sh: no warning when deps disabled even with no done statuses" {
  run bash -c "
    exec 2>&1
    export DEPS_CHECK_ENABLED='false'
    export DEPS_DONE_STATUSES=''
    export RUNNER_MERGE_TO=''
    export SORTA_ROOT='$TEST_TEMP_DIR'
    export EVENT_LOGGING='off'
    export RUNNER_NAME='test'
    source '$PROJECT_ROOT/core/utils.sh'
    source '$PROJECT_ROOT/core/deps.sh'
  "
  assert_success
  refute_output --partial "no done statuses configured"
}
