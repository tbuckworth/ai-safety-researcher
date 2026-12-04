#!/usr/bin/env bash
# End-to-end tests for the autonomous runner's run lifecycle: picking issues,
# timeouts, publishing, the final outcome, and reporting back to the issue.
#
# Every external service is mocked: a fake `gh` reads issues from a JSON file and
# records what it was asked to do, git pushes go to local bare repositories
# (RESEARCHER_GIT_REMOTE_BASE=file://...), and the model provider and email
# helper are stubs. No model, GitHub, GPU, or email calls are made.
#
# Each case reproduces a failure from the 2026 forensic review (tasks#2254).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
CRON="${REPO_DIR}/scripts/researcher-cron.sh"
LIB="${REPO_DIR}/scripts/researcher_lib.py"
TEST_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/researcher-lifecycle.XXXXXX")
trap '[ -n "${KEEP_TEST_ROOT:-}" ] || rm -rf "$TEST_ROOT"' EXIT

MOCK_BIN="${TEST_ROOT}/bin"
REMOTES="${TEST_ROOT}/remotes"
mkdir -p "$MOCK_BIN" "$REMOTES"

# Isolated git: no user config, no credential helpers, and git's built-in
# default branch name ('master'), under which a run that commits on the
# default branch and pushes 'main' leaves an empty repo.
export GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_GLOBAL="${TEST_ROOT}/gitconfig"
git config --global user.name "Lifecycle Test"
git config --global user.email "test@example.test"
git config --global init.defaultBranch master
git config --global advice.defaultBranchName false
# The real global hook runs gitleaks; this one blocks the same way on a mock
# secret, so the wrapper's handling of a refused commit is exercised.
mkdir -p "${TEST_ROOT}/hooks"
cat > "${TEST_ROOT}/hooks/pre-commit" <<'MOCK_HOOK'
#!/usr/bin/env bash
if git grep --cached -q MOCK-SECRET-VALUE 2>/dev/null; then
    echo "RuleID:      generic-api-key" >&2
    echo "COMMIT BLOCKED: a secret was found in your staged changes." >&2
    exit 1
fi
MOCK_HOOK
chmod +x "${TEST_ROOT}/hooks/pre-commit"
git config --global core.hooksPath "${TEST_ROOT}/hooks"

PASSES=0
fail() { echo "FAIL [${CASE:-setup}]: $*" >&2; exit 1; }
ok() { PASSES=$((PASSES + 1)); }
assert_grep() { grep -qE -- "$1" "$2" || fail "expected /$1/ in $(basename "$2")"; ok; }
assert_no_grep() { if grep -qE -- "$1" "$2"; then fail "did not expect /$1/ in $(basename "$2")"; fi; ok; }
assert_eq() { [ "$1" = "$2" ] || fail "$3: expected '$2', got '$1'"; ok; }

assert_no_run_created() {
    local entry
    entry=$(find "$OUT" -mindepth 1 -maxdepth 1 ! -name logs -print -quit)
    [ -z "$entry" ] || fail "unexpected run output: $entry"
    ok
}

# --- mock gh -----------------------------------------------------------------
cat > "${MOCK_BIN}/gh" <<'MOCK_GH'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$MOCK_GH_LOG"
if [ "${MOCK_GH_NOTICE:-false}" = "true" ]; then
    # What gh prints on stderr, success or not, when an update is out.
    echo "A new release of gh is available: 2.99.0" >&2
fi

label=""; jq_expr=""; json=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
    case "${args[$i]}" in
        --label) label="${args[$((i + 1))]}" ;;
        --jq) jq_expr="${args[$((i + 1))]}" ;;
        --json) json="${args[$((i + 1))]}" ;;
    esac
done

case "${1:-} ${2:-}" in
    "auth status") exit 0 ;;
    "label create") exit 0 ;;
    "repo create")
        if [ "${MOCK_GH_CREATE_FAIL:-false}" = "true" ]; then
            echo "HTTP 500: mock repo create failure" >&2
            exit 1
        fi
        bare="${MOCK_REMOTES}/$3.git"
        if [ -d "$bare" ]; then
            echo "GraphQL: Name already exists on this account" >&2
            exit 1
        fi
        git init -q --bare "$bare"
        vis=public
        case " $* " in *" --private "*) vis=private ;; *" --internal "*) vis=internal ;; esac
        echo "${MOCK_GH_FORCE_VISIBILITY:-$vis}" > "${bare}/mock-visibility"
        echo "https://github.com/$3"
        ;;
    "repo view")
        if [ "${MOCK_GH_REPO_VIEW_FAIL:-false}" = "true" ]; then
            echo "HTTP 502: mock repo outage" >&2
            exit 1
        fi
        bare="${MOCK_REMOTES}/$3.git"
        [ -d "$bare" ] || { echo "GraphQL: Could not resolve to a Repository" >&2; exit 1; }
        if [ "$json" = "visibility" ]; then
            tr '[:lower:]' '[:upper:]' < "${bare}/mock-visibility"
        elif [ -n "$(git --git-dir="$bare" for-each-ref)" ]; then echo false; else echo true; fi
        ;;
    "issue list")
        if [ -n "$label" ]; then
            jq --arg l "$label" '[.[] | select(.labels | map(.name) | index($l))]' "$MOCK_ISSUES"
        else
            cat "$MOCK_ISSUES"
        fi
        ;;
    "issue view")
        if [ "${MOCK_GH_ISSUE_VIEW_FAIL:-false}" = "true" ]; then
            echo "HTTP 502: mock issue outage" >&2
            exit 1
        fi
        obj=$(jq --argjson n "$3" '.[] | select(.number == $n)' "$MOCK_ISSUES")
        [ -n "$obj" ] || { echo "GraphQL: Could not resolve to an issue" >&2; exit 1; }
        if [ -n "$jq_expr" ]; then echo "$obj" | jq -r "$jq_expr"; else echo "$obj"; fi
        ;;
    "issue edit")
        if [ -n "${MOCK_GH_EDIT_FAIL_LABEL:-}" ]; then
            case " $* " in
                *" ${MOCK_GH_EDIT_FAIL_LABEL} "*) echo "HTTP 502: mock edit outage" >&2; exit 1 ;;
            esac
        fi
        ;;
    "issue comment")
        if [ "${MOCK_GH_COMMENT_FAIL:-false}" = "true" ]; then
            echo "HTTP 502: mock comment outage" >&2
            exit 1
        fi
        n=$(ls "$MOCK_COMMENTS" | wc -l | tr -d ' ')
        for ((i = 0; i < ${#args[@]}; i++)); do
            case "${args[$i]}" in
                --body-file) cp "${args[$((i + 1))]}" "${MOCK_COMMENTS}/$3-$n.md" ;;
                --body) printf '%s\n' "${args[$((i + 1))]}" > "${MOCK_COMMENTS}/$3-$n.md" ;;
            esac
        done
        echo "https://github.com/tbuckworth/tasks/issues/$3#issuecomment-$n"
        ;;
    "issue create")
        jq '. + [{number: 999, title: "created", body: "", state: "OPEN", labels: []}]' "$MOCK_ISSUES" > "${MOCK_ISSUES}.tmp"
        mv "${MOCK_ISSUES}.tmp" "$MOCK_ISSUES"
        echo "https://github.com/tbuckworth/tasks/issues/999"
        ;;
    *) : ;;
esac
MOCK_GH
chmod +x "${MOCK_BIN}/gh"

# --- mock provider and agent-mail --------------------------------------------
# shellcheck source=tests/mocks.sh
source "${SCRIPT_DIR}/tests/mocks.sh"
install_mock_agent_mail "$MOCK_BIN"
install_mock_mailroom "$MOCK_BIN"
install_mock_email_composer "$MOCK_BIN"
install_mock_next_steps_writer "$MOCK_BIN"
install_mock_reviews "$MOCK_BIN"
export MOCK_REVIEW_HELPER="${REPO_DIR}/scripts/methods_review.py"

ln -s mock-review "${MOCK_BIN}/codex"
export RESEARCHER_CODEX_BIN="${MOCK_BIN}/codex"
# The cases set their own review round cap rather than inherit the deployment default;
# a case that tests another cap passes it to run_researcher or the helper.
export RESEARCHER_MAX_REVIEW_ROUNDS=3

cat > "${MOCK_BIN}/claude" <<'MOCK_PROVIDER'
#!/usr/bin/env bash
set -euo pipefail
prompt=$(cat)
# The login it runs on (its config dir, - for the default) and its options.
printf '%s %s\n' "${CLAUDE_CONFIG_DIR:--}" "$*" >> "${MOCK_CLAUDE_CALLS:-/dev/null}"

if [[ "$prompt" == *"# Autonomous Research Email Composer"* ]]; then
    exec "$(dirname "$0")/mock-email-composer" "$@" <<< "$prompt"
fi
if [[ "$prompt" == *"# Autonomous Next-Steps Writer"* ]]; then
    exec "$(dirname "$0")/mock-next-steps-writer" <<< "$prompt"
fi

