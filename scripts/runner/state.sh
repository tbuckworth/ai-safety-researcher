# shellcheck shell=bash
# Reading and writing the run's state.md frontmatter.
# Sourced by scripts/researcher-cron.sh; the functions use its globals.

# state_field FILE KEY: the value of a frontmatter field of a state.md, or nothing
# when the field is absent. researcher_lib.py's read_frontmatter is the one
# parser, so a value a model quoted or commented reads the same everywhere.
# A missing FILE is an error.
state_field() {
    python3 "$LIB" state-field "$1" "$2"
}

get_current_step() {
    state_field "${RUN_DIR}/state.md" current_step
}

get_status() {
    state_field "${RUN_DIR}/state.md" status
}

yaml_quote() {
    local value="$1"
    value=${value//\\/\\\\}
    value=${value//\"/\\\"}
    printf '"%s"' "$value"
}

upsert_frontmatter_field() {
    local key="$1"
    local value="$2"
    local state_file="${RUN_DIR}/state.md"
    local temp_file="${state_file}.runtime.tmp"

    # Key and value go in through the environment: `awk -v` would turn the
    # backslash escapes yaml_quote writes back into raw quotes and backslashes.
    if ! FIELD_KEY="$key" FIELD_VALUE="$value" awk '
        BEGIN {
            key = ENVIRON["FIELD_KEY"]
            value = ENVIRON["FIELD_VALUE"]
            delimiter_count = 0
            wrote_field = 0
        }
        /^[[:space:]]*---[[:space:]]*$/ {
            delimiter_count++
            if (delimiter_count == 2 && !wrote_field) {
                print key ": " value
                wrote_field = 1
            }
            print
            next
        }
        delimiter_count == 1 && index($0, key ":") == 1 {
            print key ": " value
            wrote_field = 1
            next
        }
        {
            print
        }
        END {
            if (delimiter_count < 2 || !wrote_field) {
                exit 65
            }
        }
    ' "$state_file" > "$temp_file"; then
        rm -f "$temp_file"
        return 1
    fi
    mv "$temp_file" "$state_file"
}

# The frontmatter fields the wrapper owns, one "key<TAB>value" line each, the
# value as it is written to YAML. A run is created with them and they are
# restored after every step, so resuming, publishing and the compute limits never
# depend on a model keeping them. Free text goes through yaml_quote; ids, numbers,
# booleans and the owner (RESEARCHER_OWNER is checked to be one plain word) are
# written bare. On a resume, researcher-cron.sh reads the run's own values (issue,
# follow-up fields, owner) back into the globals used here, and the backend,
# model, Claude login, compute profile and knowledge base come from the run's
# saved settings (restore_run_settings), not from the resuming environment;
# change the two together.
runtime_fields() {
    printf '%s\t%s\n' \
        run_id "$(basename "$RUN_DIR")" \
        mode autonomous \
        agent_backend "$BACKEND" \
        agent_model "$(yaml_quote "$MODEL")" \
        issue_number "${ISSUE_NUMBER:-none}" \
        compute_profile "$(yaml_quote "$COMPUTE_PROFILE")" \
        knowledge_base "$(yaml_quote "${KB_DIR:-none}")"
    if [ -n "${AMENDMENT_ID:-}" ]; then
        printf 'amendment_id\t%s\n' "$(yaml_quote "$AMENDMENT_ID")"
    fi
    # This launch's deadline and report start (researcher-cron.sh sets them when its
    # step loop starts), which the steps read for their time budget.
    if [ -n "${DEADLINE_TEXT:-}" ]; then
        printf 'deadline\t%s\nreport_start\t%s\n' "$(yaml_quote "$DEADLINE_TEXT")" "$(yaml_quote "$REPORT_START_TEXT")"
    fi
    # The login's name is checked to be one plain word (use_claude_login); a
    # run without one has no agent_login, or none once a switch to Codex
    # dropped it (codex_without_claude_login).
    if [ -n "${CLAUDE_LOGIN:-}" ]; then
        printf 'agent_login\t%s\n' "$CLAUDE_LOGIN"
    elif [ -n "$(state_field "${RUN_DIR}/state.md" agent_login)" ]; then
        printf 'agent_login\tnone\n'
    fi
    if [ -n "${RUN_DIR_OWNER:-}" ]; then
        printf 'owner\t%s\n' "$RUN_DIR_OWNER"
    fi
    if is_followup_run; then
        followup_fields
    fi
}

# A follow-up run's own fields, in the same form; followup-context.md has them too.
followup_fields() {
    printf '%s\t%s\n' \
        is_followup true \
        parent_issue "${PARENT_ISSUE:-none}" \
        prior_repo "$(yaml_quote "$PRIOR_REPO_URL")" \
        prior_run_id "$(yaml_quote "$PRIOR_RUN_ID")" \
        followup_key "${FOLLOWUP_KEY:-none}"
}

ensure_runtime_state() {
    local key value fields
    fields=$(runtime_fields)
    while IFS=$'\t' read -r key value; do
        upsert_frontmatter_field "$key" "$value" || return 1
    done <<< "$fields"
}

write_new_state() {
    # A fresh state.md for a new run: the topic title ($1), the starting step and
    # status, the wrapper-owned fields, and $2 as its body.
    printf -- '---\n---\n\n%s\n' "$2" > "${RUN_DIR}/state.md"
    upsert_frontmatter_field topic "$(yaml_quote "$1")" \
        && upsert_frontmatter_field current_step 0 \
        && upsert_frontmatter_field status initialized \
        && ensure_runtime_state \
        && upsert_frontmatter_field clarifications '[]' \
        && upsert_frontmatter_field decisions '[]'
}

set_state_field() {
    # set_state_field KEY VALUE: writes the frontmatter field KEY (VALUE as it
    # goes into YAML), or stops the run with exit 1: resuming depends on what
    # the wrapper records, so a run that cannot record it must not go on.
    if ! upsert_frontmatter_field "$1" "$2"; then
        log "ERROR: could not write ${1}: ${2} to ${RUN_DIR}/state.md (its frontmatter is missing or unclosed, or the disk is full). Stopping."
        exit 1
    fi
}

set_status() {
    set_state_field status "$1"
}