argument=$(printf '%s\n' "$prompt" | sed -n 's/^The argument is: \*\*\([0-9][0-9]*\) \(.*\)\*\*$/\1|\2/p' | head -1)
step=${argument%%|*}
run_dir=${argument#*|}
state_file="${run_dir}/state.md"
echo "$step" >> "$MOCK_STEPS_LOG"
if [ -n "${MOCK_PROMPT_DIR:-}" ]; then
    mkdir -p "$MOCK_PROMPT_DIR"
    printf '%s\n' "$prompt" > "${MOCK_PROMPT_DIR}/step-${step}.prompt"
fi

if [ "${MOCK_SLOW_AT_STEP:-}" = "$step" ]; then
    # The step is still working when the runner stops it.
    echo "Working on step ${step}..."
    exec sleep 300
fi

if [ "${MOCK_LIMIT_AT_STEP:-}" = "$step" ]; then
    # The headless CLI's limit notice, printed as the final line with exit 0.
    echo "Working on step ${step}..."
    echo "Claude AI usage limit reached|1754060400"
    exit 0
fi

if [ "${MOCK_WEEKLY_LIMIT_AT_STEP:-}" = "$step" ]; then
    echo "You've hit your weekly limit · resets Nov 26, 5am (Europe/London) · out of usage credits"
    exit 1
fi

if [ "${MOCK_STALL_AT_STEP:-}" = "$step" ]; then
    # The step stops early on purpose (e.g. it asked for more budget) and
    # leaves current_step where it was.
    [ -z "${MOCK_STALL_HOLD_FILE:-}" ] || echo "${MOCK_STALL_HOLD_TEXT:-waiting for budget}" > "$MOCK_STALL_HOLD_FILE"
    echo "Ending step ${step} without advancing."
    exit 0
fi

if [ "${MOCK_SUBMIT_AT_STEP:-}" = "$step" ] && [ ! -e "${MOCK_JOB_FILE}.submitted" ]; then
    # The step submits a cluster job and ends its turn while the job runs; its
    # next attempt finds the results and advances.
    touch "${MOCK_JOB_FILE}.submitted"
    echo 4242 > "$MOCK_JOB_FILE"
    echo "Submitted job 4242; ending step ${step} while it runs."
    exit 0
fi

if [ "${MOCK_INCOMPLETE_AT_STEP:-}" = "$step" ] && [ ! -e "${MOCK_INCOMPLETE_ONCE:-/nonexistent}" ]; then
    # An agent failed twice: the step records why in step_incomplete and ends
    # without changing current_step or status (once, with MOCK_INCOMPLETE_ONCE).
    [ -z "${MOCK_INCOMPLETE_ONCE:-}" ] || touch "$MOCK_INCOMPLETE_ONCE"
    reason='step_incomplete: "results-auditor: no output twice"'
    if grep -q '^step_incomplete:' "$state_file"; then
        sed -i "s/^step_incomplete:.*/${reason}/" "$state_file"
    else
        sed -i "s/^status: .*/&\n${reason}/" "$state_file"
    fi
    echo "Ending step ${step} without progress."
    exit 0
fi

if [ -n "${MOCK_REPAIR_CASE:-}" ]; then
    repair="${run_dir}/audit/measurement-repair"
    if [ "$step" = 10 ]; then
        mkdir -p "${run_dir}/audit"
        reason=all-supported
        next=10
        status=audit_complete
        if grep -q '^status: experiments_done_with_failure' "$state_file"; then
            [[ "$prompt" == *"One measurement repair after a fail-fast stop"* ]]
            [[ "$prompt" == *"partial, guessed or coerced label"* ]]
            reason=botched-run-noted
            finding="FIXABLE-DEFECT on exp-001: the grader accepted malformed JSON."
            printf '# Audit\n\n%s\n' "$finding" > "${run_dir}/audit/results-audit.md"
            python3 "$MOCK_REVIEW_HELPER" evidence "$run_dir"
            # The hub checks whether the approved remedy fits the run budget.
            cost=3
            budget=1000
            slots=3
            time_left=20
            remedy_seconds=10
            [ "$MOCK_REPAIR_CASE" != cost ] || budget=2
            [ "$MOCK_REPAIR_CASE" != slots ] || slots=2
            [ "$MOCK_REPAIR_CASE" != time ] || time_left=1
            if [ "$MOCK_REPAIR_CASE" != fresh ] && [ "$cost" -le "$budget" ] && [ "$slots" -gt 2 ] \
                && [ "$remedy_seconds" -le "$time_left" ] \
                && grep -q 'reparse the retained responses once' "${run_dir}/experiments/exp-001/plan.md" \
                && python3 "$MOCK_REVIEW_HELPER" verify "$run_dir" \
                && python3 "$(dirname "$MOCK_REVIEW_HELPER")/measurement_repair.py" "$run_dir" --reserve exp-001; then
                [ "$(cat "${repair}/experiment")" = exp-001 ]
                printf 'launch at $%s against $%s budget\n' "$cost" "$budget" >> "${run_dir}/repair-calls"
                if [ "$MOCK_REPAIR_CASE" = interrupted ]; then
                    sed -i '2i review_hold: Connection lost after repair dispatch.' "$state_file"
                    exit 1
                fi
                responses="${run_dir}/experiments/exp-001/grader-responses.jsonl"
                mapfile -t labels < <(jq -r '.response | fromjson? | objects | select(length == 1)
                    | .label | select(. == "pass" or . == "fail")' "$responses")
                invalid=$(( $(wc -l < "$responses") - ${#labels[@]} ))
                verdict=INCONCLUSIVE
                check=FAIL
                if [ "${#labels[@]}" -gt 0 ]; then
                    verdict=${labels[0]^^}
                    check=PASS
                fi
                printf '## Verdict: %s\n' "$verdict" > "${repair}/results.md"
                printf '| metric-separation | %s | strict parsing |\n' "$check" > "${repair}/preflight.md"
                printf 'Valid responses: %s\nInvalid/missing responses: %s\n' "${#labels[@]}" "$invalid" > "${repair}/run.log"
            fi
            if [ -s "${repair}/results.md" ]; then
                printf '# Repair audit\n\n## Measurement repair disposition: VERIFIED\n' > "${run_dir}/audit/results-audit.md"
                python3 "$MOCK_REVIEW_HELPER" evidence "$run_dir"
                if [ "$MOCK_REPAIR_CASE" = interrupted-install ] && [ ! -e "${repair}/install-interrupted" ]; then
                    # Simulate a stop after installing the reviewed verdict and
                    # before replacing the old failed pre-flight.
                    cp "${repair}/results.md" "${run_dir}/experiments/exp-001/results.md"
                    touch "${repair}/install-interrupted"
                    sed -i '2i review_hold: Connection lost during installation.' "$state_file"
                    exit 1
                fi
                verdict=$(python3 "$(dirname "$MOCK_REVIEW_HELPER")/measurement_repair.py" "$run_dir") || verdict=
                if [ "$verdict" = PASS ]; then
                    next=8
                    status=measurement_repair_accepted
                    reason=measurement-repair-verified
                fi
            fi
        fi
        sed -i -e "s/^current_step:.*/current_step: ${next}/" -e "s/^status:.*/status: ${status}/" \
            -e '/^audit_exit_reason:/d' -e "2i audit_exit_reason: ${reason}" "$state_file"
        exit 0
    fi
    if [ "$step" = 9 ]; then
        cmp "${repair}/results.md" "${run_dir}/experiments/exp-001/results.md"
        grep -q 'PASS' "${run_dir}/experiments/exp-001/results.md"
        grep -q 'INCONCLUSIVE' "${repair}/original-results.md"
        printf '## Verdict: PASS\n' > "${run_dir}/experiments/exp-002/results.md"
        printf '| metric-separation | PASS | downstream fixture |\n' > "${run_dir}/experiments/exp-002/preflight.md"
        sed -i -e 's/^current_step:.*/current_step: 9/' -e 's/^status:.*/status: experiments_complete/' "$state_file"
        exit 0
    fi
fi

if [ "$step" = 11 ]; then
    # The report's files, written before the hub has the draft read.
    mkdir -p "${run_dir}/paper"
    printf '%%PDF-1.4 mock\n' > "${run_dir}/paper/paper.pdf"
    printf '# Proposed Next Steps\n\n**Outcome**: Mock finding holds on the toy setup.\n\n## Ranked Next Steps\n\n### 1. Validate the metric at t=0\n- **Do**: x\n' \
        > "${run_dir}/next-steps.md"
fi
if [ "$step" = 9 ] && [ "${MOCK_SCOPED_DISPATCH:-false}" = true ]; then
    python3 "$MOCK_REVIEW_HELPER" verify-experiment "$run_dir" exp-001 --start
    if python3 "$MOCK_REVIEW_HELPER" verify-experiment "$run_dir" exp-002 --start; then
        echo "The downstream comparison was cleared before its prerequisite passed." >&2
        exit 65
    fi
fi
"$(dirname "$0")/mock-methods" "$step" "$run_dir"
case "$step" in
    9)
        exp="${run_dir}/experiments/exp-001"
        mkdir -p "$exp"
        printf '# exp-001 Results\n\n## Component Tested\nRouting localises the capability\n\n## Verdict: %s\n' \
            "${MOCK_VERDICT:-PASS}" > "${exp}/results.md"
        printf '| Check | Status | Evidence |\n|---|---|---|\n| method-fidelity | PASS | test |\n| training-sanity | %s | samples.json |\n' \
            "${MOCK_PREFLIGHT:-PASS}" > "${exp}/preflight.md"
        if [ "${MOCK_SCOPED_DISPATCH:-false}" = true ]; then
            python3 "$MOCK_REVIEW_HELPER" verify-experiment "$run_dir" exp-002 --start
            printf '## Verdict: PASS\n' > "${run_dir}/experiments/exp-002/results.md"
            cp "${exp}/preflight.md" "${run_dir}/experiments/exp-002/preflight.md"
        fi
        if [ "${MOCK_BIG_FILE:-false}" = "true" ]; then
            head -c 2097152 /dev/zero > "${exp}/big.dat"
        fi
        if [ "${MOCK_SECRET:-false}" = "true" ]; then
            # A cite key the secret scan reads as a key.
            mkdir -p "${run_dir}/literature"
            printf 'Line one.\nCite key: `MOCK-SECRET-VALUE`\n' > "${run_dir}/literature/search-001-academic.md"
        fi
        if [ "${MOCK_NESTED_REPO:-false}" = "true" ]; then
            # An experiment that cloned a library, which it then dirtied.
            mkdir -p "${exp}/vendored-lib"
            git -C "${exp}/vendored-lib" init -q
            echo "lib" > "${exp}/vendored-lib/lib.py"
            git -C "${exp}/vendored-lib" add -A
            git -C "${exp}/vendored-lib" commit -q -m lib
            echo "dirty" > "${exp}/vendored-lib/output.txt"
        fi
        ;;
    10)
        if [ "${MOCK_EXPECT_RETROSPECTIVE_AUDIT:-false}" = true ]; then
            if [[ "$prompt" != *"Audit mode: retained data only (prospective methods approval could not be verified)."* ]]; then
                echo "Missing the retained-data-only audit handoff." >&2
                exit 65
            fi
            mkdir -p "${run_dir}/audit"
            printf '# Results audit\n\nRetrospective analysis of retained data only.\n' \
                > "${run_dir}/audit/results-audit.md"
        fi
        ;;
esac

if [ "${MOCK_STRIP_FIELDS_AT_STEP:-}" = "$step" ]; then
    # A model rewrite that drops wrapper-owned keys.
    grep -v -E '^(run_id|topic|issue_number|mode):' "$state_file" > "${state_file}.stripped"
    mv "${state_file}.stripped" "$state_file"
fi

if [ "${MOCK_BREAK_STATE_AT_STEP:-}" = "$step" ]; then
    # A model rewrite that loses the frontmatter's closing "---": the wrapper
    # can no longer write any field.
    sed -i '1!{/^---$/d}' "$state_file"
    echo "Ending step ${step} with a broken state.md."
    exit 0
fi

new_step=$step
new_status="mock_step_complete"
[ "$step" = "11" ] && new_status="complete"
# An audit that asks for another round every time, so only the runner's ceiling ends it.
[ "$step" = "10" ] && [ "${MOCK_AUDIT_REMEDIATE:-false}" = "true" ] && new_status="audit_remediating"
# A step and status the planning hub chose (mock-methods, in tests/mocks.sh).
if [ -f "${run_dir}/.mock-state" ]; then
    read -r new_step new_status < "${run_dir}/.mock-state"
    rm -f "${run_dir}/.mock-state"
fi
sed -e "s/^current_step:.*/current_step: ${new_step}/" -e "s/^status:.*/status: ${new_status}/" \
    "$state_file" > "${state_file}.tmp"
mv "${state_file}.tmp" "$state_file"
echo "Mock step ${step} complete."
MOCK_PROVIDER
chmod +x "${MOCK_BIN}/claude"

# A mock gitleaks: flags each staged file holding MOCK-SECRET-VALUE, as the
# real scan reports (JSON), unless MOCK_SECRET_UNSEEN (a scan that misses it).
cat > "${MOCK_BIN}/gitleaks" <<'MOCK_GITLEAKS'
#!/usr/bin/env bash
set -euo pipefail
report=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
    [ "${args[$i]}" = "--report-path" ] && report="${args[$((i + 1))]}"
done
findings="[]"
if [ "${MOCK_SECRET_UNSEEN:-false}" != "true" ]; then
    while IFS= read -r -d '' file; do
        line=$(git show ":${file}" 2>/dev/null | grep -n -m1 MOCK-SECRET-VALUE | cut -d: -f1 || true)
        [ -n "$line" ] && findings=$(jq --arg f "$file" --argjson l "$line" \
            '. + [{File: $f, StartLine: $l, RuleID: "generic-api-key", Secret: "REDACTED"}]' <<< "$findings")
    done < <(git diff --cached --name-only -z)
fi
[ -z "$report" ] || printf '%s\n' "$findings" > "$report"
[ "$findings" = "[]" ]
MOCK_GITLEAKS
chmod +x "${MOCK_BIN}/gitleaks"

# --- helpers -----------------------------------------------------------------
issue_json() {
    # number title labels(comma-separated) body
    jq -n --argjson n "$1" --arg t "$2" --arg l "$3" --arg b "${4:-}" \
        '{number: $n, title: $t, body: $b, state: "OPEN",
          url: ("https://github.com/tbuckworth/tasks/issues/" + ($n | tostring)),
          labels: ($l | split(",") | map(select(length > 0)) | map({name: .}))}'
}

new_case() {
    CASE="$1"
    CASE_DIR="${TEST_ROOT}/case-${CASE}"
    OUT="${CASE_DIR}/output"
    mkdir -p "$OUT" "${CASE_DIR}/comments" "${CASE_DIR}/tmp"
    : > "${CASE_DIR}/gh.log"
    : > "${CASE_DIR}/steps.log"
    : > "${CASE_DIR}/email.log"
    echo '[]' > "${CASE_DIR}/issues.json"
}

set_issues() {
    jq -s '.' "$@" > "${CASE_DIR}/issues.json"
}

# run_researcher [VAR=value ...] [-- topic]
run_researcher() {
    local topic=()
    local env_args=()
    while [ $# -gt 0 ]; do
        if [ "$1" = "--" ]; then shift; topic=("$@"); break; fi
        env_args+=("$1"); shift
    done
    set +e
    env PATH="${MOCK_BIN}:${PATH}" \
        TMPDIR="${CASE_DIR}/tmp" \
        MOCK_GH_LOG="${CASE_DIR}/gh.log" \
        MOCK_ISSUES="${CASE_DIR}/issues.json" \
        MOCK_COMMENTS="${CASE_DIR}/comments" \
        MOCK_REMOTES="$REMOTES" \
        MOCK_STEPS_LOG="${CASE_DIR}/steps.log" \
        MOCK_EMAIL_LOG="${CASE_DIR}/email.log" \
        MOCK_CLAUDE_CALLS="${CASE_DIR}/claude-calls.log" \
        MOCK_APPROVER_COUNTER="${CASE_DIR}/approver-calls" \
        RESEARCHER_BACKEND=claude \
        RESEARCHER_CLAUDE_BIN="${MOCK_BIN}/claude" \
        RESEARCHER_CLAUDE_MODEL=mock-claude \
        RESEARCHER_OUTPUT_DIR="$OUT" \
        RESEARCHER_LOCKFILE="${CASE_DIR}/lock" \
        RESEARCHER_LINK_OUTPUT=false \
        RESEARCHER_SKIP_GPU_CHECK=true \
        RESEARCHER_STEP_ATTEMPTS=1 \
        RESEARCHER_RETRY_DELAY_SECONDS=0 \
        RESEARCHER_KB_DIR=none \
        RESEARCHER_HOST_ALIAS=mock-host \
        RESEARCHER_EMAIL_TO=self@example.test \
        RESEARCHER_AGENT_MAIL="${MOCK_BIN}/agent-mail" \
        RESEARCHER_GIT_REMOTE_BASE="file://${REMOTES}" \
        RESEARCHER_MIN_FREE_MB=1 \
        ${env_args[@]+"${env_args[@]}"} \
        "$CRON" ${topic[@]+"${topic[@]}"} > "${CASE_DIR}/stdout.log" 2>&1
    RC=$?
    set -e
}

run_dir_for_issue() {
    grep -l "^issue_number: $1\$" "$OUT"/*/state.md 2>/dev/null | head -1 | xargs -r dirname
}

field() { grep -m1 "^$1:" "$2/state.md" | sed "s/^$1: *//; s/^\"//; s/\"\$//"; }

make_bare_remote() {
    # owner/name, then files as path=content pairs; commits them to main.
    # Visibility comes from REMOTE_VISIBILITY (default private).
    local name="$1"; shift
    local work="${TEST_ROOT}/work-${name//\//-}"
    git init -q --bare "${REMOTES}/${name}.git"
    git init -q "$work"
    local pair
    for pair in "$@"; do
        mkdir -p "$(dirname "${work}/${pair%%=*}")"
        printf '%s\n' "${pair#*=}" > "${work}/${pair%%=*}"
    done
    git -C "$work" add -A
    git -C "$work" commit -q -m "prior run"
    git -C "$work" push -q "file://${REMOTES}/${name}.git" HEAD:refs/heads/main
    git --git-dir="${REMOTES}/${name}.git" symbolic-ref HEAD refs/heads/main
    echo "${REMOTE_VISIBILITY:-private}" > "${REMOTES}/${name}.git/mock-visibility"
    rm -rf "$work"
}

age_file_days() {
    python3 -c 'import os, sys, time; t = time.time() - float(sys.argv[2]) * 86400; os.utime(sys.argv[1], (t, t))' "$1" "$2"
}

write_run() {
    # dir current_step status [mode]
    local dir="${OUT}/$1"
    mkdir -p "${dir}/experiments"
    cat > "${dir}/state.md" <<STATE
---
run_id: $1
topic: "Pre-existing run $1"
current_step: $2
status: $3
mode: ${4:-autonomous}
agent_backend: claude
agent_model: "mock-claude"
issue_number: ${5:-none}
---

Pre-existing run.
STATE
    if [ "$2" -ge 8 ] && [ "$2" -le 10 ]; then
        # This fixture resumes a previously approved run. Bind the same profile
        # the runner restores on resume and use the real approval verifier.
        local profile
        profile=$("${REPO_DIR}/scripts/config.sh" --compute-profile local)
        sed -i "2i compute_profile: \"$profile\"" "${dir}/state.md"
        "${MOCK_BIN}/mock-methods" 6 "$dir" >/dev/null 2>&1
        "${MOCK_BIN}/mock-methods" 8 "$dir" >/dev/null 2>&1
    fi
}

new_case amend-finished-run
write_run 2026-01-28-amend 11 complete
RUN="${OUT}/2026-01-28-amend"
mkdir -p "${RUN}/experiments/exp-001" "${RUN}/audit" "${RUN}/reviews"
printf '# Original plan\n' > "${RUN}/experiments/exp-001/plan.md"
printf '# Original criterion\n' > "${RUN}/success-criteria.md"
printf '## Verdict: INCONCLUSIVE\n' > "${RUN}/experiments/exp-001/results.md"
printf 'exp-001 raw observations\n' > "${RUN}/experiments/exp-001/raw.jsonl"
printf '# Original audit\n' > "${RUN}/audit/results-audit.md"
printf '# Original draft\n' > "${RUN}/briefing.md"
printf '{"outcome":"no-results","status":"complete"}\n' > "${RUN}/run-outcome.json"
printf 'original delivery\n' > "${RUN}/.email-sent"
printf '%s\n' '{"id":"judge-amendment","experiment":"exp-001","direction":"Amend the judge and keep the original criterion.","lockbox":"Draw a new confirmation set disjoint from both earlier scored sets. Freeze the judge before opening it."}' > "${CASE_DIR}/amendment.json"
run_researcher RESEARCHER_RUN_DIR="$RUN" "RESEARCHER_AMENDMENT_FILE=${CASE_DIR}/amendment.json" \
    RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=6
assert_eq "$RC" 3 "amendment resumes the same run at design"
assert_eq "$(paste -sd' ' "${CASE_DIR}/steps.log")" 6 "design is the first step"
HISTORY="${RUN}/superseded/amendment-judge-amendment"
assert_grep 'INCONCLUSIVE' "${HISTORY}/experiments/exp-001/results.md"
assert_grep 'raw observations' "${HISTORY}/experiments/exp-001/raw.jsonl"
assert_grep 'Original audit' "${HISTORY}/audit/results-audit.md"
assert_grep 'original delivery' "${HISTORY}/.email-sent"
[ ! -e "${RUN}/experiments/exp-001/results.md" ] || fail "superseded result remains active"; ok

new_case amend-and-republish
run_researcher RESEARCHER_COMPUTE_BUDGET_USD=0 RESEARCHER_OWNER=mock-owner MOCK_VERDICT=INCONCLUSIVE -- "Original judge study"
assert_eq "$RC" 4 "original experiment remains inconclusive"
study_runs=("$OUT"/*/state.md)
RUN=$(dirname "${study_runs[0]}")
published=$(cat "${RUN}/.repo_url")
original_head=$(git -C "$RUN" rev-parse HEAD)
printf 'original fixed data\n' > "${RUN}/experiments/exp-001/retained-preparation.jsonl"
printf '%s\n' '{"id":"fresh-judge","experiment":"exp-001","direction":"Revise the judge while retaining the criterion.","lockbox":"Use a fresh disjoint set and freeze the judge before disclosure."}' > "${CASE_DIR}/amendment.json"
# This historical run predates the ledger and had no paid experiment allowance.
jq 'del(.spend_ledger) | .settings.RESEARCHER_COMPUTE_BUDGET_USD = null' "${RUN}/run-config.json" > "${CASE_DIR}/historical-config.json"
mv "${CASE_DIR}/historical-config.json" "${RUN}/run-config.json"
rm "${RUN}/experiment-spend.json"
: > "${CASE_DIR}/steps.log"
# The automatic approver requests revisions in all three rounds of the amended study.
: > "${CASE_DIR}/approver-calls"
run_researcher "RESEARCHER_RUN_DIR=$RUN" "RESEARCHER_AMENDMENT_FILE=${CASE_DIR}/amendment.json" RESEARCHER_OWNER=mock-owner RESEARCHER_COMPUTE_BUDGET_USD=100 \
    MOCK_APPROVER_DECISIONS="revise revise revise" MOCK_DECLINE_CAPPED_AMENDMENT=true
assert_eq "$RC" 0 "prospective amendment completed and published"
balance=$(python3 "${SCRIPT_DIR}/experiment_spend.py" "$RUN" status)
assert_eq "$(jq -r '.remaining_usd' <<< "$balance")" 100 "owner-funded amended run starts with its full experimental allowance"
assert_eq "$(jq -r '.settings.RESEARCHER_COMPUTE_BUDGET_USD' "${RUN}/superseded/amendment-fresh-judge/run-config.json")" null "archive retains original unfunded settings"
assert_grep '100 US dollars' "${RUN}/state.md"
assert_eq "$(paste -sd' ' "${CASE_DIR}/steps.log")" "6 7 8 6 7 8 6 7 9 10 11" "three amendment reviews led to execution"
assert_grep 'approval-3' "${RUN}/open-review-findings.md"
[ ! -e "${RUN}/methods-stop.md" ] || fail "the approval cap stopped the amendment"; ok
assert_eq "$(cat "${RUN}/.repo_url")" "$published" "published branch retained"
git -C "$RUN" merge-base --is-ancestor "$original_head" HEAD || fail "publication dropped the original branch history"
ok
assert_grep '^## Verdict: PASS$' "${RUN}/experiments/exp-001/results.md"
HISTORY="${RUN}/superseded/amendment-fresh-judge"
assert_grep '^## Verdict: INCONCLUSIVE$' "${HISTORY}/experiments/exp-001/results.md"
assert_grep '^original fixed data$' "${HISTORY}/experiments/exp-001/retained-preparation.jsonl"
if [ ! -s "${HISTORY}/.email-sent" ] || [ ! -s "${RUN}/.email-sent" ]; then
    fail "original and new deliveries were not retained"
fi
ok
if git -C "$RUN" ls-files --error-unmatch superseded/amendment-fresh-judge/.email-sent > /dev/null 2>&1; then
    fail "the original private delivery receipt was published"
fi
ok
run_researcher "RESEARCHER_RUN_DIR=$RUN" "RESEARCHER_AMENDMENT_FILE=${CASE_DIR}/amendment.json" RESEARCHER_OWNER=mock-owner
assert_eq "$RC" 2 "a completed amendment cannot be replayed"
assert_grep 'amendment has already finished' "${CASE_DIR}/stdout.log"
assert_eq "$(paste -sd' ' "${CASE_DIR}/steps.log")" "6 7 8 6 7 8 6 7 9 10 11" "replay performed no work"

new_case scoped-dispatch
write_run 2026-01-28-scoped 8 methods_approved
RUN="${OUT}/2026-01-28-scoped"
mkdir -p "${RUN}/experiments/exp-002"
printf 'Original downstream comparison.\n' > "${RUN}/experiments/exp-002/plan.md"
printf '%s\n' '["exp-001","exp-002"]' > "${RUN}/methods-order.json"
printf '%s\n' '{"exp-001":[],"exp-002":["exp-001"]}' > "${RUN}/methods-dependencies.json"
python3 "$MOCK_REVIEW_HELPER" plan "$RUN"
python3 "$MOCK_REVIEW_HELPER" approve-auto "$RUN"
printf 'Revised downstream comparison.\n' > "${RUN}/experiments/exp-002/plan.md"
python3 "$MOCK_REVIEW_HELPER" plan "$RUN"
sed -i -e 's/^current_step: 8$/current_step: 7/' -e 's/^status:.*/status: experiments_planned/' "${RUN}/state.md"
run_researcher RESEARCHER_MAX_REVIEW_ROUNDS=3 MOCK_APPROVER_DECISIONS=revise MOCK_COMPARISONS=exp-002 MOCK_SCOPED_DISPATCH=true \
    RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$RC" 0 "the runner dispatched the last reviewed scoped design"
assert_eq "$(paste -sd' ' "${CASE_DIR}/steps.log")" "9 10 11" "the scoped approval and dispatch ran"
assert_grep 'final automatic methods review requested revision' "${CASE_DIR}/stdout.log"
assert_grep 'PASS' "${RUN}/experiments/exp-001/results.md"
assert_eq "$(jq -r '.comparison' "${RUN}/experiments/exp-001/started")" exp-001 "the dispatch recorded its exact comparison"
assert_eq "$(jq -r '.comparison' "${RUN}/experiments/exp-002/started")" exp-002 "the downstream experiment started after its prerequisite passed"
assert_grep 'approval-1' "${RUN}/open-review-findings.md"

# A stale approval returns to design once and then holds, before any real
# experiment step, even if the planning hub repeatedly claims it is ready.
new_case stale-methods
run_researcher MOCK_EDIT_AFTER_APPROVAL=true -- "Stale methods"
assert_eq "$RC" 3 "stale methods are held"
assert_no_grep '^9$' "${CASE_DIR}/steps.log"
assert_no_grep '^repo create' "${CASE_DIR}/gh.log"
[ ! -s "${CASE_DIR}/email.log" ] || fail "withheld work was mailed"; ok

# Results retained from an earlier revision (or without any receipt) still get
# a read-only Step 10 audit alongside the independent evidence critique.
for approval in missing stale; do
    new_case "retrospective-audit-${approval}"
    write_run "2026-01-28-audit-${approval}" 9 experiments_complete
    RUN="${OUT}/2026-01-28-audit-${approval}"
    EXP="${RUN}/experiments/exp-001"
    printf '# Retained results\n\n## Verdict: PASS\n' > "${EXP}/results.md"
    printf '| Check | Status | Evidence |\n|---|---|---|\n| method-fidelity | PASS | retained log |\n' \
        > "${EXP}/preflight.md"
    if [ "$approval" = missing ]; then
        rm "${RUN}"/reviews/approval/*.json
    else
        echo 'Amended after this result was observed.' >> "${RUN}/success-criteria.md"
    fi
    run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true MOCK_EXPECT_RETROSPECTIVE_AUDIT=true \
        -- "Ignored topic"
    assert_eq "$RC" 0 "retrospective audit and report completed"
    assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 11 " "audit and report calls"
    assert_grep 'Retrospective analysis of retained data only' "${RUN}/audit/results-audit.md"
    assert_grep '^## Verdict: PASS$' "${EXP}/results.md"
    find "${RUN}/reviews/evidence" -name '*.json' ! -name ledger.json | grep -q . || fail "no evidence receipt"; ok
done

prepare_repair_case() {
    new_case "measurement-repair-$1"
    write_run 2026-01-28-repair 9 experiments_done_with_failure
    RUN="${OUT}/2026-01-28-repair"
    local exp="${RUN}/experiments"
    mkdir -p "${exp}/exp-002"
    printf '%s\n' '["exp-001","exp-002"]' > "${RUN}/methods-order.json"
    printf '%s\n' 'Downstream approved comparison.' > "${exp}/exp-002/plan.md"
    if [ "$1" != unapproved ]; then
        printf '%s\n' 'If the grader output is malformed, reparse the retained responses once.' \
            >> "${exp}/exp-001/plan.md"
    fi
    python3 "$MOCK_REVIEW_HELPER" plan "$RUN"
    if [ "$1" = approval-cap ]; then
        local approval_rc=0
        RESEARCHER_MAX_REVIEW_ROUNDS=2 MOCK_APPROVER_DECISIONS=revise \
            MOCK_APPROVER_COUNTER="${CASE_DIR}/approver-calls" python3 "$MOCK_REVIEW_HELPER" approve-auto "$RUN" \
            || approval_rc=$?
        assert_eq "$approval_rc" 5 "revision request reached the approval cap"
        RESEARCHER_MAX_REVIEW_ROUNDS=2 python3 "$MOCK_REVIEW_HELPER" verify "$RUN"
    else
        python3 "$MOCK_REVIEW_HELPER" approve-auto "$RUN"
    fi
    printf '## Verdict: %s\n' "${2:-INCONCLUSIVE}" > "${exp}/exp-001/results.md"
    printf '| metric-separation | %s | original fixture |\n' "${3:-FAIL}" > "${exp}/exp-001/preflight.md"
    jq -cn --arg malformed '{"label":"pass"' '{response: $malformed}' > "${exp}/exp-001/grader-responses.jsonl"
    if [ "$1" != still-invalid ]; then
        local label=pass
        [ "$1" != fail ] || label=fail
        jq -cn --arg label "$label" '{response: ({label: $label} | tojson)}' >> "${exp}/exp-001/grader-responses.jsonl"
    fi
    touch "${exp}/exp-001/started"
}

prepare_repair_case pass
run_researcher MOCK_REPAIR_CASE=pass RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$RC" 0 "repair, re-audit and report completed"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 9 10 11 " "triage with repair, remaining experiments, final audit and report"
assert_eq "$(cat "${RUN}/repair-calls")" "launch at \$3 against \$1000 budget" "repair dispatches once"
assert_grep 'PASS' "${RUN}/experiments/exp-001/results.md"
assert_grep 'INCONCLUSIVE' "${RUN}/audit/measurement-repair/original-results.md"
assert_grep '^Valid responses: 1$' "${RUN}/experiments/exp-001/run.log"
assert_grep '^Invalid/missing responses: 1$' "${RUN}/experiments/exp-001/run.log"
assert_grep 'PASS' "${RUN}/experiments/exp-002/results.md"

assert_eq "$(jq -r '.counts.PASS' "${RUN}/run-outcome.json")" 2 "repaired verdict is reported"

for repair_case in unapproved fresh cost slots time negative fail still-invalid; do
    if [ "$repair_case" = negative ]; then
        prepare_repair_case "$repair_case" FAIL PASS
    else
        prepare_repair_case "$repair_case"
    fi
    run_researcher "MOCK_REPAIR_CASE=${repair_case}" RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
    assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 11 " "no downstream execution after ${repair_case}"
    if [[ "$repair_case" == fail || "$repair_case" == still-invalid ]]; then
        assert_eq "$(cat "${RUN}/repair-calls")" "launch at \$3 against \$1000 budget" "one repair before ${repair_case}"
    else
        [ ! -e "${RUN}/repair-calls" ] || fail "repair should have been denied: ${repair_case}"; ok
    fi
    if [[ "$repair_case" == negative || "$repair_case" == fail ]]; then
        assert_eq "$(jq -r '.counts.FAIL' "${RUN}/run-outcome.json")" 1 "valid negative is reported"
    fi
done

# The ordinary execution verifier admits a revision at the cap. Its signed
# decision is still revise, so it cannot authorize a bounded repair.
prepare_repair_case approval-cap
run_researcher MOCK_REPAIR_CASE=approval-cap RESEARCHER_MAX_REVIEW_ROUNDS=2 \
    RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$RC" 4 "cap-only admission kept the inconclusive result"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 11 " "audit and report after refused repair"
assert_grep 'measurement repair requires an explicit methods approval' "${CASE_DIR}/stdout.log"
[ ! -e "${RUN}/audit/measurement-repair" ] || fail "an unapproved repair was reserved"; ok
assert_grep 'INCONCLUSIVE' "${RUN}/experiments/exp-001/results.md"

prepare_repair_case interrupted
run_researcher MOCK_REPAIR_CASE=interrupted RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$RC" 3 "repair session interruption leaves a resumable hold"
run_researcher MOCK_REPAIR_CASE=interrupted RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$(cat "${RUN}/repair-calls")" "launch at \$3 against \$1000 budget" "resume cannot launch a second repair"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 10 11 " "resume only audits existing artifacts"

prepare_repair_case interrupted-install
run_researcher MOCK_REPAIR_CASE=interrupted-install RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$RC" 3 "interrupted installation leaves a resumable audit"
assert_eq "$(jq -r '.counts.INCONCLUSIVE' "${RUN}/run-outcome.json")" 1 "partial install retains inconclusive verdict"
run_researcher MOCK_REPAIR_CASE=interrupted-install RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$RC" 0 "resume re-audits recovered output and finishes"
assert_eq "$(cat "${RUN}/repair-calls")" "launch at \$3 against \$1000 budget" "recovered output is never relaunched"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 10 9 10 11 " "resume re-audits before remaining experiments"

prepare_repair_case stale
mkdir -p "${RUN}/audit"
printf '# Audit\n\nFIXABLE-DEFECT on exp-001.\n' > "${RUN}/audit/results-audit.md"
REPAIR_HELPER="${SCRIPT_DIR}/measurement_repair.py"
python3 "$REPAIR_HELPER" "$RUN" --reserve exp-001
printf 'A different method.\n' >> "${RUN}/experiments/exp-001/plan.md"
if python3 "$REPAIR_HELPER" "$RUN" > "${CASE_DIR}/stdout.log" 2>&1; then
    fail "a repair was installed under stale methods"
fi
assert_grep 'reviews/plan/' "${CASE_DIR}/stdout.log"
assert_grep 'INCONCLUSIVE' "${RUN}/experiments/exp-001/results.md"

prepare_repair_case handoff
EXP="${RUN}/experiments/exp-001"
revision=$(python3 "$MOCK_REVIEW_HELPER" verify "$RUN")
mv "${EXP}/results.md" "${CASE_DIR}/original-result.md"
sed -i 's/^mode: autonomous$/mode: interactive/' "${RUN}/state.md"
python3 "$MOCK_REVIEW_HELPER" approve-human "$RUN" "$revision"
mv "${CASE_DIR}/original-result.md" "${EXP}/results.md"
mkdir -p "${RUN}/audit"
printf '# Audit\n\nFIXABLE-DEFECT on exp-001.\n' > "${RUN}/audit/results-audit.md"
python3 "$REPAIR_HELPER" "$RUN" --reserve exp-001
REPAIR_DIR="${RUN}/audit/measurement-repair"
printf '## Verdict: PASS\n' > "${REPAIR_DIR}/results.md"
printf '| metric-separation | PASS | held-out fixture |\n' > "${REPAIR_DIR}/preflight.md"
python3 "$MOCK_REVIEW_HELPER" evidence "$RUN"
cp "${REPAIR_DIR}/results.md" "${CASE_DIR}/reviewed-result.md"
printf '\nUnreviewed change.\n' >> "${REPAIR_DIR}/results.md"
if python3 "$REPAIR_HELPER" "$RUN" > "${CASE_DIR}/stdout.log" 2>&1; then
    fail "a repair was installed from stale evidence"
fi
assert_grep 'reviews/evidence/' "${CASE_DIR}/stdout.log"
assert_grep 'INCONCLUSIVE' "${EXP}/results.md"
mv "${CASE_DIR}/reviewed-result.md" "${REPAIR_DIR}/results.md"
assert_eq "$(python3 "$REPAIR_HELPER" "$RUN")" PASS "repair accepts verified human handoff"
assert_grep 'PASS' "${EXP}/results.md"

# A returned draft is retained locally. On resume its revised bytes receive a
# new review and the original scientific status is delivered without re-training.
new_case withheld-draft
run_researcher MOCK_READER_DECISION=revise -- "Withheld draft"
assert_eq "$RC" 3 "reader held the draft"
runs=("$OUT"/*/state.md)
RUN=$(dirname "${runs[0]}")
assert_eq "$(field status "$RUN")" release_pending "resumable release status"
assert_no_grep '^repo create' "${CASE_DIR}/gh.log"
[ ! -s "${CASE_DIR}/email.log" ] || fail "unreviewed draft was mailed"; ok
echo 'Revised explanation.' >> "${RUN}/next-steps.md"
: > "${CASE_DIR}/steps.log"
run_researcher -- "Withheld draft"
assert_eq "$RC" 0 "release of revised draft"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "release resume repeated an experiment"; ok

# At the final reader's round cap an autonomous run releases the last draft it
# read, with the reader's open blocking findings listed beside it, and finishes.
new_case reader-round-cap
run_researcher RESEARCHER_MAX_REVIEW_ROUNDS=1 MOCK_READER_DECISION=revise -- "Capped reader"
assert_eq "$RC" 0 "released at the reader's cap"
runs=("$OUT"/*/state.md)
RUN=$(dirname "${runs[0]}")
assert_eq "$(field status "$RUN")" complete "status"
assert_eq "$(jq '.rounds | length' "${RUN}/reviews/presentation/ledger.json")" 1 "one reading, the cap"
assert_grep '^## Final reading at its round cap' "${RUN}/open-review-findings.md"
assert_grep '^- \*\*presentation-1\*\* \(Mock objection\)' "${RUN}/open-review-findings.md"
assert_eq "$(field open_review_findings "$RUN")" "presentation-1" "open findings in state.md"
jq -e '[.reasons[] | select(test("^Released at the final reader.s round cap"))] | length == 1' \
    "${RUN}/run-outcome.json" > /dev/null || fail "the outcome does not list the open findings"; ok
assert_grep "Released at the final reader's round cap \(1 rounds\) with blocking findings open: presentation-1" \
    "${RUN}/.email-prompt.txt"
assert_grep '^--subject \[Auto-Research\]' "${CASE_DIR}/email.log"
assert_no_grep 'Holding the run for review' "${CASE_DIR}/stdout.log"

# An evidence round the runner records at release, after the reader's capped
# round, changes no draft: the run releases the draft the reader read, listing
# that round's open blocking findings beside the reader's.
new_case reader-cap-late-evidence
run_researcher RESEARCHER_MAX_REVIEW_ROUNDS=1 MOCK_READER_DECISION=revise MOCK_EVIDENCE_DECISION=revise \
    MOCK_STEP11_EVIDENCE_EDIT=true -- "Evidence reviewed after the cap"
assert_eq "$RC" 0 "released at the reader's cap after a later evidence round"
runs=("$OUT"/*/state.md)
RUN=$(dirname "${runs[0]}")
assert_eq "$(field status "$RUN")" complete "status"
assert_eq "$(jq '.rounds | length' "${RUN}/reviews/presentation/ledger.json")" 1 "one reading, the cap"
late=$(jq -r '[.findings[] | ([.events[] | select(.by == "reviewer")] | last) as $e
                | select($e.status == "open" and $e.blocking) | .id] | join(", ")' \
    "${RUN}/reviews/evidence/ledger.json")
[ -n "$late" ] || fail "the release-time evidence round left no open blocking finding"; ok
assert_eq "$(field open_review_findings "$RUN")" "presentation-1, ${late}" "open findings in state.md"
assert_grep "^- \*\*${late%%,*}\*\*" "${RUN}/open-review-findings.md"
assert_grep "from the evidence review recorded after its last round, ${late%%,*}" "${RUN}/.email-prompt.txt"
assert_grep '^--subject \[Auto-Research\]' "${CASE_DIR}/email.log"
assert_no_grep 'Holding the run for review' "${CASE_DIR}/stdout.log"

# A draft changed after the reader's capped round has no reviewed form to
# release: the run is held, and says why.
new_case reader-cap-edited
run_researcher MOCK_STEP11_HOLD=true MOCK_READER_DECISION=revise -- "Edited after the cap"
assert_eq "$RC" 3 "held at the reader's cap"
runs=("$OUT"/*/state.md)
RUN=$(dirname "${runs[0]}")
echo 'Edited after the last reading.' >> "${RUN}/briefing.md"
run_researcher RESEARCHER_RUN_DIR="$RUN"
assert_eq "$RC" 3 "held: nothing reviewed to release"
assert_eq "$(field status "$RUN")" release_pending "status"
assert_grep "^last_pause_reason: \"The draft changed after the final reader's last round" "${RUN}/state.md"
assert_eq "$(jq '.rounds | length' "${RUN}/reviews/presentation/ledger.json")" 3 "no reading beyond the cap"
[ ! -s "${CASE_DIR}/email.log" ] || fail "an unreviewed draft was mailed"; ok

# The automatic approver asks for a revision below its round cap: the hub answers
# it, a new plan review cycle starts, and the revised plan is approved.
new_case approver-revise
run_researcher MOCK_APPROVER_DECISIONS="revise approve" -- "Approver revises"
assert_eq "$RC" 0 "approved after one revision"
runs=("$OUT"/*/state.md)
RUN=$(dirname "${runs[0]}")
assert_eq "$(jq -c '[.rounds[].decisions.auto]' "${RUN}/reviews/approval/ledger.json")" '["revise","approve"]' "approval rounds"
assert_eq "$(jq -c '[.rounds[].cycle]' "${RUN}/reviews/plan/ledger.json")" '[1,2]' "plan cycles"
assert_eq "$(jq -r '.rounds[1].cycle_reason' "${RUN}/reviews/plan/ledger.json")" \
    "the automatic approver requested a revision (approval round 1)" "plan cycle reason"
assert_eq "$(jq -r '[.findings[0].events[] | select(.by == "hub") | .response] | join(" ")' \
    "${RUN}/reviews/approval/ledger.json")" fixed "answered finding"
assert_eq "$(paste -sd' ' "${CASE_DIR}/steps.log")" "1 2 3 4 5 6 7 8 6 7 8 9 10 11" "steps"
[ ! -e "${RUN}/open-review-findings.md" ] || fail "an approved run listed open findings"; ok

# At the approver's round cap, a request for revision no longer ends the study:
# the experiments run on the reviewed revision and the approver's open blocking
# findings are reported with the results.
new_case approver-cap
run_researcher RESEARCHER_MAX_REVIEW_ROUNDS=2 MOCK_APPROVER_DECISIONS="revise revise" -- "Approver at its cap"
assert_eq "$RC" 0 "ran at the approver's cap"
runs=("$OUT"/*/state.md)
RUN=$(dirname "${runs[0]}")
assert_grep '^9$' "${CASE_DIR}/steps.log"
[ -s "${RUN}/experiments/exp-001/results.md" ] || fail "no experiment ran"; ok
[ ! -e "${RUN}/methods-stop.md" ] || fail "the cap stopped the study"; ok
assert_grep '^## Methods approval at its round cap' "${RUN}/open-review-findings.md"
assert_grep '^- \*\*approval-2\*\*' "${RUN}/open-review-findings.md"
jq -e '[.reasons[] | select(test("automatic approver still asked to revise at its round cap \\(2 rounds\\); open blocking findings: approval-2"))] | length == 1' \
    "${RUN}/run-outcome.json" > /dev/null || fail "the outcome does not report the approver's open findings"; ok
assert_eq "$(field final_outcome "$RUN")" complete "outcome"

# A stated stop still ends the proposal before any experiment runs.
new_case approver-stop
run_researcher MOCK_APPROVER_DECISIONS="stop" -- "Approver stops"
assert_eq "$RC" 4 "no results after a stop"
runs=("$OUT"/*/state.md)
RUN=$(dirname "${runs[0]}")
assert_no_grep '^9$' "${CASE_DIR}/steps.log"
[ -s "${RUN}/methods-stop.md" ] || fail "no methods-stop.md"; ok
assert_eq "$(field final_outcome "$RUN")" no-results "outcome"
assert_grep '^--subject ' "${CASE_DIR}/email.log"

# A run the former one-revision rule stopped (methods-stop.md after the
# approver's second request for revision, no experiment started), whose Step 11
# then held its draft at the final reader's round cap, on a Claude login.
# Resumed under the current rule, it re-enters Step 8, answers the approver and revises the plan in a new cycle, runs the experiments
# the approver accepts, and releases a new report; what the stop led to is kept
# in superseded/.
new_case resume-declined
run_researcher RESEARCHER_CLAUDE_LOGIN=gemini RESEARCHER_CLAUDE_MODEL="$MOCK_LOGIN_MODEL" MOCK_OLD_RULE=true \
    MOCK_APPROVER_DECISIONS="revise revise approve" MOCK_STEP11_HOLD=true MOCK_READER_DECISION=revise \
    -- "Declined by the old rule"
assert_eq "$RC" 3 "held, as the former rule held it"
runs=("$OUT"/*/state.md)
RUN=$(dirname "${runs[0]}")
[ -s "${RUN}/methods-stop.md" ] || fail "no methods-stop.md"; ok
assert_eq "$(field status "$RUN")" audit_complete "held status"
assert_no_grep '^9$' "${CASE_DIR}/steps.log"
assert_eq "$(jq -r .settings.RESEARCHER_CLAUDE_LOGIN "${RUN}/run-config.json")" gemini "saved login"
# Step 11 edited a reviewed plan input after the approval.
echo 'Edited by the report step.' >> "${RUN}/success-criteria.md"
: > "${CASE_DIR}/steps.log"
: > "${CASE_DIR}/claude-calls.log"
run_researcher RESEARCHER_RUN_DIR="$RUN" RESEARCHER_CLAUDE_MODEL="$MOCK_LOGIN_MODEL" \
    MOCK_APPROVER_DECISIONS="revise revise approve"
assert_eq "$RC" 0 "resumed under the current rule"
assert_grep 'Re-entering Step 8 under the current rule' "${CASE_DIR}/stdout.log"
assert_eq "$(paste -sd' ' "${CASE_DIR}/steps.log")" "8 6 7 8 9 10 11" "steps after the resume"
[ ! -e "${RUN}/methods-stop.md" ] || fail "the old stop still stands"; ok
HISTORY=$(find "${RUN}/superseded" -mindepth 1 -maxdepth 1 -type d)
if [ ! -s "${HISTORY}/methods-stop.md" ] || [ ! -s "${HISTORY}/briefing.md" ] || [ ! -s "${HISTORY}/README.md" ]; then
    fail "the stop and its draft were not kept in superseded/"
fi
ok
assert_grep '^methods_reopened: ".*one-revision limit' "${RUN}/state.md"
assert_eq "$(field status "$RUN")" complete "status"
assert_eq "$(jq -c '[.rounds[].decisions.auto]' "${RUN}/reviews/approval/ledger.json")" '["revise","revise","approve"]' \
    "approval rounds"
jq -e '.rounds[-1].cycle_reason | test("approval round 2")' "${RUN}/reviews/plan/ledger.json" > /dev/null \
    || fail "no new plan cycle for the approver's request"; ok
jq -e '.rounds[-1].cycle_reason | test("superseded")' "${RUN}/reviews/presentation/ledger.json" > /dev/null \
    || fail "the new draft was not read in a new cycle"; ok
[ -s "${RUN}/experiments/exp-001/results.md" ] || fail "no experiment ran"; ok
assert_eq "$(grep -cv "^${TEST_ROOT}/logins/gemini " "${CASE_DIR}/claude-calls.log")" 0 "every session on the gemini login"
assert_grep "Agent backend: claude; model: ${MOCK_LOGIN_MODEL} \(login gemini\)" "${CASE_DIR}/stdout.log"
assert_eq "$(field final_outcome "$RUN")" complete "outcome"
assert_grep '^--subject \[Auto-Research\]' "${CASE_DIR}/email.log"

# A completed scoped study from the former rule had no eligible comparison.
# Preserve its exact prior publication branch, spend and delivered report when
# its owner explicitly reopens it. All services, including publication, are local.
new_case resume-completed-cap
write_run 2026-01-28-completed-cap 11 complete
RUN="${OUT}/2026-01-28-completed-cap"
profile=$("${REPO_DIR}/scripts/config.sh" --compute-profile local)
sed -i "2i compute_profile: \"$profile\"" "${RUN}/state.md"
sed -i '2i owner: study-owner' "${RUN}/state.md"
printf '{"exp-001":[]}\n' > "${RUN}/methods-dependencies.json"
"${MOCK_BIN}/mock-methods" 6 "$RUN" >/dev/null
review_rc=0
RESEARCHER_MAX_REVIEW_ROUNDS=1 MOCK_APPROVER_DECISIONS=revise MOCK_APPROVER_COUNTER="${CASE_DIR}/approver-calls" \
    python3 "$MOCK_REVIEW_HELPER" approve-auto "$RUN" || review_rc=$?
assert_eq "$review_rc" 5 "saved decision requested revision at the cap"
echo '# Prior report' > "${RUN}/briefing.md"
echo '{"figures":[],"reason":"Text-only study."}' > "${RUN}/review-figures.json"
python3 "$MOCK_REVIEW_HELPER" presentation "$RUN"
printf '%s\n' '{"status":"complete","outcome":"no-results","reasons":["The automatic approver still asked to revise at its round cap (1 rounds); open blocking findings: approval-1 (open-review-findings.md). Only individually eligible comparisons with prior affirmative approval could proceed."]}' > "${RUN}/run-outcome.json"
printf 'old private delivery\n' > "${RUN}/.email-sent"
printf 'old private email\n' > "${RUN}/email-draft.html"
printf '%s\n' '{"opening_usd":"1.50","operations":{"prior-preparation":{"max_usd":"2","actual_usd":"1"},"reserved-preparation":{"max_usd":"1","actual_usd":null}}}' > "${RUN}/experiment-spend.json"
cp "${RUN}/experiment-spend.json" "${CASE_DIR}/previous-spend.json"
make_bare_remote testorg/reopened-study README.md=prior
target="${REMOTES}/testorg/reopened-study.git"
original_head=$(git --git-dir="$target" rev-parse main)
git --git-dir="$target" branch reviewed-study main
published=https://github.com/testorg/reopened-study/tree/reviewed-study
printf '%s\n' "$published" > "${RUN}/.repo_url"
run_researcher RESEARCHER_OWNER=study-owner RESEARCHER_RUN_DIR="$RUN"
assert_eq "$RC" 2 "a completed study is closed to an ordinary pin"
run_researcher RESEARCHER_OWNER=other-owner RESEARCHER_RUN_DIR="$RUN" RESEARCHER_REOPEN_CAPPED=true
assert_eq "$RC" 2 "another owner cannot reopen the study"
run_researcher RESEARCHER_OWNER=study-owner RESEARCHER_RUN_DIR="$RUN" RESEARCHER_REOPEN_CAPPED=true \
    RESEARCHER_MAX_REVIEW_ROUNDS=1 "RESEARCHER_GUARD_CMD=echo '!budget hold'"
assert_eq "$RC" 2 "an active guard leaves the completed study closed"
assert_eq "$(field status "$RUN")" complete "state preserved"
run_researcher RESEARCHER_OWNER=study-owner RESEARCHER_RUN_DIR="$RUN" RESEARCHER_REOPEN_CAPPED=true RESEARCHER_MAX_REVIEW_ROUNDS=1
assert_eq "$RC" 0 "the owner continued the previously published study"
assert_eq "$(paste -sd' ' "${CASE_DIR}/steps.log")" "9 10 11" "the cached approval starts the remaining work without another writer"
assert_eq "$(cat "${RUN}/.repo_url")" "$published" "the same branch is published"
cmp "${CASE_DIR}/previous-spend.json" "${RUN}/experiment-spend.json" || fail "existing charges, opening balance or holds changed"; ok
git --git-dir="$target" merge-base --is-ancestor "$original_head" reviewed-study || fail "lost publication history"; ok
history="${RUN}/superseded/approval-$(field methods_reopened_revision "$RUN")"
assert_grep 'old private delivery' "${history}/.email-sent"
assert_grep 'old private email' "${history}/email-draft.html"
git --git-dir="$target" ls-tree -r --name-only reviewed-study > "${CASE_DIR}/published-files"
assert_no_grep 'superseded/approval-.*/(\.email-|email-)' "${CASE_DIR}/published-files"
assert_grep '^experiments/exp-001/results.md$' "${CASE_DIR}/published-files"

# A run whose Step 11 held its draft at the final reader's round cap, as the
# former rule did: resumed, it releases that draft with the open findings
# listed, without running a step again.
new_case resume-held-draft
run_researcher MOCK_STEP11_HOLD=true MOCK_READER_DECISION=revise -- "Held at the reader's cap"
assert_eq "$RC" 3 "held, as the former rule held it"
runs=("$OUT"/*/state.md)
RUN=$(dirname "${runs[0]}")
: > "${CASE_DIR}/steps.log"
run_researcher RESEARCHER_RUN_DIR="$RUN"
assert_eq "$RC" 0 "released on resume"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "a step ran again"; ok
assert_grep "Step 11 held its draft at the final reader's round cap" "${CASE_DIR}/stdout.log"
assert_grep '^- \*\*presentation-3\*\*' "${RUN}/open-review-findings.md"
assert_eq "$(field status "$RUN")" complete "status"
assert_grep '^--subject \[Auto-Research\]' "${CASE_DIR}/email.log"

# =============================================================================
# 1. Publish: private repo, main branch even with init.defaultBranch=master,
#    verified push, oversized file left out, findings posted to the issue.
# =============================================================================
new_case publish
set_issues <(issue_json 101 "Gradient routing persistence" "list:research-ideas" "Does routing persist?")
run_researcher RESEARCHER_MAX_FILE_MB=1 MOCK_BIG_FILE=true MOCK_NESTED_REPO=true
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 101)
[ -n "$RUN" ] || fail "no run directory for #101"
SLUG="research-gradient-routing-persistence"
assert_grep "^repo create tbuckworth/${SLUG} --private " "${CASE_DIR}/gh.log"
assert_no_grep "--public" "${CASE_DIR}/gh.log"
assert_eq "$(git -C "$RUN" rev-parse --abbrev-ref HEAD)" "main" "local branch"
assert_eq "$(git --git-dir="${REMOTES}/tbuckworth/${SLUG}.git" rev-parse refs/heads/main)" \
    "$(git -C "$RUN" rev-parse HEAD)" "remote main = local HEAD"
[ -z "$(git --git-dir="${REMOTES}/tbuckworth/${SLUG}.git" for-each-ref refs/heads/master)" ] || fail "master was pushed"; ok
assert_eq "$(cat "${RUN}/.repo_url")" "https://github.com/tbuckworth/${SLUG}" ".repo_url"
if git --git-dir="${REMOTES}/tbuckworth/${SLUG}.git" ls-tree -r --name-only main | grep -q 'big.dat'; then
    fail "oversized file was published"
fi; ok
[ -f "${RUN}/experiments/exp-001/big.dat" ] || fail "oversized file was deleted locally"; ok
assert_grep "not publishing experiments/exp-001/big.dat" "${CASE_DIR}/stdout.log"
if git --git-dir="${REMOTES}/tbuckworth/${SLUG}.git" ls-tree -r --name-only main | grep -q 'vendored-lib'; then
    fail "nested git repo was published"
fi; ok
assert_eq "$(git --git-dir="${REMOTES}/tbuckworth/${SLUG}.git" cat-file -p "main:experiments/exp-001/results.md" | grep -c Verdict)" "1" "experiment results published"
assert_eq "$(git --git-dir="${REMOTES}/tbuckworth/${SLUG}.git" cat-file -p main:README.md | head -1)" \
    "# Gradient routing persistence" "run README published"
assert_eq "$(git --git-dir="${REMOTES}/tbuckworth/${SLUG}.git" cat-file -p main:run-config.json | jq -r .settings.RESEARCHER_BACKEND)" \
    "claude" "run-config.json published"
assert_eq "$(field final_outcome "$RUN")" "complete" "final_outcome"
assert_eq "$(field publish_state "$RUN")" "pushed" "publish_state"
assert_eq "$(jq -r .outcome "${RUN}/run-outcome.json")" "complete" "run-outcome.json"
COMMENT=$(ls "${CASE_DIR}"/comments/101-*.md)
assert_grep "outcome: complete" "$COMMENT"
# The email composer is handed the original issue's link.
assert_grep "^- Original issue: https://github.com/tbuckworth/tasks/issues/101$" "${RUN}/.email-prompt.txt"
assert_grep "https://github.com/tbuckworth/${SLUG}/tree/main \(private\)" "$COMMENT"
assert_grep "https://github.com/tbuckworth/${SLUG}/blob/main/paper/paper.pdf" "$COMMENT"
assert_grep "\| exp-001 \| Routing localises the capability \| PASS \|" "$COMMENT"
assert_grep "Mock finding holds on the toy setup" "$COMMENT"
assert_grep "1\. Validate the metric at t=0" "$COMMENT"
# Step 11 wrote next-steps.md, so no session writes it again.
assert_no_grep "No next-steps.md after the workflow" "${CASE_DIR}/stdout.log"
assert_grep "vendored-lib/ not published: it is a separate git repository" "$COMMENT"
assert_grep "big.dat not published" "$COMMENT"
assert_grep "issue edit 101 --repo tbuckworth/tasks --add-label status:claude-processed" "${CASE_DIR}/gh.log"
assert_grep "^--subject \[Auto-Research\] Mock result" "${CASE_DIR}/email.log"
# Sent by the email session itself (its id), reviewed, never unrouted.
SESSION=$(sed -n 's/.*(session \([0-9a-f-]\{36\}\)).*/\1/p' "${CASE_DIR}/stdout.log" | head -1)
[ -n "$SESSION" ] || fail "no email session id logged"; ok
assert_grep "from=${SESSION} " "${CASE_DIR}/email.log"
assert_no_grep "unrouted" "${CASE_DIR}/email.log"
assert_grep "Email sent to self@example.test from the agents' account" "${CASE_DIR}/stdout.log"
[ -s "${RUN}/.email-sent" ] || fail "no .email-sent record"; ok
assert_grep "Final outcome: complete" "${RUN}/.email-prompt.txt"
assert_grep "send-results-email.sh ${RUN}" "${RUN}/.email-prompt.txt"
assert_grep "agent-mail: NOT SENT" "${RUN}/.email-prompt.txt"
[ ! -e "${RUN}/.issue-comment.md" ] || fail "comment scratch file left behind"; ok

# =============================================================================
# 2. Push failure is surfaced: no link anywhere, outcome 'unpublished',
#    flagged email subject, non-zero exit.
# =============================================================================
new_case push-failure
set_issues <(issue_json 102 "Memetic disease transmission" "list:research-ideas")
run_researcher MOCK_GH_CREATE_FAIL=true
assert_eq "$RC" "4" "exit code"
RUN=$(run_dir_for_issue 102)
[ ! -e "${RUN}/.repo_url" ] || fail ".repo_url written for a failed push"; ok
assert_eq "$(field final_outcome "$RUN")" "unpublished" "final_outcome"
COMMENT=$(ls "${CASE_DIR}"/comments/102-*.md)
assert_grep "finished but NOT PUBLISHED" "$COMMENT"
assert_grep "local only at \`mock-host:" "$COMMENT"
assert_no_grep "github.com/tbuckworth/research-" "$COMMENT"
assert_grep "^--subject \[UNPUBLISHED\] \[Auto-Research\]" "${CASE_DIR}/email.log"
assert_grep "Published: NO" "${RUN}/.email-prompt.txt"

# =============================================================================
# 3. A nearly full disk stops publishing before git touches it, and says why.
# =============================================================================
new_case disk-full
set_issues <(issue_json 103 "Salad versus soup" "list:research-ideas")
run_researcher RESEARCHER_MIN_FREE_MB=999999999
assert_eq "$RC" "4" "exit code"
RUN=$(run_dir_for_issue 103)
[ ! -d "${RUN}/.git" ] || fail "git ran on a full disk"; ok
assert_no_grep "^repo create" "${CASE_DIR}/gh.log"
jq -e '.reasons | any(test("disk nearly full"))' "${RUN}/run-outcome.json" > /dev/null || fail "disk reason missing"; ok
assert_grep "disk nearly full" "$(ls "${CASE_DIR}"/comments/103-*.md)"

# =============================================================================
# 4. A timeout after experiments compiles the report and the run stays
#    'complete', not 'failed' (tasks#1874).
# =============================================================================
new_case timeout-after-experiments
write_run 2026-01-01-timeout 9 experiments_complete
mkdir -p "${OUT}/2026-01-01-timeout/experiments/exp-001"
printf '## Component Tested\nX\n\n## Verdict: FAIL\n' > "${OUT}/2026-01-01-timeout/experiments/exp-001/results.md"
printf '| method-fidelity | PASS | t |\n' > "${OUT}/2026-01-01-timeout/experiments/exp-001/preflight.md"
run_researcher RESEARCHER_TIMEOUT_SECONDS=0 RESEARCHER_SKIP_PUBLISH=true -- "Ignored topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN="${OUT}/2026-01-01-timeout"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "11 " "steps run (audit skipped, report compiled)"
assert_eq "$(field status "$RUN")" "complete" "status"
assert_eq "$(field timed_out "$RUN")" "true" "timed_out"
assert_eq "$(field final_outcome "$RUN")" "complete-local" "final_outcome"
jq -e '.reasons | any(test("audit was skipped"))' "${RUN}/run-outcome.json" > /dev/null || fail "timeout reason missing"; ok

# =============================================================================
# 5. A timeout before any results ends 'timed_out' / 'failed', never complete.
# =============================================================================
new_case timeout-early
write_run 2026-01-02-early 2 research_complete
run_researcher RESEARCHER_TIMEOUT_SECONDS=0 RESEARCHER_SKIP_PUBLISH=true -- "Ignored topic"
assert_eq "$RC" "4" "exit code"
assert_eq "$(field status "${OUT}/2026-01-02-early")" "timed_out" "status"
assert_eq "$(field final_outcome "${OUT}/2026-01-02-early")" "failed" "final_outcome"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "a step ran after the timeout"; ok

# =============================================================================
# 5b. Each step's prompt gives its share of the time budget, and a step still
#     running when the report's time comes is stopped, not retried, and the
#     report starts (docs/WORKFLOW.md, Time Budget). A 40 s budget keeps 18% for
#     the report, so the audit is stopped about 33 s after the launch.
# =============================================================================
new_case report-time-stops-a-step
write_run 2026-01-02-report-time 9 experiments_complete
mkdir -p "${OUT}/2026-01-02-report-time/experiments/exp-001"
printf '## Component Tested\nX\n\n## Verdict: FAIL\n' > "${OUT}/2026-01-02-report-time/experiments/exp-001/results.md"
printf '| method-fidelity | PASS | t |\n' > "${OUT}/2026-01-02-report-time/experiments/exp-001/preflight.md"
LAUNCHED=$(date +%s)
run_researcher RESEARCHER_TIMEOUT_SECONDS=40 MOCK_SLOW_AT_STEP=10 MOCK_PROMPT_DIR="${CASE_DIR}/prompts" \
    RESEARCHER_SKIP_PUBLISH=true -- "Ignored topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN="${OUT}/2026-01-02-report-time"
[ $(( $(date +%s) - LAUNCHED )) -lt 120 ] || fail "the audit was not stopped at the report's time"; ok
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 11 " "steps run (audit stopped once, report compiled)"
assert_grep "Step 10 stopped unfinished: the report starts at" "${CASE_DIR}/stdout.log"
assert_eq "$(field status "$RUN")" "complete" "status"
assert_eq "$(field timed_out "$RUN")" "true" "timed_out"
assert_grep '^deadline: "20[0-9-]+T[0-9:]+Z"$' "${RUN}/state.md"
assert_grep "Step 10's share is [0-9]+ minutes: end it by" "${CASE_DIR}/prompts/step-10.prompt"
assert_grep "the runner stops any step still running and starts the report" "${CASE_DIR}/prompts/step-10.prompt"
assert_grep "Step 11's share is [0-9]+ minutes" "${CASE_DIR}/prompts/step-11.prompt"

new_case unreadable-time-budget-stops-the-step
# The runner restores the deadline after every session, so only a failing time-budget command leaves
# a step without its budget; a python3 ahead of the real one on PATH makes that one command fail.
mkdir -p "${CASE_DIR}/failbin"
cat > "${CASE_DIR}/failbin/python3" <<FAIL_PYTHON
#!/usr/bin/env bash
for arg in "\$@"; do
    [ "\$arg" = time-budget ] && { echo "time-budget: injected failure" >&2; exit 2; }
done
exec $(command -v python3) "\$@"
FAIL_PYTHON
chmod +x "${CASE_DIR}/failbin/python3"
write_run 2026-01-02-no-budget 9 experiments_complete
mkdir -p "${OUT}/2026-01-02-no-budget/experiments/exp-001"
printf '## Component Tested\nX\n\n## Verdict: FAIL\n' > "${OUT}/2026-01-02-no-budget/experiments/exp-001/results.md"
printf '| method-fidelity | PASS | t |\n' > "${OUT}/2026-01-02-no-budget/experiments/exp-001/preflight.md"
run_researcher PATH="${CASE_DIR}/failbin:${MOCK_BIN}:${PATH}" RESEARCHER_SKIP_PUBLISH=true -- "Ignored topic"
assert_grep "could not read step 10's time budget" "${CASE_DIR}/stdout.log"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "a step session started without its time budget"; ok

# =============================================================================
# 6. Picking: an issue that already ran here is not run again (tasks#1898),
#    a weeks-old unfinished run and an interactive run are not resumed.
# =============================================================================
new_case pick-dedupe
write_run 2026-03-24-old-run 11 complete autonomous 201
write_run 2026-08-25-stale 5 active autonomous
age_file_days "${OUT}/2026-08-25-stale/state.md" 30
write_run 2026-10-01-interactive 7 experiments_planned interactive
set_issues <(issue_json 201 "Loss basin hypothesis" "list:research-ideas") \
           <(issue_json 200 "Out-of-context scheming" "list:research-ideas")
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_grep "not resuming .*2026-08-25-stale" "${CASE_DIR}/stdout.log"
assert_grep "skip #201: already has a local run" "${CASE_DIR}/stdout.log"
assert_grep "Picked issue #200" "${CASE_DIR}/stdout.log"
[ -n "$(run_dir_for_issue 200)" ] || fail "no run for #200"; ok
assert_eq "$(field status "${OUT}/2026-08-25-stale")" "active" "stale run untouched"
assert_eq "$(field status "${OUT}/2026-10-01-interactive")" "experiments_planned" "interactive run untouched"

# =============================================================================
# 7. The same follow-up request filed twice runs once (tasks#1919/#1920).
# =============================================================================
new_case duplicate-followup
DUP_BODY=$'Needs a more realistic model organism.\n\n---\nParent: #1874 | Repo: https://github.com/tbuckworth/research-salad | Run: 2026-04-03-salad'
set_issues <(issue_json 1920 "[Follow-up] Needs a more realistic model organism" "list:research-ideas,type:follow-up,status:claude-processed" "$DUP_BODY") \
           <(issue_json 1919 "[Follow-up] Needs a more realistic model organism" "list:research-ideas,type:follow-up" "$DUP_BODY")
run_researcher
assert_eq "$RC" "0" "exit code"
assert_grep "skip #1919: duplicate follow-up" "${CASE_DIR}/stdout.log"
assert_grep "No unprocessed research ideas found" "${CASE_DIR}/stdout.log"
assert_no_run_created

# =============================================================================
# 8. Follow-up publishing works in place: the branch continues the prior repo,
#    keeps its files, adds this run's, excludes prior/, and nothing is staged
#    in TMPDIR (the April follow-ups filled /tmp and were lost).
# =============================================================================
new_case followup
make_bare_remote tbuckworth/research-prior \
    "README.md=prior readme" "prior-only.txt=kept" "state.md=prior state" \
    "method-spec.md=## Salad" "experiments/exp-001/results.md=## Verdict: PASS" \
    "references.bib=@article{prior2026}" "citation-registry.md=| prior2026 | verified |"
# The feedback has a rule of its own; only the footer's rule ends it.
FOLLOWUP_BODY=$'Use a bigger model organism.\n\n---\n\nKeep the old metric.\n\n---\nParent: #399 | Repo: https://github.com/tbuckworth/research-prior | Run: prior-run'
set_issues <(issue_json 400 "[Follow-up] Use a bigger model organism" "list:research-ideas,type:follow-up" "$FOLLOWUP_BODY")
run_researcher
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 400)
for path in method-spec.md references.bib citation-registry.md experiments/exp-001/results.md; do
    [ -f "${RUN}/prior/${path}" ] || fail "prior ${path} not carried over"
    ok
done
assert_grep "Keep the old metric" "${RUN}/followup-context.md"
assert_grep "Keep the old metric" "${RUN}/topic.txt"
assert_no_grep "Parent: #399" "${RUN}/topic.txt"
assert_eq "$(field prior_run_id "$RUN")" "prior-run" "prior_run_id"
grep -qE '^followup_key: [0-9a-f]{16}$' "${RUN}/state.md" || fail "followup_key not recorded"; ok
BARE="${REMOTES}/tbuckworth/research-prior.git"
BRANCH=$(git --git-dir="$BARE" for-each-ref --format='%(refname:short)' 'refs/heads/followup-*')
[ -n "$BRANCH" ] || fail "no follow-up branch pushed"; ok
TREE=$(git --git-dir="$BARE" ls-tree -r --name-only "$BRANCH")
for path in prior-only.txt followup-context.md topic.txt experiments/exp-001/results.md .gitignore; do
    printf '%s\n' "$TREE" | grep -qx "$path" || fail "branch is missing ${path}"
    ok
done
if printf '%s\n' "$TREE" | grep -q '^prior/'; then fail "prior/ was published"; fi; ok
assert_eq "$(git --git-dir="$BARE" cat-file -p "${BRANCH}:README.md")" "prior readme" "the prior repo's README kept"
assert_eq "$(git --git-dir="$BARE" rev-parse "${BRANCH}^")" "$(git --git-dir="$BARE" rev-parse main)" "branch parent is prior main"
assert_eq "$(cat "${RUN}/.repo_url")" "https://github.com/tbuckworth/research-prior/tree/${BRANCH}" ".repo_url"
assert_grep "outcome: complete" "$(ls "${CASE_DIR}"/comments/400-*.md)"
assert_grep "^\| Branch \| https://github.com/tbuckworth/research-prior/tree/${BRANCH} \(private\) \|" "$(ls "${CASE_DIR}"/comments/400-*.md)"
assert_grep "^Follow-up #400 finished" "$(ls "${CASE_DIR}"/comments/399-*.md)"
[ -z "$(ls -A "${CASE_DIR}/tmp")" ] || fail "files left in TMPDIR: $(ls -A "${CASE_DIR}/tmp")"; ok
[ -z "$(ls -A "${OUT}/.tmp" 2>/dev/null)" ] || fail "prior clone left behind"; ok

# =============================================================================
# 9. A slug already holding another run's repo is not pushed into.
# =============================================================================
new_case slug-collision
make_bare_remote tbuckworth/research-collision-topic "README.md=another run"
OTHER_HEAD=$(git --git-dir="${REMOTES}/tbuckworth/research-collision-topic.git" rev-parse main)
set_issues <(issue_json 500 "Collision topic" "list:research-ideas")
run_researcher
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 500)
assert_eq "$(git --git-dir="${REMOTES}/tbuckworth/research-collision-topic.git" rev-parse main)" "$OTHER_HEAD" "other run's repo untouched"
NEW_SLUG=$(cat "${RUN}/.publish_repo")
[ "$NEW_SLUG" != "research-collision-topic" ] || fail "reused the occupied slug"; ok
assert_eq "$(cat "${RUN}/.repo_url")" "https://github.com/tbuckworth/${NEW_SLUG}" ".repo_url"

# =============================================================================
# 10. Filing a follow-up is idempotent.
# =============================================================================
new_case create-followup
printf '%s\n' "Needs a more realistic model organism." > "${CASE_DIR}/feedback.txt"
FILED_BODY=$'Needs a more realistic model organism.\n\n---\nParent: #1874 | Repo: https://github.com/tbuckworth/research-salad | Run: 2026-04-03-salad'
set_issues <(issue_json 1919 "[Follow-up] Needs a more realistic model organism" "list:research-ideas,type:follow-up" "$FILED_BODY")
followup() {
    # followup [VAR=value ...]: files the follow-up of #1874; RC is its exit code.
    set +e
    env PATH="${MOCK_BIN}:${PATH}" MOCK_GH_LOG="${CASE_DIR}/gh.log" MOCK_ISSUES="${CASE_DIR}/issues.json" \
        MOCK_COMMENTS="${CASE_DIR}/comments" "$@" \
        "${REPO_DIR}/scripts/create-followup-issue.sh" --parent 1874 \
        --repo-url https://github.com/tbuckworth/research-salad --run-id 2026-04-03-salad \
        --source claude --feedback-file "${CASE_DIR}/feedback.txt" \
        > "${CASE_DIR}/followup.out" 2> "${CASE_DIR}/followup.err"
    RC=$?
    set -e
}
followup
assert_eq "$RC" "0" "exit code (already filed)"
assert_grep "Follow-up already exists \(same request\): https://github.com/tbuckworth/tasks/issues/1919" "${CASE_DIR}/followup.out"
assert_no_grep "^issue create" "${CASE_DIR}/gh.log"
# A parent that cannot be read stops it: its importance would be guessed.
echo '[]' > "${CASE_DIR}/issues.json"
followup
assert_eq "$RC" "1" "exit code (parent unreadable)"
assert_grep "ERROR: could not read parent issue #1874" "${CASE_DIR}/followup.err"
assert_no_grep "^issue create" "${CASE_DIR}/gh.log"
# The follow-up takes its parent's importance (agent-spare only starts high or
# medium ideas), or medium, with a warning, when the parent has none.
set_issues <(issue_json 1874 "Salad topic" "list:research-ideas")
followup
assert_eq "$RC" "0" "exit code"
assert_grep "issue create .*<!-- followup-key: [0-9a-f]{16} -->" <(tr '\n' ' ' < "${CASE_DIR}/gh.log")
assert_grep "Created follow-up issue" "${CASE_DIR}/followup.out"
assert_grep "^issue create .*--label list:research-ideas --label type:follow-up --label source:claude --label importance:medium --body" \
    <(grep '^issue create' "${CASE_DIR}/gh.log" | tail -1)
assert_grep "WARN: parent issue #1874 has no importance label; the follow-up gets importance:medium" "${CASE_DIR}/followup.err"
for imp in high low; do
    set_issues <(issue_json 1874 "Salad topic" "list:research-ideas,importance:${imp}")
    followup
    assert_grep "--label importance:${imp} --body" <(grep '^issue create' "${CASE_DIR}/gh.log" | tail -1)
done
# A link comment on the parent that fails: the issue exists, unlinked, and it says so.
followup MOCK_GH_COMMENT_FAIL=true
assert_eq "$RC" "1" "exit code (parent not linked)"
assert_grep "HTTP 502: mock comment outage" "${CASE_DIR}/followup.err"
assert_grep "ERROR: follow-up https://github.com/tbuckworth/tasks/issues/999 was created, but the link comment on parent issue #1874 failed" \
    "${CASE_DIR}/followup.err"
# --source is required: which backend files the follow-up is not guessed.
set +e
env PATH="${MOCK_BIN}:${PATH}" MOCK_GH_LOG="${CASE_DIR}/gh.log" MOCK_ISSUES="${CASE_DIR}/issues.json" \
    "${REPO_DIR}/scripts/create-followup-issue.sh" --parent 1874 --repo-url https://github.com/tbuckworth/research-salad \
    --run-id 2026-04-03-salad --feedback-file "${CASE_DIR}/feedback.txt" > "${CASE_DIR}/followup.out" 2> "${CASE_DIR}/followup.err"
RC=$?
set -e
assert_eq "$RC" "1" "exit code (no --source)"
assert_grep "ERROR: --source is required" "${CASE_DIR}/followup.err"

# =============================================================================
# 11. An EMPTY public repo (one a failed push can leave) is not reused for a
#     private run: results would go public while every report said private.
# =============================================================================
new_case empty-public-repo
git init -q --bare "${REMOTES}/tbuckworth/research-empty-public-topic.git"
echo public > "${REMOTES}/tbuckworth/research-empty-public-topic.git/mock-visibility"
set_issues <(issue_json 700 "Empty public topic" "list:research-ideas")
run_researcher
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 700)
[ -z "$(git --git-dir="${REMOTES}/tbuckworth/research-empty-public-topic.git" for-each-ref)" ] || fail "pushed into the empty public repo"; ok
NEW_SLUG=$(cat "${RUN}/.publish_repo")
assert_eq "$(cat "${REMOTES}/tbuckworth/${NEW_SLUG}.git/mock-visibility")" "private" "new repo visibility"
assert_grep "\(private\)" "$(ls "${CASE_DIR}"/comments/700-*.md)"

# =============================================================================
# 12. If GitHub reports a different visibility than requested, nothing is pushed.
# =============================================================================
new_case visibility-mismatch
set_issues <(issue_json 701 "Visibility mismatch topic" "list:research-ideas")
run_researcher MOCK_GH_FORCE_VISIBILITY=public
assert_eq "$RC" "4" "exit code"
RUN=$(run_dir_for_issue 701)
assert_eq "$(field final_outcome "$RUN")" "unpublished" "final_outcome"
[ -z "$(git --git-dir="${REMOTES}/tbuckworth/research-visibility-mismatch-topic.git" for-each-ref)" ] || fail "pushed into a public repo"; ok
jq -e '.reasons | any(test("is public, not private"))' "${RUN}/run-outcome.json" > /dev/null || fail "visibility reason missing"; ok

# =============================================================================
# 13. A follow-up of a follow-up continues the named branch
#     (.../tree/<branch>), not the default branch.
# =============================================================================
new_case followup-of-followup
make_bare_remote tbuckworth/research-chain "README.md=chain readme" "state.md=main state"
CHAIN_WORK="${CASE_DIR}/chain-work"
git clone -q "file://${REMOTES}/tbuckworth/research-chain.git" "$CHAIN_WORK"
git -C "$CHAIN_WORK" checkout -q -b followup-2026-09-01-first
echo "first follow-up state" > "${CHAIN_WORK}/state.md"
echo "only on the follow-up branch" > "${CHAIN_WORK}/chain-only.txt"
git -C "$CHAIN_WORK" add -A && git -C "$CHAIN_WORK" commit -q -m "first follow-up"
git -C "$CHAIN_WORK" push -q origin followup-2026-09-01-first
CHAIN_BASE=$(git -C "$CHAIN_WORK" rev-parse HEAD)
CHAIN_BODY=$'Now try a 7B organism.\n\n---\nParent: #398 | Repo: https://github.com/tbuckworth/research-chain/tree/followup-2026-09-01-first | Run: first-followup'
set_issues <(issue_json 401 "[Follow-up] Now try a 7B organism" "list:research-ideas,type:follow-up" "$CHAIN_BODY")
run_researcher
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 401)
assert_grep "first follow-up state" "${RUN}/prior/state.md"
BARE="${REMOTES}/tbuckworth/research-chain.git"
BRANCH=$(git --git-dir="$BARE" for-each-ref --format='%(refname:short)' 'refs/heads/followup-*' | grep -v first)
assert_eq "$(git --git-dir="$BARE" rev-parse "${BRANCH}^")" "$CHAIN_BASE" "based on the continued branch"
git --git-dir="$BARE" ls-tree -r --name-only "$BRANCH" | grep -qx chain-only.txt || fail "continued branch's files missing"; ok
assert_eq "$(cat "${RUN}/.repo_url")" "https://github.com/tbuckworth/research-chain/tree/${BRANCH}" ".repo_url"

# =============================================================================
# 14. A follow-up never pushes private-mode results into a public prior repo.
# =============================================================================
new_case followup-public-prior
REMOTE_VISIBILITY=public make_bare_remote tbuckworth/research-public-prior "README.md=public"
PUB_BODY=$'More seeds please.\n\n---\nParent: #397 | Repo: https://github.com/tbuckworth/research-public-prior | Run: public-run'
set_issues <(issue_json 402 "[Follow-up] More seeds please" "list:research-ideas,type:follow-up" "$PUB_BODY")
run_researcher
assert_eq "$RC" "4" "exit code"
RUN=$(run_dir_for_issue 402)
assert_eq "$(field final_outcome "$RUN")" "unpublished" "final_outcome"
[ -z "$(git --git-dir="${REMOTES}/tbuckworth/research-public-prior.git" for-each-ref 'refs/heads/followup-*')" ] || fail "pushed into a public prior repo"; ok
assert_grep "research-public-prior is public, not private, so nothing was pushed there" "$(ls "${CASE_DIR}"/comments/402-*.md)"

# =============================================================================
# 15. A usage-limit notice during Step 11 pauses the run; it is not counted as
#     a completed step (which would call the provider again and again until
#     the timeout).
# =============================================================================
new_case limit-at-report
write_run 2026-01-03-limit 10 audit_complete
run_researcher MOCK_LIMIT_AT_STEP=11 -- "Ignored topic"
assert_eq "$RC" "3" "exit code (paused)"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "11 " "provider calls"
assert_eq "$(field status "${OUT}/2026-01-03-limit")" "audit_complete" "status left resumable"
[ -z "$(ls -A "${CASE_DIR}/comments")" ] || fail "a paused run commented on an issue"; ok
# Step 11 writes next-steps.md when the run resumes.
assert_no_grep "No next-steps.md after the workflow" "${CASE_DIR}/stdout.log"

new_case weekly-limit-at-report
write_run 2026-01-03-weekly-limit 10 audit_complete
run_researcher RESEARCHER_STEP_ATTEMPTS=2 MOCK_WEEKLY_LIMIT_AT_STEP=11 -- "Ignored topic"
assert_eq "$RC" "3" "exit code (paused on weekly limit)"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "11 " "provider calls"
assert_eq "$(field status "${OUT}/2026-01-03-weekly-limit")" "audit_complete" "status left resumable"
assert_eq "$(field last_pause_reason "${OUT}/2026-01-03-weekly-limit")" "provider usage/session limit reached" "pause reason"

# 15b. ...and the same during a Step 10 remediation round: the notice must not
#      count as a finished audit round (that would skip remediation silently).
new_case limit-at-audit
write_run 2026-01-05-audit-limit 10 audit_remediating
run_researcher MOCK_LIMIT_AT_STEP=10 -- "Ignored topic"
assert_eq "$RC" "3" "exit code (paused)"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 " "provider calls"
assert_eq "$(field status "${OUT}/2026-01-05-audit-limit")" "audit_remediating" "status left resumable"

# 15b'. ...nor does a round that stopped without progress (an agent failed
#       twice, and the step said so in step_incomplete): it is a failed attempt,
#       retried with the field cleared, and it fails the run when the retries
#       run out.
new_case audit-incomplete
write_run 2026-01-26-audit-incomplete 10 audit_remediating
run_researcher RESEARCHER_SKIP_PUBLISH=true MOCK_INCOMPLETE_AT_STEP=10 -- "Ignored topic"
assert_eq "$RC" "4" "exit code (failed)"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 " "one attempt, not another round"
assert_eq "$(field status "${OUT}/2026-01-26-audit-incomplete")" "failed" "status"
assert_eq "$(field step_incomplete "${OUT}/2026-01-26-audit-incomplete")" "results-auditor: no output twice" "reason kept"
assert_grep "Step 10 stopped without progress: results-auditor: no output twice" "${CASE_DIR}/stdout.log"
new_case audit-incomplete-retry
write_run 2026-01-27-audit-retry 9 mock_step_complete
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_STEP_ATTEMPTS=2 MOCK_INCOMPLETE_AT_STEP=10 \
    "MOCK_INCOMPLETE_ONCE=${CASE_DIR}/incomplete-once" -- "Ignored topic"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 10 11 " "the step retried, then the report"
assert_grep "Retrying step 10 \(attempt 2/2\)" "${CASE_DIR}/stdout.log"
assert_eq "$(field step_incomplete "${OUT}/2026-01-27-audit-retry")" "" "cleared on retry"

# 15b''. An audit that asks for round after round is stopped one round past
#        RESEARCHER_MAX_AUDIT_ROUNDS (the cap the step itself is given), and
#        the report is compiled.
new_case audit-ceiling
write_run 2026-01-27-audit-ceiling 9 experiments_complete
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true RESEARCHER_MAX_AUDIT_ROUNDS=1 \
    MOCK_AUDIT_REMEDIATE=true -- "Ignored topic"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "10 10 11 " "two audit rounds, then the report"
assert_grep "Audit-remediation ceiling reached \(2 rounds\)" "${CASE_DIR}/stdout.log"
assert_eq "$(field status "${OUT}/2026-01-27-audit-ceiling")" "complete" "status"

# 15c. A guard (RESEARCHER_GUARD_CMD) holds the run between steps: it pauses
#      before calling the provider, records why, and resumes once it is quiet.
new_case guard-hold
write_run 2026-01-06-guard 3 mock_step_complete
echo "other agents are busy on this login" > "${CASE_DIR}/hold"
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_GUARD_CMD=cat ${CASE_DIR}/hold" -- "Ignored topic"
assert_eq "$RC" "3" "exit code (paused by guard)"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "the provider ran although the guard held"; ok
assert_eq "$(field current_step "${OUT}/2026-01-06-guard")" "3" "current_step kept"
assert_eq "$(field last_pause_reason "${OUT}/2026-01-06-guard")" "other agents are busy on this login" "pause reason"
assert_grep "Guard: other agents are busy" "${CASE_DIR}/stdout.log"
: > "${CASE_DIR}/hold"
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_GUARD_CMD=cat ${CASE_DIR}/hold" -- "Ignored topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "4 5 6 7 8 9 10 11 " "resumed at step 4"

# 15c'. A step that ends without advancing because the guard now holds (it
#       asked for budget mid-step) pauses instead of spending its retries.
new_case guard-mid-step
write_run 2026-01-09-guard-mid 8 mock_step_complete
: > "${CASE_DIR}/hold"
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_STEP_ATTEMPTS=3 MOCK_STALL_AT_STEP=9 \
    "MOCK_STALL_HOLD_FILE=${CASE_DIR}/hold" "RESEARCHER_GUARD_CMD=cat ${CASE_DIR}/hold" -- "Ignored topic"
assert_eq "$RC" "3" "exit code (paused mid-step by guard)"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "9 " "one attempt, no retries"
assert_eq "$(field current_step "${OUT}/2026-01-09-guard-mid")" "8" "current_step kept"
assert_eq "$(field last_pause_reason "${OUT}/2026-01-09-guard-mid")" "waiting for budget" "pause reason"

# 15e. A pinned run: RESEARCHER_RUN_DIR resumes exactly that run even when a
#      newer unfinished one exists, and refuses a finished one; NO_RESUME starts
#      the requested issue fresh instead of resuming something else.
new_case pinned-run
write_run 2026-01-10-mine 10 audit_complete
mkdir -p "${OUT}/2026-01-10-mine/experiments/exp-001"
printf '## Component Tested\nX\n\n## Verdict: PASS\n' > "${OUT}/2026-01-10-mine/experiments/exp-001/results.md"
printf '| method-fidelity | PASS | t |\n' > "${OUT}/2026-01-10-mine/experiments/exp-001/preflight.md"
write_run 2026-01-11-someone-elses 3 mock_step_complete
touch "${OUT}/2026-01-11-someone-elses/state.md"
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_RUN_DIR=${OUT}/2026-01-10-mine" -- "Ignored topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "11 " "resumed the pinned run only"
assert_grep "owner: none; pinned run: ${OUT}/2026-01-10-mine$" "${CASE_DIR}/stdout.log"
assert_eq "$(field current_step "${OUT}/2026-01-11-someone-elses")" "3" "the other run untouched"
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_RUN_DIR=${OUT}/2026-01-10-mine" -- "Ignored topic"
assert_eq "$RC" "2" "a finished pinned run is refused"
: > "${CASE_DIR}/steps.log"
set_issues <(issue_json 301 "Fresh idea" "list:research-ideas" "Body")
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true RESEARCHER_NO_RESUME=true RESEARCHER_ISSUE=301
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
[ -n "$(run_dir_for_issue 301)" ] || fail "no fresh run for #301"; ok
assert_eq "$(field current_step "${OUT}/2026-01-11-someone-elses")" "3" "still untouched"

# 15d. ...but never while the run's cluster jobs are outstanding, or while the
#      job-wait hook cannot say whether they are.
new_case guard-jobs
write_run 2026-01-07-guard-jobs 10 audit_complete
mkdir -p "${OUT}/2026-01-07-guard-jobs/experiments/exp-001"
printf '## Component Tested\nX\n\n## Verdict: PASS\n' > "${OUT}/2026-01-07-guard-jobs/experiments/exp-001/results.md"
printf '| method-fidelity | PASS | t |\n' > "${OUT}/2026-01-07-guard-jobs/experiments/exp-001/preflight.md"
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_GUARD_CMD=echo hold" \
    "RESEARCHER_JOB_WAIT_CMD=echo 4242" -- "Ignored topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "11 " "the step ran despite the hold"
assert_grep "job\(s\) 4242 are still outstanding" "${CASE_DIR}/stdout.log"
# The job-wait hook is time-limited like the guard: a hung one is stopped.
new_case job-hook-timeout
write_run 2026-01-17-job-hook 10 audit_complete
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_GUARD_CMD=echo hold" \
    "RESEARCHER_JOB_WAIT_CMD=sleep 5; touch ${CASE_DIR}/hook-finished; echo 4242" \
    RESEARCHER_JOB_WAIT_CMD_TIMEOUT_SECONDS=1 -- "Ignored topic"
[ ! -e "${CASE_DIR}/hook-finished" ] || fail "the job-wait hook ran past its time limit"; ok
assert_grep "WARN: hook stopped at its 1s limit" "${CASE_DIR}/stdout.log"
assert_grep "Guard asked to hold \(hold\), but this run's jobs could not be checked; carrying on" "${CASE_DIR}/stdout.log"
# A job-wait hook that fails is an unknown answer, not "no jobs": the guard's
# hold does not pause the run on it.
new_case guard-jobs-unknown
write_run 2026-01-22-guard-unknown 10 audit_complete
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_GUARD_CMD=echo hold" \
    "RESEARCHER_JOB_WAIT_CMD=echo 'squeue: mock outage' >&2; exit 1" -- "Ignored topic"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "11 " "the step ran despite the hold"
assert_grep "WARN: the job-wait hook failed \(exit 1\): squeue: mock outage" "${CASE_DIR}/stdout.log"
# ...except a hold marked "!" (a stop), which applies at once: before a step,
# and while a stalled step waits for its jobs.
new_case guard-stop-jobs
write_run 2026-01-12-guard-stop 10 audit_complete
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_GUARD_CMD=echo '! stopped by Titus'" \
    "RESEARCHER_JOB_WAIT_CMD=echo 4242" -- "Ignored topic"
assert_eq "$RC" "3" "exit code (stopped despite jobs)"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "a step ran although the run was stopped"; ok
assert_eq "$(field last_pause_reason "${OUT}/2026-01-12-guard-stop")" "stopped by Titus" "pause reason"
new_case guard-stop-wait
write_run 2026-01-13-guard-wait 8 mock_step_complete
: > "${CASE_DIR}/hold"
run_researcher RESEARCHER_SKIP_PUBLISH=true MOCK_STALL_AT_STEP=9 "MOCK_STALL_HOLD_FILE=${CASE_DIR}/hold" \
    "MOCK_STALL_HOLD_TEXT=! stopped by Titus" "RESEARCHER_GUARD_CMD=cat ${CASE_DIR}/hold" \
    "RESEARCHER_JOB_WAIT_CMD=echo 4242" RESEARCHER_JOB_WAIT_POLL_SECONDS=1 -- "Ignored topic"
assert_eq "$RC" "3" "exit code (stopped while waiting)"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "9 " "no retry after the stop"
assert_eq "$(field current_step "${OUT}/2026-01-13-guard-wait")" "8" "current_step kept"
assert_grep "Guard: stopped by Titus \(job\(s\) 4242 keep running" "${CASE_DIR}/stdout.log"
# A step that ends while its job runs is retried, once the job has left the
# queue (the mock squeue below reports it once), without spending an attempt...
new_case job-wait-refund
write_run 2026-01-18-job-refund 8 mock_step_complete
run_researcher RESEARCHER_SKIP_PUBLISH=true MOCK_SUBMIT_AT_STEP=9 "MOCK_JOB_FILE=${CASE_DIR}/job" \
    "RESEARCHER_JOB_WAIT_CMD=cat ${CASE_DIR}/job 2>/dev/null; rm -f ${CASE_DIR}/job" \
    RESEARCHER_JOB_WAIT_POLL_SECONDS=1 -- "Ignored topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "9 9 10 11 " "step 9 retried after its job"
assert_grep "retrying without spending an attempt \(refund 1/10\)" "${CASE_DIR}/stdout.log"
# ...and a job-wait hook that fails while the step waits is an unknown answer:
# the step keeps waiting, without spending an attempt, until the hook answers.
new_case job-wait-hook-error
write_run 2026-01-23-job-error 8 mock_step_complete
run_researcher RESEARCHER_SKIP_PUBLISH=true MOCK_SUBMIT_AT_STEP=9 "MOCK_JOB_FILE=${CASE_DIR}/job" \
    "RESEARCHER_JOB_WAIT_CMD=[ -e ${CASE_DIR}/asked ] || { touch ${CASE_DIR}/asked; echo 'squeue: mock outage' >&2; exit 1; }" \
    RESEARCHER_JOB_WAIT_POLL_SECONDS=1 -- "Ignored topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "9 9 10 11 " "step 9 retried once the hook answered"
assert_grep "WARN: the job-wait hook failed \(exit 1\): squeue: mock outage" "${CASE_DIR}/stdout.log"
assert_grep "retrying without spending an attempt \(refund 1/10\)" "${CASE_DIR}/stdout.log"
# The mats profile's own job-wait command: squeue listing no job of this run is
# the answer "none" (the hold pauses the run); ssh failing is no answer (it
# does not).
new_case mats-job-wait
write_run 2026-01-24-mats 10 audit_complete
mkdir -p "${OUT}/2026-01-24-mats/experiments/exp-001" "${CASE_DIR}/bin"
printf '## Component Tested\nX\n\n## Verdict: PASS\n' > "${OUT}/2026-01-24-mats/experiments/exp-001/results.md"
printf '| method-fidelity | PASS | t |\n' > "${OUT}/2026-01-24-mats/experiments/exp-001/preflight.md"
# Stands in for `ssh mats squeue ...`, which a test must not reach: it prints
# MOCK_SQUEUE, or fails as an unreachable host does when that is "down".
cat > "${CASE_DIR}/bin/ssh" <<'MOCK_SSH'
#!/usr/bin/env bash
if [ "${MOCK_SQUEUE:-}" = down ]; then
    echo "ssh: connect to host mats port 22: Connection refused" >&2
    exit 255
fi
printf '%s\n' "${MOCK_SQUEUE:-}"
MOCK_SSH
chmod +x "${CASE_DIR}/bin/ssh"
run_researcher "PATH=${CASE_DIR}/bin:${MOCK_BIN}:${PATH}" RESEARCHER_COMPUTE_PROFILE=mats RESEARCHER_SKIP_PUBLISH=true \
    "RESEARCHER_GUARD_CMD=echo hold" "MOCK_SQUEUE=4242 /mnt/nw/home/t.buckworth/researcher-runs/other-run" -- "Ignored topic"
assert_eq "$RC" "3" "exit code (no jobs of this run, so the hold applies)"
assert_eq "$(field last_pause_reason "${OUT}/2026-01-24-mats")" "hold" "pause reason"
run_researcher "PATH=${CASE_DIR}/bin:${MOCK_BIN}:${PATH}" RESEARCHER_COMPUTE_PROFILE=mats RESEARCHER_SKIP_PUBLISH=true \
    "RESEARCHER_GUARD_CMD=echo hold" MOCK_SQUEUE=down -- "Ignored topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "11 " "the step ran: squeue could not be asked"
assert_grep "WARN: the job-wait hook failed \(exit 255\): ssh: connect to host mats" "${CASE_DIR}/stdout.log"
# ...but a job that outlasts the step's wait budget spends the attempt.
new_case job-wait-gave-up
write_run 2026-01-19-job-gave-up 8 mock_step_complete
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true MOCK_STALL_AT_STEP=9 \
    "RESEARCHER_JOB_WAIT_CMD=echo 4242" RESEARCHER_JOB_WAIT_POLL_SECONDS=1 RESEARCHER_JOB_WAIT_MAX_SECONDS=1 \
    -- "Ignored topic"
assert_eq "$RC" "4" "exit code (failed)"
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "9 " "one attempt"
assert_grep "giving up on waiting" "${CASE_DIR}/stdout.log"
assert_eq "$(field status "${OUT}/2026-01-19-job-gave-up")" "failed" "status"

# 15f. A run with an owner (RESEARCHER_OWNER) is never resumed by a plain run,
#      and keeps its owner through the steps.
new_case owned-run
write_run 2026-01-14-owned 3 mock_step_complete
sed -i 's/^mode: autonomous$/mode: autonomous\nowner: agent-spare/' "${OUT}/2026-01-14-owned/state.md"
set_issues <(issue_json 302 "Owned idea" "list:research-ideas" "Body")
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true RESEARCHER_ISSUE=302
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(field current_step "${OUT}/2026-01-14-owned")" "3" "the owned run untouched"
assert_grep "Not resuming .*2026-01-14-owned: it belongs to agent-spare" "${CASE_DIR}/stdout.log"
assert_eq "$(field owner "$(run_dir_for_issue 302)")" "" "a plain run has no owner"
set_issues <(issue_json 303 "Spare idea" "list:research-ideas" "Body")
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true RESEARCHER_OWNER=agent-spare \
    RESEARCHER_NO_RESUME=true RESEARCHER_ISSUE=303
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(field owner "$(run_dir_for_issue 303)")" "agent-spare" "the owner is recorded and kept"
run_researcher "RESEARCHER_OWNER=bad owner" -- "Ignored topic"
assert_eq "$RC" "2" "an unsafe owner is refused"
new_case guard-broken
write_run 2026-01-08-guard-broken 10 audit_complete
mkdir -p "${OUT}/2026-01-08-guard-broken/experiments/exp-001"
printf '## Component Tested\nX\n\n## Verdict: PASS\n' > "${OUT}/2026-01-08-guard-broken/experiments/exp-001/results.md"
printf '| method-fidelity | PASS | t |\n' > "${OUT}/2026-01-08-guard-broken/experiments/exp-001/preflight.md"
# A guard that fails holds the run, saying why: its first stderr line, or its
# exit status when it printed none.
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_GUARD_CMD=false" -- "Ignored topic"
assert_eq "$RC" "3" "exit code (paused by a failed guard)"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "the provider ran although the guard failed"; ok
assert_eq "$(field last_pause_reason "${OUT}/2026-01-08-guard-broken")" "guard failed: exit 1" "pause reason"
run_researcher RESEARCHER_SKIP_PUBLISH=true "RESEARCHER_GUARD_CMD=echo 'agent-board unreachable' >&2; exit 7" -- "Ignored topic"
assert_eq "$RC" "3" "exit code (paused by a failed guard)"
assert_eq "$(field last_pause_reason "${OUT}/2026-01-08-guard-broken")" "guard failed: agent-board unreachable" "pause reason"

# =============================================================================
# 16. A pause inside the timeout fast-track resumes at Step 11, not at the
#     step after the one that timed out.
# =============================================================================
new_case timeout-pause-resume
write_run 2026-01-04-tpr 7 experiments_planned
mkdir -p "${OUT}/2026-01-04-tpr/experiments/exp-001"
printf '## Component Tested\nX\n\n## Verdict: PASS\n' > "${OUT}/2026-01-04-tpr/experiments/exp-001/results.md"
printf '| method-fidelity | PASS | t |\n' > "${OUT}/2026-01-04-tpr/experiments/exp-001/preflight.md"
run_researcher RESEARCHER_TIMEOUT_SECONDS=0 MOCK_LIMIT_AT_STEP=11 RESEARCHER_SKIP_PUBLISH=true -- "Ignored topic"
assert_eq "$RC" "3" "first invocation pauses"
assert_eq "$(field current_step "${OUT}/2026-01-04-tpr")" "10" "current_step after fast-track"
: > "${CASE_DIR}/steps.log"
run_researcher RESEARCHER_SKIP_PUBLISH=true -- "Ignored topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "11 " "resume runs only the report"
assert_eq "$(field final_outcome "${OUT}/2026-01-04-tpr")" "complete-local" "final_outcome"
jq -e '.reasons | any(test("audit was skipped"))' "${OUT}/2026-01-04-tpr/run-outcome.json" > /dev/null || fail "timeout caveat lost on resume"; ok

# =============================================================================
# 17. Two runs of the same topic on the same day get separate directories.
# =============================================================================
new_case same-day-rerun
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Same topic"
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Same topic"
same_topic_runs=("$OUT"/*-same-topic*)
assert_eq "${#same_topic_runs[@]}" "2" "run directories"
ls -d "$OUT"/*-same-topic-2 > /dev/null || fail "second run not suffixed"; ok
# A topic whose 60-character cut ends between two words names its run without
# a trailing hyphen.
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- \
    "Does gradient routing localise unwanted capabilities in toy models"
ls -d "$OUT"/*-does-gradient-routing-localise-unwanted-capabilities-in-toy > /dev/null \
    || fail "run directory not named by the trimmed slug: $(ls "$OUT")"; ok

# =============================================================================
# 17b. state.md values a model quoted or commented are read as YAML values: a
#      quoted terminal status is not resumed, and a quoted run_id does not
#      leak its quotes into the reports.
# =============================================================================
new_case quoted-state
write_run 2026-01-16-quoted-done 11 '"complete"  # report compiled'
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Fresh quoted topic"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_eq "$(tr '\n' ' ' < "${CASE_DIR}/steps.log")" "1 2 3 4 5 6 7 8 9 10 11 " "a fresh run, not the finished one"
ls -d "$OUT"/*-fresh-quoted-topic > /dev/null || fail "no run for the topic"; ok
# A topic with quotes and backslashes is written to state.md and read back intact.
QUOTED_TOPIC='Is "honesty" one direction? Compare C:\new and \"x\"'
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "$QUOTED_TOPIC"
RUN=$(ls -d "$OUT"/*-is-honesty-one-direction-*)
assert_eq "$(python3 "$LIB" state-field "${RUN}/state.md" topic)" "$QUOTED_TOPIC" "topic round trip"
new_case quoted-run-id
write_run 2026-01-15-quoted 2 research_complete autonomous 950
sed -i 's/^run_id: .*/run_id: "2026-01-15-quoted"/' "${OUT}/2026-01-15-quoted/state.md"
run_researcher RESEARCHER_TIMEOUT_SECONDS=0 -- "Ignored topic"
assert_eq "$RC" "4" "exit code"
assert_grep "^<!-- researcher-run: 2026-01-15-quoted outcome: failed -->" "$(ls "${CASE_DIR}"/comments/950-*.md)"

# =============================================================================
# 18. A model rewrite that drops run_id/topic/issue_number does not silently
#     kill the wrapper before publishing and reporting.
# =============================================================================
new_case stripped-state
set_issues <(issue_json 800 "Stripped state topic" "list:research-ideas")
run_researcher MOCK_STRIP_FIELDS_AT_STEP=11
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 800)
[ -n "$RUN" ] || fail "issue_number not restored"; ok
assert_eq "$(field run_id "$RUN")" "$(basename "$RUN")" "run_id restored"
assert_grep "outcome: complete" "$(ls "${CASE_DIR}"/comments/800-*.md)"

# 18b. A state.md the wrapper cannot write stops the run (exit 1) and says so;
#      nothing writes a field anywhere else in the file instead.
new_case broken-state
write_run 2026-01-21-broken 10 audit_complete
run_researcher RESEARCHER_SKIP_PUBLISH=true MOCK_BREAK_STATE_AT_STEP=11 -- "Ignored topic"
assert_eq "$RC" "1" "exit code"
assert_grep "ERROR: could not write status: failed to .*2026-01-21-broken/state.md" "${CASE_DIR}/stdout.log"
assert_no_grep "^status: failed" "${OUT}/2026-01-21-broken/state.md"

# =============================================================================
# 19. The secret scan refuses a staged file (a cite key that reads as an API
#     key). It is left out with the reason and the rest is published.
# =============================================================================
new_case secret-scan
set_issues <(issue_json 901 "Secret scan false positive" "list:research-ideas")
run_researcher MOCK_SECRET=true
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 901)
SLUG="research-secret-scan-false-positive"
assert_eq "$(field publish_state "$RUN")" "pushed" "publish_state"
if git --git-dir="${REMOTES}/tbuckworth/${SLUG}.git" ls-tree -r --name-only main | grep -q 'search-001-academic.md'; then
    fail "flagged file was published"
fi; ok
[ -f "${RUN}/literature/search-001-academic.md" ] || fail "flagged file was removed locally"; ok
assert_grep "literature/search-001-academic.md not published: the secret scan flagged line 2 \(generic-api-key\)" \
    "$(ls "${CASE_DIR}"/comments/901-*.md)"

# =============================================================================
# 20. A commit the hook refuses reports the hook's reason, not a disk guess.
# =============================================================================
new_case commit-refused
set_issues <(issue_json 902 "Commit refused by hook" "list:research-ideas")
run_researcher MOCK_SECRET=true MOCK_SECRET_UNSEEN=true
assert_eq "$RC" "4" "exit code"
RUN=$(run_dir_for_issue 902)
assert_eq "$(field final_outcome "$RUN")" "unpublished" "final_outcome"
assert_grep "git commit failed: COMMIT BLOCKED: a secret was found in your staged changes" "${RUN}/run-outcome.json"
assert_no_grep "disk full" "${RUN}/run-outcome.json"
assert_grep "^--subject \[UNPUBLISHED\] \[Auto-Research\]" "${CASE_DIR}/email.log"

# =============================================================================
# 21. The pre-send review holds the first mail: the session fixes it and sends
#     once more; a session that stops without sending has its draft sent for it.
# =============================================================================
new_case review-pushback
set_issues <(issue_json 903 "Review pushback" "list:research-ideas")
run_researcher MOCK_REVIEW_PUSHBACK=true
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 903)
assert_eq "$(wc -l < "${CASE_DIR}/email.log.held" | tr -d ' ')" "1" "held once"
assert_eq "$(wc -l < "${CASE_DIR}/email.log" | tr -d ' ')" "1" "sent once"
assert_grep "Revised after the review" "${RUN}/email-draft.html"

new_case email-not-sent
set_issues <(issue_json 904 "Session stops before sending" "list:research-ideas")
run_researcher MOCK_EMAIL_NO_SEND=true
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
SESSION=$(sed -n 's/.*(session \([0-9a-f-]\{36\}\)).*/\1/p' "${CASE_DIR}/stdout.log" | head -1)
assert_grep "The email session stopped without sending" "${CASE_DIR}/stdout.log"
assert_grep "from=${SESSION} " "${CASE_DIR}/email.log"
# When the wrapper sends a writer's draft and the helper refuses it (exit 2: here
# a listed image that does not exist), that writer has failed and the next one
# writes it; with every model writer failing so, the report with no model goes.
new_case email-refused
set_issues <(issue_json 905 "Helper refuses the draft" "list:research-ideas")
run_researcher MOCK_EMAIL_NO_SEND=true MOCK_EMAIL_BAD_IMAGE=true
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 905)
assert_grep "error: email-images.txt: missing: figures/none.png is not a file in the run directory" "${CASE_DIR}/stdout.log"
assert_grep "WARN: the results email was not delivered by personal: send-results-email.sh refused to send it \(exit 2\)" \
    "${CASE_DIR}/stdout.log"
assert_grep "WARN: the results email was not delivered by arrow: send-results-email.sh refused to send it \(exit 2\)" \
    "${CASE_DIR}/stdout.log"
assert_eq "$(wc -l < "${CASE_DIR}/email.log" | tr -d ' ')" "1" "sent once"
assert_grep "from=unrouted" "${CASE_DIR}/email.log"
assert_grep "Written without a model" "${CASE_DIR}/email.log.last.html"
assert_grep "^undelivered: none$" "${RUN}/state.md"

# =============================================================================
# 22. Settings are checked before anything runs: a numeric setting that is not
#     an integer (it would switch the stale-run check off), or an unknown host
#     with no RESEARCHER_HOST_ALIAS (it would become "local"), exits 2.
# =============================================================================
new_case settings
run_researcher RESEARCHER_RESUME_MAX_AGE_DAYS=two-weeks -- "Ignored topic"
assert_eq "$RC" "2" "exit code (non-numeric setting)"
assert_grep "RESEARCHER_RESUME_MAX_AGE_DAYS must be a whole number \(0 or more, no leading zeros\), got 'two-weeks'" "${CASE_DIR}/stdout.log"
# A leading zero (bash arithmetic would read 08 as bad octal) or a negative
# value is refused the same way; so is 0 where at least 1 is needed (a poll
# interval of 0 would spin).
run_researcher RESEARCHER_TIMEOUT_HOURS=08 -- "Ignored topic"
assert_eq "$RC" "2" "exit code (leading zero)"
assert_grep "RESEARCHER_TIMEOUT_HOURS must be a whole number \(0 or more, no leading zeros\), got '08'" "${CASE_DIR}/stdout.log"
run_researcher RESEARCHER_RETRY_DELAY_SECONDS=-5 -- "Ignored topic"
assert_eq "$RC" "2" "exit code (negative)"
run_researcher RESEARCHER_REPO_VISIBILITY=secret -- "Ignored topic"
assert_eq "$RC" "2" "exit code (unknown repo visibility)"
assert_grep "RESEARCHER_REPO_VISIBILITY must be one of: private internal public; got 'secret'" "${CASE_DIR}/stdout.log"
run_researcher RESEARCHER_JOB_WAIT_POLL_SECONDS=0 -- "Ignored topic"
assert_eq "$RC" "2" "exit code (zero poll interval)"
assert_grep "RESEARCHER_JOB_WAIT_POLL_SECONDS must be a whole number of at least 1, got '0'" "${CASE_DIR}/stdout.log"
mkdir -p "${CASE_DIR}/bin"
printf '#!/usr/bin/env bash\necho some-laptop\n' > "${CASE_DIR}/bin/hostname"
chmod +x "${CASE_DIR}/bin/hostname"
run_researcher "PATH=${CASE_DIR}/bin:${MOCK_BIN}:${PATH}" RESEARCHER_HOST_ALIAS= -- "Ignored topic"
assert_eq "$RC" "2" "exit code (unknown host)"
assert_grep "host 'some-laptop' is not in RESEARCHER_HOST_ALIASES; set RESEARCHER_HOST_ALIAS" "${CASE_DIR}/stdout.log"
# A hostname that cannot be read is the same: set RESEARCHER_HOST_ALIAS.
printf '#!/usr/bin/env bash\necho "hostname: mock failure" >&2\nexit 1\n' > "${CASE_DIR}/bin/hostname"
run_researcher "PATH=${CASE_DIR}/bin:${MOCK_BIN}:${PATH}" RESEARCHER_HOST_ALIAS= -- "Ignored topic"
assert_eq "$RC" "2" "exit code (hostname failed)"
assert_grep "ERROR: could not read this machine's hostname \(hostname -s failed\); set RESEARCHER_HOST_ALIAS" "${CASE_DIR}/stdout.log"
assert_no_run_created
# A host in RESEARCHER_HOST_ALIASES gets its alias in the email's continuation steps.
printf '#!/usr/bin/env bash\necho some-laptop\n' > "${CASE_DIR}/bin/hostname"
run_researcher "PATH=${CASE_DIR}/bin:${MOCK_BIN}:${PATH}" RESEARCHER_HOST_ALIAS= \
    "RESEARCHER_HOST_ALIASES=other-host=other some-laptop=laptop-alias" RESEARCHER_SKIP_PUBLISH=true -- "Aliased host"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_grep "^- Run host SSH alias: laptop-alias$" "$(ls -d "$OUT"/*-aliased-host)/.email-prompt.txt"

# =============================================================================
# 22b. Deployment defaults come from config/researcher.env (RESEARCHER_CONFIG_FILE
#      names another file), read as data: a variable set in the environment
#      wins, ~/ is the home directory, nothing in a value runs, and a line that
#      is not RESEARCHER_KEY=value, or a key the runner needs that neither sets,
#      stops it (exit 2).
# =============================================================================
new_case config
CONFIG_FILE="${CASE_DIR}/researcher.env"
# shellcheck disable=SC2016 # The test checks that config treats a shell substitution as literal text.
printf '# a comment\n\nRESEARCHER_TASKS_REPO=file/tasks\nRESEARCHER_DEFAULT_KB_DIR=~/wiki\nRESEARCHER_EMAIL_TO=$(touch %s/ran)\n' \
    "$CASE_DIR" > "$CONFIG_FILE"
config_get() {
    set +e
    env "$@" bash "${REPO_DIR}/scripts/config.sh" RESEARCHER_TASKS_REPO RESEARCHER_DEFAULT_KB_DIR RESEARCHER_EMAIL_TO \
        > "${CASE_DIR}/config.out" 2>&1
    RC=$?
    set -e
}
config_get "RESEARCHER_CONFIG_FILE=${CONFIG_FILE}" HOME=/home/mock RESEARCHER_TASKS_REPO=
assert_eq "$RC" "0" "exit code (file values)"
assert_eq "$(cat "${CASE_DIR}/config.out")" "file/tasks
/home/mock/wiki
\$(touch ${CASE_DIR}/ran)" "file values"
[ ! -e "${CASE_DIR}/ran" ] || fail "a config value was run as a command"; ok
config_get "RESEARCHER_CONFIG_FILE=${CONFIG_FILE}" RESEARCHER_TASKS_REPO=env/tasks
assert_eq "$(head -1 "${CASE_DIR}/config.out")" "env/tasks" "the environment wins"
printf 'RESEARCHER_TASKS_REPO=file/tasks\n' > "$CONFIG_FILE"
config_get "RESEARCHER_CONFIG_FILE=${CONFIG_FILE}" RESEARCHER_DEFAULT_KB_DIR= RESEARCHER_EMAIL_TO=
assert_eq "$RC" "2" "exit code (a key neither sets)"
assert_grep "ERROR: RESEARCHER_DEFAULT_KB_DIR is not set: define it in ${CONFIG_FILE} or the environment" "${CASE_DIR}/config.out"
printf 'RESEARCHER_TASKS_REPO = file/tasks\n' > "$CONFIG_FILE"
config_get "RESEARCHER_CONFIG_FILE=${CONFIG_FILE}"
assert_eq "$RC" "2" "exit code (malformed line)"
assert_grep "ERROR: line 1 of ${CONFIG_FILE} is not RESEARCHER_KEY=value: RESEARCHER_TASKS_REPO = file/tasks" "${CASE_DIR}/config.out"
# The runner, and each helper script, stops on the same errors before doing anything.
run_researcher "RESEARCHER_CONFIG_FILE=${CONFIG_FILE}" -- "Ignored topic"
assert_eq "$RC" "2" "exit code (runner, malformed config)"
assert_grep "is not RESEARCHER_KEY=value" "${CASE_DIR}/stdout.log"
grep -v '^RESEARCHER_GITHUB_OWNER=' "${REPO_DIR}/config/researcher.env" > "$CONFIG_FILE"
run_researcher "RESEARCHER_CONFIG_FILE=${CONFIG_FILE}" -- "Ignored topic"
assert_eq "$RC" "2" "exit code (runner, missing key)"
assert_grep "ERROR: RESEARCHER_GITHUB_OWNER is not set: define it in ${CONFIG_FILE} or the environment" "${CASE_DIR}/stdout.log"
assert_no_run_created
grep -v '^RESEARCHER_EMAIL_TO=' "${REPO_DIR}/config/researcher.env" > "$CONFIG_FILE"
set +e
env "RESEARCHER_CONFIG_FILE=${CONFIG_FILE}" RESEARCHER_EMAIL_TO= RESEARCHER_AGENT_MAIL="${MOCK_BIN}/agent-mail" \
    "${REPO_DIR}/scripts/send-results-email.sh" "$CASE_DIR" > "${CASE_DIR}/helper.out" 2>&1
RC=$?
set -e
assert_eq "$RC" "2" "exit code (email helper, missing recipient)"
assert_grep "ERROR: RESEARCHER_EMAIL_TO is not set" "${CASE_DIR}/helper.out"
# create-followup-issue.sh and kb-init.sh exit 1, as on their other errors.
printf 'RESEARCHER_TASKS_REPO = file/tasks\n' > "$CONFIG_FILE"
printf 'Feedback.\n' > "${CASE_DIR}/feedback.txt"
set +e
env "PATH=${MOCK_BIN}:${PATH}" "RESEARCHER_CONFIG_FILE=${CONFIG_FILE}" MOCK_GH_LOG="${CASE_DIR}/gh.log" \
    "${REPO_DIR}/scripts/create-followup-issue.sh" --parent 1 --repo-url "" --run-id r --source claude \
    --feedback-file "${CASE_DIR}/feedback.txt" > "${CASE_DIR}/followup.out" 2>&1
RC=$?
set -e
assert_eq "$RC" "1" "exit code (create-followup-issue.sh, malformed config)"
assert_grep "is not RESEARCHER_KEY=value" "${CASE_DIR}/followup.out"
[ ! -s "${CASE_DIR}/gh.log" ] || fail "create-followup-issue.sh called gh"; ok
set +e
env "RESEARCHER_CONFIG_FILE=${CONFIG_FILE}" "${REPO_DIR}/scripts/kb-init.sh" "${CASE_DIR}/wiki" > "${CASE_DIR}/kb.out" 2>&1
RC=$?
set -e
assert_eq "$RC" "1" "exit code (kb-init.sh, malformed config)"
assert_grep "is not RESEARCHER_KEY=value" "${CASE_DIR}/kb.out"
[ ! -e "${CASE_DIR}/wiki" ] || fail "kb-init.sh wrote a wiki"; ok

# =============================================================================
# 22c. RESEARCHER_COMPUTE_PROFILE names a preset in config/compute-profiles/
#      (any case), or mats, or is the profile text itself, which has more than
#      one word: a single word that names no preset is a misspelt preset and
#      exits 2. New autonomous runs get the configured shared allowance for
#      experimental services. Interactive local runs and old, unfunded runs
#      keep a zero allowance; a custom profile retains its restrictions.
# =============================================================================
new_case presets
run_researcher RESEARCHER_COMPUTE_PROFILE=modal RESEARCHER_COMPUTE_BUDGET_USD=0 -- "Ignored topic"
assert_eq "$RC" "2" "exit code (cloud GPU with zero budget)"
assert_grep "ERROR: the modal compute profile is paid: set RESEARCHER_COMPUTE_BUDGET_USD" "${CASE_DIR}/stdout.log"
assert_no_run_created
run_researcher RESEARCHER_COMPUTE_PROFILE=lamda RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$RC" "2" "exit code (misspelt preset)"
assert_grep "ERROR: 'lamda' is not a compute-profile preset \(those in config/compute-profiles/ are: lambda local modal\); a profile written out as text has more than one word" \
    "${CASE_DIR}/stdout.log"
assert_no_run_created
# scripts/config.sh --compute-profile resolves a profile the same way, for the
# interactive workflow; both paid presets carry the one paid-compute text.
for preset in modal lambda; do
    set +e
    env RESEARCHER_COMPUTE_BUDGET_USD=25 "${REPO_DIR}/scripts/config.sh" --compute-profile "$preset" \
        > "${CASE_DIR}/${preset}.txt" 2>&1
    RC=$?
    set -e
    assert_eq "$RC" "0" "exit code (config.sh --compute-profile ${preset})"
    assert_grep "25 US dollars.*FAIL-on-affordability.*agents/experiment.md" "${CASE_DIR}/${preset}.txt"
    assert_no_grep "\{\{" "${CASE_DIR}/${preset}.txt"
done
assert_grep "cloud-watch resource key .*modal:arrow:<app-name>" "${CASE_DIR}/modal.txt"
set +e
env RESEARCHER_COMPUTE_BUDGET_USD= "${REPO_DIR}/scripts/config.sh" --compute-profile lambda > "${CASE_DIR}/nobudget.txt" 2>&1
RC=$?
set -e
assert_eq "$RC" "2" "exit code (config.sh, paid preset without a budget)"
assert_grep "the lambda compute profile is paid" "${CASE_DIR}/nobudget.txt"
env -u RESEARCHER_COMPUTE_BUDGET_USD "${REPO_DIR}/scripts/config.sh" --compute-profile local > "${CASE_DIR}/local-interactive.txt"
assert_grep '0 US dollars' "${CASE_DIR}/local-interactive.txt"
run_researcher RESEARCHER_COMPUTE_PROFILE=lambda RESEARCHER_COMPUTE_BUDGET_USD=12.50 -- "Ignored topic"
assert_eq "$RC" "2" "exit code (budget not in whole dollars)"
assert_grep "RESEARCHER_COMPUTE_BUDGET_USD must be a whole number of US dollars \(0 or more, no leading zeros\), got '12.50'" "${CASE_DIR}/stdout.log"
run_researcher RESEARCHER_COMPUTE_PROFILE=Lambda RESEARCHER_COMPUTE_BUDGET_USD=40 \
    RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Lambda preset"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(ls -d "$OUT"/*-lambda-preset)
assert_grep "compute profile: lambda;" "${CASE_DIR}/stdout.log"
assert_grep '^compute_profile: "Paid cloud GPUs on Lambda.*lambda:personal:<instance-name>.* 40 US dollars.*FAIL-on-affordability' "${RUN}/state.md"
assert_no_grep "\{\{" "${RUN}/state.md"
run_researcher "RESEARCHER_COMPUTE_PROFILE=Two CPU cores, no GPU" RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Literal profile"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_grep "compute profile: custom;" "${CASE_DIR}/stdout.log"
assert_grep '^compute_profile: "Two CPU cores, no GPU"$' "$(ls -d "$OUT"/*-literal-profile)/state.md"


# A new autonomous study on the desktop can use paid model calls without
# another approval. An explicit zero keeps other studies free.
new_case expense-allowance
run_researcher RESEARCHER_OWNER=test-owner MOCK_LIMIT_AT_STEP=1 -- "Model grading"
assert_eq "$RC" "3" "new study reached the first workflow step"
RUN=$(ls -d "$OUT"/*-model-grading)
assert_eq "$(jq -r .settings.RESEARCHER_COMPUTE_BUDGET_USD "$RUN/run-config.json")" "100" "default allowance"
assert_grep '^compute_profile: "Local NVIDIA RTX 3090.*100 US dollars' "$RUN/state.md"

# The saved rendered hardware profile participates in the scientific approval
# digest. An unchanged resume preserves its bytes even when the preset evolves.
OLD_PROFILE='Local device with its original private measurement configuration.'
jq --arg profile "$OLD_PROFILE" '.settings.RESEARCHER_COMPUTE_BUDGET_USD = null | .resolved.compute_profile = $profile' \
    "$RUN/run-config.json" > "$RUN/old-config.json"
mv "$RUN/old-config.json" "$RUN/run-config.json"
sed -i "s/^compute_profile:.*/compute_profile: \"$OLD_PROFILE\"/" "$RUN/state.md"
run_researcher "RESEARCHER_RUN_DIR=$RUN" MOCK_LIMIT_AT_STEP=2
assert_eq "$RC" "3" "resume with the historical unfunded allowance"
assert_eq "$(jq -r '.settings.RESEARCHER_COMPUTE_BUDGET_USD // "0"' "$RUN/run-config.json")" "0" "old null allowance"
assert_eq "$(field compute_profile "$RUN")" "$OLD_PROFILE" "unchanged bound profile"

run_researcher RESEARCHER_OWNER=test-owner "RESEARCHER_RUN_DIR=$RUN" RESEARCHER_COMPUTE_BUDGET_USD=25 MOCK_LIMIT_AT_STEP=3
assert_eq "$RC" "3" "owner can fund the active run"
assert_grep '^compute_profile: "Local NVIDIA RTX 3090.*25 US dollars' "$RUN/state.md"
assert_eq "$(jq -r '.changes[-1].setting' "$RUN/run-config.json")" "RESEARCHER_COMPUTE_BUDGET_USD" "record funded amendment"

new_case zero-allowance
run_researcher RESEARCHER_COMPUTE_BUDGET_USD=0 MOCK_LIMIT_AT_STEP=1 -- "Offline study"
assert_eq "$RC" "3" "new unfunded local study"
RUN=$(ls -d "$OUT"/*-offline-study)
assert_eq "$(jq -r .settings.RESEARCHER_COMPUTE_BUDGET_USD "$RUN/run-config.json")" "0" "explicit zero"
assert_grep '^compute_profile: "Local NVIDIA RTX 3090.*0 US dollars' "$RUN/state.md"

new_case legacy-allowance
write_run legacy-study 2 clarified
RUN="$OUT/legacy-study"
sed -i '2i compute_profile: "An existing study limited to a CPU."' "$RUN/state.md"
run_researcher "RESEARCHER_RUN_DIR=$RUN" MOCK_LIMIT_AT_STEP=3
assert_eq "$RC" "3" "resume a run predating saved settings"
assert_eq "$(jq -r '.settings.RESEARCHER_COMPUTE_BUDGET_USD // "0"' "$RUN/run-config.json")" "0" "historical allowance"
assert_eq "$(field compute_profile "$RUN")" "An existing study limited to a CPU." "preserved historical hardware"

# =============================================================================
# 22d. A run records the settings it starts with in run-config.json. A resumed
#      run takes each setting its launch does not give from there; one given
#      that differs stops it (exit 2, naming the setting) unless the resumer is
#      the run's owner or sets RESEARCHER_ALLOW_CONFIG_CHANGE=true, and an
#      accepted change is logged and listed in run-config.json. Each launch is
#      listed with its timeout and the plugin's commit.
# =============================================================================
new_case run-config
run_researcher RESEARCHER_COMPUTE_PROFILE=mats RESEARCHER_TIMEOUT_SECONDS=7200 RESEARCHER_SKIP_PUBLISH=true \
    RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=3 -- "Saved settings"
assert_eq "$RC" "3" "exit code (paused)"
RUN=$(ls -d "$OUT"/*-saved-settings)
RUN_CONFIG="${RUN}/run-config.json"
assert_eq "$(jq -r '.settings.RESEARCHER_COMPUTE_PROFILE' "$RUN_CONFIG")" "mats" "saved profile"
assert_eq "$(jq -r '.settings.RESEARCHER_KB_DIR' "$RUN_CONFIG")" "none" "saved knowledge base"
assert_eq "$(jq -r '.settings.RESEARCHER_MAX_EXPERIMENTS' "$RUN_CONFIG")" \
    "$("${REPO_DIR}/scripts/config.sh" RESEARCHER_MAX_EXPERIMENTS)" "a setting from the config file"
assert_eq "$(jq -r '.resolved.compute_profile_preset' "$RUN_CONFIG")" "mats" "resolved preset"
jq -e '(.resolved.compute_profile | startswith("MATS Slurm cluster")) and (.resolved.job_wait_cmd | contains("squeue"))' \
    "$RUN_CONFIG" > /dev/null || fail "run-config.json lacks the resolved profile and job-wait command"; ok
assert_eq "$(jq -r '.launches[0].timeout_seconds' "$RUN_CONFIG")" "7200" "launch timeout"
assert_eq "$(jq -r '.launches[0].plugin_commit' "$RUN_CONFIG")" "$(git -C "$REPO_DIR" rev-parse HEAD)" "plugin commit"
# Resumed with no profile given: still mats, though the configured default differs.
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=5 -- "Ignored topic"
assert_eq "$RC" "3" "exit code (paused again)"
assert_grep "compute profile: mats;" "${CASE_DIR}/stdout.log"
assert_grep '^compute_profile: "MATS Slurm cluster' "${RUN}/state.md"
assert_eq "$(jq '.launches | length' "$RUN_CONFIG")" "2" "launches"
# A different profile given by a resumer that is not the run's owner is refused...
run_researcher RESEARCHER_COMPUTE_PROFILE=local RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$RC" "2" "exit code (setting changed on resume)"
assert_grep "ERROR: the run's saved RESEARCHER_COMPUTE_PROFILE is 'mats', but this launch sets 'local'" "${CASE_DIR}/stdout.log"
assert_eq "$(jq '.launches | length' "$RUN_CONFIG")" "2" "no launch recorded"
# ...and accepted with RESEARCHER_ALLOW_CONFIG_CHANGE=true.
run_researcher RESEARCHER_COMPUTE_PROFILE=local RESEARCHER_ALLOW_CONFIG_CHANGE=true RESEARCHER_SKIP_PUBLISH=true \
    RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=7 -- "Ignored topic"
assert_eq "$RC" "3" "exit code (paused after the accepted change)"
assert_grep "Resuming with a changed RESEARCHER_COMPUTE_PROFILE \(accepted: RESEARCHER_ALLOW_CONFIG_CHANGE\)" "${CASE_DIR}/stdout.log"
assert_grep '^compute_profile: "Local NVIDIA' "${RUN}/state.md"
assert_eq "$(jq -c '.changes | map([.setting, .from, .to, .accepted_by])' "$RUN_CONFIG")" \
    '[["RESEARCHER_COMPUTE_PROFILE","mats","local","RESEARCHER_ALLOW_CONFIG_CHANGE"]]' "recorded change"
assert_eq "$(jq -r '.settings.RESEARCHER_COMPUTE_PROFILE' "$RUN_CONFIG")" "local" "saved profile after the change"
# A run-config.json that cannot be read stops the resume (exit 1); the run is
# not resumed with other settings.
printf '{"settings": ' > "$RUN_CONFIG"
: > "${CASE_DIR}/steps.log"
run_researcher RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true -- "Ignored topic"
assert_eq "$RC" "1" "exit code (unreadable run-config.json)"
assert_grep "ERROR: could not read the saved settings of ${RUN}" "${CASE_DIR}/stdout.log"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "a step ran"; ok
# The run's owner may change a setting (agent-spare raises a run's budget in its profile text).
new_case run-config-owner
run_researcher RESEARCHER_OWNER=agent-spare RESEARCHER_NO_RESUME=true "RESEARCHER_COMPUTE_PROFILE=Spare run, 20 dollars" \
    RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=3 -- "Owned settings"
assert_eq "$RC" "3" "exit code (paused)"
RUN=$(ls -d "$OUT"/*-owned-settings)
run_researcher "RESEARCHER_RUN_DIR=${RUN}" "RESEARCHER_COMPUTE_PROFILE=Spare run, 40 dollars" \
    RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=5 -- "Ignored topic"
assert_eq "$RC" "2" "exit code (pinned, but not the owner)"
assert_grep "saved RESEARCHER_COMPUTE_PROFILE is 'Spare run, 20 dollars'" "${CASE_DIR}/stdout.log"
run_researcher RESEARCHER_OWNER=agent-spare "RESEARCHER_RUN_DIR=${RUN}" "RESEARCHER_COMPUTE_PROFILE=Spare run, 40 dollars" \
    RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=5 -- "Ignored topic"
assert_eq "$RC" "3" "exit code (the owner's change accepted)"
assert_grep "Resuming with a changed RESEARCHER_COMPUTE_PROFILE \(accepted: the run's owner, agent-spare\)" "${CASE_DIR}/stdout.log"
assert_grep '^compute_profile: "Spare run, 40 dollars"$' "${RUN}/state.md"
# The Claude login is a run setting: a resume stays on it without naming it, its
# model still replacing the configured one (RESEARCHER_CLAUDE_MODEL= leaves that
# to the configuration file), and a resume that names another login is refused.
new_case run-config-login
GEMINI_DIR="${TEST_ROOT}/logins/gemini"
run_researcher RESEARCHER_CLAUDE_LOGIN=gemini RESEARCHER_CLAUDE_MODEL= RESEARCHER_SKIP_PUBLISH=true \
    RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=3 -- "Login settings"
assert_eq "$RC" "3" "exit code (paused)"
RUN=$(ls -d "$OUT"/*-login-settings)
assert_eq "$(jq -r '.settings.RESEARCHER_CLAUDE_LOGIN' "${RUN}/run-config.json")" "gemini" "saved login"
assert_eq "$(field agent_login "$RUN")" "gemini" "agent_login"
assert_eq "$(field agent_model "$RUN")" "$MOCK_LOGIN_MODEL" "agent_model"
: > "${CASE_DIR}/claude-calls.log"
run_researcher RESEARCHER_CLAUDE_MODEL= RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=5 \
    -- "Ignored topic"
assert_eq "$RC" "3" "exit code (resumed, paused again)"
assert_grep "Resuming in-progress run: ${RUN}" "${CASE_DIR}/stdout.log"
assert_grep "model: ${MOCK_LOGIN_MODEL} \(login gemini\);" "${CASE_DIR}/stdout.log"
assert_eq "$(wc -l < "${CASE_DIR}/claude-calls.log" | tr -d ' ')" "3" "steps 3 to 5 ran"
assert_eq "$(grep -cF -- "--settings ${TEST_ROOT}/logins/gemini-settings.json --model ${MOCK_LOGIN_MODEL} --allowedTools " \
    "${CASE_DIR}/claude-calls.log")" "3" "the resumed steps have the login's options"
assert_eq "$(grep -c "^${GEMINI_DIR} " "${CASE_DIR}/claude-calls.log")" "3" "the resumed steps run on the login's config dir"
run_researcher RESEARCHER_CLAUDE_LOGIN=arrow RESEARCHER_CLAUDE_MODEL= RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true \
    -- "Ignored topic"
assert_eq "$RC" "2" "exit code (another login on resume)"
assert_grep "ERROR: the run's saved RESEARCHER_CLAUDE_LOGIN is 'gemini', but this launch sets 'arrow'" "${CASE_DIR}/stdout.log"
# A resume that switches the run to Codex (RESEARCHER_ALLOW_BACKEND_SWITCH=true)
# drops the saved login with the switch's leave and records both changes. Step
# 5 then runs on Codex (the mock claude stands in for its CLI) and pauses.
: > "${CASE_DIR}/claude-calls.log"
run_researcher RESEARCHER_BACKEND=codex RESEARCHER_ALLOW_BACKEND_SWITCH=true "RESEARCHER_CODEX_BIN=${MOCK_BIN}/claude" \
    RESEARCHER_CLAUDE_MODEL= RESEARCHER_SKIP_PUBLISH=true RESEARCHER_SKIP_EMAIL=true MOCK_LIMIT_AT_STEP=5 -- "Ignored topic"
assert_eq "$RC" "3" "exit code (switched to Codex, paused)"
assert_grep "Resuming on Codex, which runs on no Claude login: the run's RESEARCHER_CLAUDE_LOGIN \(gemini\) is dropped \(accepted with the switch of backend: RESEARCHER_ALLOW_BACKEND_SWITCH\)" \
    "${CASE_DIR}/stdout.log"
assert_grep "Agent backend: codex; model: [^ ]+; compute profile" "${CASE_DIR}/stdout.log"
assert_eq "$(jq -c '.changes | map([.setting, .from, .to, .accepted_by])' "${RUN}/run-config.json")" \
    '[["RESEARCHER_BACKEND","claude","codex","RESEARCHER_ALLOW_BACKEND_SWITCH"],["RESEARCHER_CLAUDE_LOGIN","gemini",null,"RESEARCHER_ALLOW_BACKEND_SWITCH"]]' \
    "recorded changes"
assert_eq "$(jq -c '[.settings.RESEARCHER_BACKEND, .settings.RESEARCHER_CLAUDE_LOGIN, .resolved.claude_login]' \
    "${RUN}/run-config.json")" '["codex",null,null]' "saved backend and login after the switch"
assert_eq "$(field agent_backend "$RUN")" "codex" "agent_backend"
assert_eq "$(field agent_login "$RUN")" "none" "agent_login"
assert_eq "$(wc -l < "${CASE_DIR}/claude-calls.log" | tr -d ' ')" "1" "one step ran"
assert_grep "^- --search .* exec " "${CASE_DIR}/claude-calls.log"
assert_no_grep "--settings" "${CASE_DIR}/claude-calls.log"

# =============================================================================
# 23. A check that cannot run is an error, not a pass: the re-read of an issue
#     before claiming it, nvidia-smi, df, and the read of a candidate repo.
# =============================================================================
new_case claim-reread-fails
set_issues <(issue_json 1001 "Claim reread" "list:research-ideas")
run_researcher MOCK_GH_ISSUE_VIEW_FAIL=true
assert_eq "$RC" "1" "exit code"
assert_grep "HTTP 502: mock issue outage" "${CASE_DIR}/stdout.log"
assert_grep "ERROR: issue #1001 could not be re-read before claiming it" "${CASE_DIR}/stdout.log"
assert_no_grep "^issue edit" "${CASE_DIR}/gh.log"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "a step ran"; ok

new_case gpu-check-fails
mkdir -p "${CASE_DIR}/bin"
cat > "${CASE_DIR}/bin/nvidia-smi" <<'MOCK_SMI'
#!/usr/bin/env bash
case "${MOCK_SMI:-}" in
    fail) echo "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver." >&2; exit 9 ;;
    na) echo "4242, [N/A]" ;;
esac
MOCK_SMI
chmod +x "${CASE_DIR}/bin/nvidia-smi"
run_researcher "PATH=${CASE_DIR}/bin:${MOCK_BIN}:${PATH}" RESEARCHER_SKIP_GPU_CHECK=false MOCK_SMI=fail -- "Ignored topic"
assert_eq "$RC" "1" "exit code (nvidia-smi failed)"
assert_grep "couldn't communicate with the NVIDIA driver" "${CASE_DIR}/stdout.log"
assert_grep "ERROR: nvidia-smi failed" "${CASE_DIR}/stdout.log"
run_researcher "PATH=${CASE_DIR}/bin:${MOCK_BIN}:${PATH}" RESEARCHER_SKIP_GPU_CHECK=false MOCK_SMI=na -- "Ignored topic"
assert_eq "$RC" "1" "exit code (unreadable memory)"
assert_grep "ERROR: nvidia-smi reported GPU memory use '\[N/A\]'" "${CASE_DIR}/stdout.log"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "a step ran"; ok

new_case df-fails
mkdir -p "${CASE_DIR}/bin"
printf '#!/usr/bin/env bash\necho "df: mock failure" >&2\nexit 1\n' > "${CASE_DIR}/bin/df"
chmod +x "${CASE_DIR}/bin/df"
set_issues <(issue_json 1002 "Disk space unknown" "list:research-ideas")
run_researcher "PATH=${CASE_DIR}/bin:${MOCK_BIN}:${PATH}"
assert_eq "$RC" "4" "exit code"
RUN=$(run_dir_for_issue 1002)
jq -e '.reasons | any(test("could not measure the free space"))' "${RUN}/run-outcome.json" > /dev/null || fail "df reason missing"; ok
assert_no_grep "^repo create" "${CASE_DIR}/gh.log"

new_case repo-view-fails
set_issues <(issue_json 1003 "Repo unreadable" "list:research-ideas")
run_researcher MOCK_GH_REPO_VIEW_FAIL=true
assert_eq "$RC" "4" "exit code"
RUN=$(run_dir_for_issue 1003)
jq -e '.reasons | any(test("HTTP 502: mock repo outage"))' "${RUN}/run-outcome.json" > /dev/null || fail "gh's reason missing"; ok
assert_no_grep "^repo create" "${CASE_DIR}/gh.log"
# A notice gh prints on stderr does not change its answer: an empty private
# repo with the run's name is still empty, so it is reused.
new_case repo-view-notice
git init -q --bare "${REMOTES}/tbuckworth/research-notice-topic.git"
echo private > "${REMOTES}/tbuckworth/research-notice-topic.git/mock-visibility"
set_issues <(issue_json 1004 "Notice topic" "list:research-ideas")
run_researcher MOCK_GH_NOTICE=true
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 1004)
assert_eq "$(cat "${RUN}/.publish_repo")" "research-notice-topic" "the empty repo was reused"

# =============================================================================
# 24. A deliverable that fails (the email, the issue comment, the issue labels)
#     is logged, the others are still attempted, and the run exits 5.
# =============================================================================
new_case deliverables-fail
set_issues <(issue_json 1101 "Deliverables fail" "list:research-ideas")
# With no usable TMPDIR, the email helper, the issue comment and the secret
# scan cannot make their temporary files.
run_researcher "TMPDIR=${CASE_DIR}/no-such-dir"
assert_eq "$RC" "5" "exit code"
RUN=$(run_dir_for_issue 1101)
assert_eq "$(field final_outcome "$RUN")" "complete" "final_outcome"
assert_grep "WARN: secret scan skipped: could not create a temporary file for its report" "${CASE_DIR}/stdout.log"
assert_grep "WARN: the results email was not delivered by personal: the writer failed \(exit 1" "${CASE_DIR}/stdout.log"
assert_grep "ERROR: nothing was sent to self@example.test about this run" "${CASE_DIR}/stdout.log"
assert_grep "ERROR: could not create a temporary file for the issue comment" "${CASE_DIR}/stdout.log"
[ -z "$(ls -A "${CASE_DIR}/comments")" ] || fail "a comment was posted"; ok
assert_grep "issue edit 1101 --repo tbuckworth/tasks --add-label status:claude-processed" "${CASE_DIR}/gh.log"
assert_grep "Updated issue #1101" "${CASE_DIR}/stdout.log"
assert_grep "ERROR: not delivered in full: email, issue comment\.$" "${CASE_DIR}/stdout.log"
assert_grep "^undelivered: email, issue comment$" "${RUN}/state.md"

new_case labels-fail
set_issues <(issue_json 1102 "Labels fail" "list:research-ideas")
run_researcher MOCK_GH_COMMENT_FAIL=true MOCK_GH_EDIT_FAIL_LABEL=status:claude-processed
assert_eq "$RC" "5" "exit code"
assert_grep "HTTP 502: mock comment outage" "${CASE_DIR}/stdout.log"
assert_grep "ERROR: could not comment on issue #1102" "${CASE_DIR}/stdout.log"
assert_grep "issue edit 1102 --repo tbuckworth/tasks --remove-label status:claude-researching" "${CASE_DIR}/gh.log"
assert_grep "issue edit 1102 --repo tbuckworth/tasks --add-label status:claude-processed" "${CASE_DIR}/gh.log"
assert_grep "HTTP 502: mock edit outage" "${CASE_DIR}/stdout.log"
assert_no_grep "Updated issue #1102" "${CASE_DIR}/stdout.log"
assert_grep "ERROR: not delivered in full: issue comment, issue labels\.$" "${CASE_DIR}/stdout.log"

# A machine without gitleaks publishes, and says the secret scan was skipped.
new_case no-gitleaks
mkdir -p "${CASE_DIR}/bin" "${CASE_DIR}/home"
for tool in "${MOCK_BIN}"/*; do
    [ "$(basename "$tool")" = gitleaks ] || ln -s "$tool" "${CASE_DIR}/bin/"
done
SYSTEM_PATH=$(printf '%s\n' "$PATH" | tr ':' '\n' | grep -vxF -e "${HOME}/.local/bin" -e "$MOCK_BIN" | paste -sd: -)
if env PATH="${CASE_DIR}/bin:${SYSTEM_PATH}" bash -c 'command -v gitleaks' > /dev/null; then
    fail "gitleaks is installed outside ~/.local/bin; this case needs a PATH without it"
fi; ok
set_issues <(issue_json 1103 "No secret scanner" "list:research-ideas")
run_researcher "PATH=${CASE_DIR}/bin:${SYSTEM_PATH}" "HOME=${CASE_DIR}/home"
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
assert_grep "WARN: secret scan skipped: gitleaks is not installed" "${CASE_DIR}/stdout.log"

# =============================================================================
# 25. The email helper sends nothing while run-outcome.json cannot be read or
#     email-images.txt has a bad line: it exits 2, and the session fixes them.
# =============================================================================
new_case email-helper
HELPER_RUN="${CASE_DIR}/run"
mkdir -p "${HELPER_RUN}/figures"
printf '<html><body><img src="cid:main"></body></html>\n' > "${HELPER_RUN}/email-draft.html"
printf '[Auto-Research] Helper test\n' > "${HELPER_RUN}/email-subject.txt"
printf 'PNG' > "${HELPER_RUN}/figures/main.png"
send_helper() {
    set +e
    env PATH="${MOCK_BIN}:${PATH}" TMPDIR="${CASE_DIR}/tmp" MOCK_EMAIL_LOG="${CASE_DIR}/email.log" \
        RESEARCHER_AGENT_MAIL="${MOCK_BIN}/agent-mail" RESEARCHER_EMAIL_TO=self@example.test \
        CLAUDE_CODE_SESSION_ID=helper-session \
        "${REPO_DIR}/scripts/send-results-email.sh" "$HELPER_RUN" > "${CASE_DIR}/helper.log" 2>&1
    RC=$?
    set -e
}
printf '{"outcome": "unpub' > "${HELPER_RUN}/run-outcome.json"
send_helper
assert_eq "$RC" "2" "exit code (unreadable run-outcome.json)"
assert_grep "run-outcome.json could not be read" "${CASE_DIR}/helper.log"
[ ! -s "${CASE_DIR}/email.log" ] || fail "an email was sent"; ok
printf '{"outcome": "unpublished", "success": false}\n' > "${HELPER_RUN}/run-outcome.json"
printf 'main=figures/main.png\nmissing=figures/none.png\n' > "${HELPER_RUN}/email-images.txt"
send_helper
assert_eq "$RC" "2" "exit code (bad email-images.txt)"
assert_grep "missing: figures/none.png is not a file in the run directory" "${CASE_DIR}/helper.log"
[ ! -s "${CASE_DIR}/email.log" ] || fail "an email was sent"; ok
printf 'main=figures/main.png\n' > "${HELPER_RUN}/email-images.txt"
send_helper
assert_eq "$RC" "0" "exit code (fixed)"
assert_grep "^--subject \[UNPUBLISHED\] \[Auto-Research\] Helper test \| from=helper-session \| images=main.png " "${CASE_DIR}/email.log"

# =============================================================================
# 26. A follow-up runs only with its prior run's artifacts. A prior repo that
#     cannot be cloned stops it, and its label is released for a later retry; a
#     follow-up that names no repo copies them from the prior run's directory
#     here; one with neither stops too.
# =============================================================================
no_run_dirs() {
    local entry
    entry=$(find "$OUT" -mindepth 1 -maxdepth 1 ! -name logs ! -name .tmp -print -quit)
    [ -z "$entry" ] || fail "unexpected run output: $entry"
    [ -z "$(ls -A "${OUT}/.tmp" 2>/dev/null)" ] || fail "a prior clone was left"
    ok
}
new_case followup-clone-fails
MISSING_BODY=$'Try again.\n\n---\nParent: #396 | Repo: https://github.com/tbuckworth/research-missing | Run: missing-run'
set_issues <(issue_json 403 "[Follow-up] Try again" "list:research-ideas,type:follow-up" "$MISSING_BODY")
run_researcher
assert_eq "$RC" "1" "exit code"
assert_grep "ERROR: could not clone https://github.com/tbuckworth/research-missing" "${CASE_DIR}/stdout.log"
assert_grep "issue edit 403 --repo tbuckworth/tasks --remove-label status:claude-researching" "${CASE_DIR}/gh.log"
assert_grep "Released issue #403" "${CASE_DIR}/stdout.log"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "a step ran"; ok
no_run_dirs

new_case followup-local-prior
write_run 2026-01-25-local-prior 11 complete autonomous 395
printf '## Salad\n' > "${OUT}/2026-01-25-local-prior/method-spec.md"
mkdir -p "${OUT}/2026-01-25-local-prior/experiments/exp-001"
printf '## Verdict: PASS\n' > "${OUT}/2026-01-25-local-prior/experiments/exp-001/results.md"
LOCAL_BODY=$'Use the held-out split.\n\n---\nParent: #395 | Repo:  | Run: 2026-01-25-local-prior'
set_issues <(issue_json 404 "[Follow-up] Use the held-out split" "list:research-ideas,type:follow-up" "$LOCAL_BODY")
run_researcher
[ "$RC" = 0 ] || { cat "${CASE_DIR}/stdout.log"; fail "exit $RC"; }
RUN=$(run_dir_for_issue 404)
case "$RUN" in *-followup-use-the-held-out-split) ok ;; *) fail "not a follow-up run directory: ${RUN}" ;; esac
for path in state.md method-spec.md experiments/exp-001/results.md; do
    [ -f "${RUN}/prior/${path}" ] || fail "prior ${path} not copied from the local run"
    ok
done
assert_eq "$(field is_followup "$RUN")" "true" "is_followup"
assert_eq "$(field prior_run_id "$RUN")" "2026-01-25-local-prior" "prior_run_id"
assert_eq "$(field parent_issue "$RUN")" "395" "parent_issue"
assert_grep "Use the held-out split" "${RUN}/followup-context.md"
# Published as a repo of its own, without prior/.
assert_eq "$(cat "${RUN}/.repo_url")" "https://github.com/tbuckworth/research-use-the-held-out-split" ".repo_url"
if git --git-dir="${REMOTES}/tbuckworth/research-use-the-held-out-split.git" ls-tree -r --name-only main | grep -q '^prior/'; then
    fail "prior/ was published"
fi; ok
assert_grep "^Follow-up #404 finished" "$(ls "${CASE_DIR}"/comments/395-*.md)"
# Its comment links a repo of its own, not a branch of another.
assert_grep "^\| Repo \| https://github.com/tbuckworth/research-use-the-held-out-split/tree/main \(private\) \|" \
    "$(ls "${CASE_DIR}"/comments/404-*.md)"

new_case followup-no-prior
NONE_BODY=$'Start over.\n\n---\nParent: #394 | Repo:  | Run: never-ran-here'
set_issues <(issue_json 405 "[Follow-up] Start over" "list:research-ideas,type:follow-up" "$NONE_BODY")
run_researcher
assert_eq "$RC" "1" "exit code"
assert_grep "ERROR: follow-up #405 names no prior repo, and its prior run 'never-ran-here' has no directory" "${CASE_DIR}/stdout.log"
assert_grep "issue edit 405 --repo tbuckworth/tasks --remove-label status:claude-researching" "${CASE_DIR}/gh.log"
[ ! -s "${CASE_DIR}/steps.log" ] || fail "a step ran"; ok
no_run_dirs

# A copy that fails partway (here an artifact it cannot read) stops it the same
# way, and the half-made run directory is removed.
new_case followup-copy-fails
write_run 2026-01-28-unreadable-prior 11 complete autonomous 393
printf '## Salad\n' > "${OUT}/2026-01-28-unreadable-prior/method-spec.md"
printf 'secret\n' > "${OUT}/2026-01-28-unreadable-prior/briefing.md"
chmod 000 "${OUT}/2026-01-28-unreadable-prior/briefing.md"
COPY_BODY=$'Retry it.\n\n---\nParent: #393 | Repo:  | Run: 2026-01-28-unreadable-prior'
set_issues <(issue_json 406 "[Follow-up] Retry it" "list:research-ideas,type:follow-up" "$COPY_BODY")
run_researcher
chmod 600 "${OUT}/2026-01-28-unreadable-prior/briefing.md"
assert_eq "$RC" "1" "exit code"
assert_grep "ERROR: could not copy the prior run's artifacts" "${CASE_DIR}/stdout.log"
assert_grep "issue edit 406 --repo tbuckworth/tasks --remove-label status:claude-researching" "${CASE_DIR}/gh.log"
[ -z "$(ls -d "$OUT"/*-followup-retry-it 2>/dev/null)" ] || fail "the partial run directory was left: $(ls "$OUT")"; ok

# =============================================================================
# 27. A run that ends without next-steps.md (it failed before Step 11, which
#     writes it) gets one from a short session before publishing, so the repo
#     holds the file the issue comment links (the email writer used to write
#     it after the push). A session that fails leaves no next-steps.md, the log
#     says why, and the outcome lists the file as missing.
# =============================================================================
new_case next-steps-session
set_issues <(issue_json 501 "Stops before the report" "list:research-ideas")
run_researcher MOCK_INCOMPLETE_AT_STEP=10
assert_eq "$RC" "4" "exit code (partial)"
RUN=$(run_dir_for_issue 501)
SLUG="research-stops-before-the-report"
assert_eq "$(field status "$RUN")" "failed" "status"
assert_grep "No next-steps.md after the workflow \(status failed\); writing it with claude mock-claude" "${CASE_DIR}/stdout.log"
assert_grep "Wrote ${RUN}/next-steps.md\." "${CASE_DIR}/stdout.log"
git --git-dir="${REMOTES}/tbuckworth/${SLUG}.git" cat-file -e main:next-steps.md || fail "next-steps.md was not published"; ok
COMMENT=$(ls "${CASE_DIR}"/comments/501-*.md)
assert_grep "https://github.com/tbuckworth/${SLUG}/blob/main/next-steps.md" "$COMMENT"
assert_grep "1\. Resume the run after fixing the failed step" "$COMMENT"
assert_no_grep "next-steps.md is missing" "${RUN}/run-outcome.json"

new_case next-steps-session-fails
set_issues <(issue_json 502 "Next steps cannot be written" "list:research-ideas")
run_researcher MOCK_INCOMPLETE_AT_STEP=10 MOCK_NEXT_STEPS_FAIL=true
assert_eq "$RC" "3" "empirical findings held without a reviewable draft"
RUN=$(run_dir_for_issue 502)
assert_grep "ERROR: the next-steps session failed" "${CASE_DIR}/stdout.log"
[ ! -e "${RUN}/next-steps.md" ] || fail "the failed session's next-steps.md was kept"; ok
assert_eq "$(field status "$RUN")" release_pending "run remains resumable"
assert_no_grep '^repo create' "${CASE_DIR}/gh.log"
[ ! -s "${CASE_DIR}/email.log" ] || fail "unreviewed findings were mailed"; ok
run_researcher
assert_eq "$RC" "4" "release a reviewed partial result on resume"
jq -e '.outcome == "partial" and .next_steps' "${RUN}/run-outcome.json" > /dev/null || fail "partial result lost"; ok

echo "Researcher lifecycle tests passed (${PASSES} assertions)."
