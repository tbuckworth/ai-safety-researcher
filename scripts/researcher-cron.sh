#!/usr/bin/env bash
# researcher-cron.sh: Autonomous research runner
#
# Picks a research idea from GitHub Issues (or takes one as argument),
# runs the 11-step research workflow via per-step Claude or Codex sessions,
# creates a GitHub repo with artifacts, and emails results.
#
# Usage:
#   researcher-cron.sh [topic]                         # Claude (default)
#   RESEARCHER_BACKEND=codex researcher-cron.sh topic # Codex
#   researcher-cron.sh                                 # Pick from GitHub Issues
#
# Launcher: agent-board's agent-spare (the agent-spare.timer systemd user timer)
# starts this script for one issue in its own systemd unit, and its output goes to
# ~/.local/state/agent-board/spare/run.log; step logs stay in LOG_DIR (below).
# It also runs by hand or from cron, e.g.
#   0 2 * * * /path/to/researcher/scripts/researcher-cron.sh >> /path/to/researcher/logs/cron.log 2>&1
#
# Deployment defaults (storage, GitHub owner and queue, recipient, models, ...)
# come from config/researcher.env, read by scripts/config.sh; a variable set in
# the environment wins.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"

# Keep this checkout consistent while steps load prompts and helpers from it.
# The desktop updater takes the exclusive lock before fast-forwarding main.
if [[ "$OSTYPE" == linux* ]]; then
    exec {CHECKOUT_LOCK}<"$REPO_DIR"
    if ! flock --nonblock --shared "$CHECKOUT_LOCK"; then
        echo "Researcher checkout is being updated; retry this launch." >&2
        exit 3
    fi
fi

# shellcheck source=config.sh
source "${SCRIPT_DIR}/config.sh"
add_local_bin_to_path
load_config || exit 2
require_config RESEARCHER_STORAGE_ROOT RESEARCHER_GITHUB_OWNER RESEARCHER_TASKS_REPO \
    RESEARCHER_DEFAULT_KB_DIR RESEARCHER_BACKEND RESEARCHER_CLAUDE_BIN RESEARCHER_CODEX_BIN \
    RESEARCHER_CLAUDE_MODEL RESEARCHER_CODEX_MODEL RESEARCHER_CODEX_REASONING \
    RESEARCHER_CODEX_FAST_MODEL RESEARCHER_CODEX_FAST_REASONING RESEARCHER_CODEX_SANDBOX \
    RESEARCHER_CODEX_APPROVAL_POLICY RESEARCHER_CODEX_IGNORE_USER_CONFIG RESEARCHER_CODEX_MAX_SUBAGENTS \
    RESEARCHER_COMPUTE_PROFILE RESEARCHER_CODE_SEARCH_DIR RESEARCHER_MAX_EXPERIMENTS \
    RESEARCHER_EXPERIMENT_MINUTES RESEARCHER_MAX_FILE_MB RESEARCHER_MAX_AUDIT_ROUNDS \
    RESEARCHER_MAX_REVIEW_ROUNDS || exit 2

STORAGE_ROOT="$RESEARCHER_STORAGE_ROOT"
OUTPUT_DIR="${RESEARCHER_OUTPUT_DIR:-${STORAGE_ROOT}/researcher-output}"
LOG_DIR="${RESEARCHER_LOG_DIR:-${OUTPUT_DIR}/logs}"

LOCKFILE="${RESEARCHER_LOCKFILE:-/tmp/researcher-auto.lock}"
# The numeric settings read below, checked once here: a value that is not a
# whole number would otherwise switch a check off without a word (a non-numeric
# `[ -gt ]` is just false), and a leading zero reads as octal in $(( )). The
# second list cannot be 0 (a poll interval of 0 would spin, and `timeout 0` does
# not time out). A numeric setting added below goes in one of these lists
# (email_settings checks RESEARCHER_EMAIL_TIMEOUT_SECONDS itself, since
# send-run-report.sh reads it too).
for setting in RESEARCHER_TIMEOUT_HOURS RESEARCHER_TIMEOUT_SECONDS RESEARCHER_RESUME_MAX_AGE_DAYS \
    RESEARCHER_MIN_FREE_MB RESEARCHER_RETRY_DELAY_SECONDS RESEARCHER_JOB_WAIT_MAX_SECONDS \
    RESEARCHER_JOB_WAIT_MAX_REFUNDS; do
    if [ -n "${!setting:-}" ] && ! [[ "${!setting}" =~ ^(0|[1-9][0-9]*)$ ]]; then
        echo "ERROR: ${setting} must be a whole number (0 or more, no leading zeros), got '${!setting}'." >&2
        exit 2
    fi
done
for setting in RESEARCHER_MAX_FILE_MB RESEARCHER_STEP_ATTEMPTS RESEARCHER_JOB_WAIT_CMD_TIMEOUT_SECONDS \
    RESEARCHER_JOB_WAIT_POLL_SECONDS RESEARCHER_CODEX_MAX_SUBAGENTS \
    RESEARCHER_MAX_EXPERIMENTS RESEARCHER_EXPERIMENT_MINUTES RESEARCHER_MAX_AUDIT_ROUNDS \
    RESEARCHER_MAX_REVIEW_ROUNDS; do
    if [ -n "${!setting:-}" ] && ! [[ "${!setting}" =~ ^[1-9][0-9]*$ ]]; then
        echo "ERROR: ${setting} must be a whole number of at least 1, got '${!setting}'." >&2
        exit 2
    fi
done
TIMEOUT_HOURS="${RESEARCHER_TIMEOUT_HOURS:-8}"
TIMEOUT_SECONDS="${RESEARCHER_TIMEOUT_SECONDS:-$(( TIMEOUT_HOURS * 3600 ))}"
# A non-terminal run untouched for this long is not resumed automatically: an
# abandoned run from weeks ago must not silently take over tonight's slot.
# 0 disables the check.
RESUME_MAX_AGE_DAYS="${RESEARCHER_RESUME_MAX_AGE_DAYS:-14}"
# An issue that already has a run directory here is not picked from the queue
# again (tasks#1898 was run twice). RESEARCHER_ISSUE=<n> re-runs one deliberately.
ALLOW_RERUN="${RESEARCHER_ALLOW_RERUN:-false}"

# GitHub publication. Run repos hold unreviewed research and are private unless
# deliberately made public.
REPO_OWNER="$RESEARCHER_GITHUB_OWNER"
TASKS_REPO="$RESEARCHER_TASKS_REPO"
REPO_VISIBILITY="${RESEARCHER_REPO_VISIBILITY:-private}"
# Where git pushes to. Only tests override this (with a file:// directory of bare repos).
GIT_REMOTE_BASE="${RESEARCHER_GIT_REMOTE_BASE:-$GITHUB_WEB}"
# Publishing refuses to start below this much free space on the run volume, and
# never publishes a single file at or above MAX_FILE_MB (a run setting, below;
# GitHub rejects files over 100 MB, which fails the whole push).
MIN_FREE_MB="${RESEARCHER_MIN_FREE_MB:-1024}"
# Local code the steps may search, read-only (in the runtime header).
CODE_SEARCH_DIR="$RESEARCHER_CODE_SEARCH_DIR"
LIB="${SCRIPT_DIR}/researcher_lib.py"
if ! command -v python3 &>/dev/null || [ ! -f "$LIB" ]; then
    echo "ERROR: python3 and ${LIB} are required. Exiting." >&2
    exit 1
fi
# The plugin's commit, recorded with each launch in run-config.json.
if ! PLUGIN_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD); then
    echo "ERROR: could not read the plugin's commit (git rev-parse HEAD in ${REPO_DIR} failed, its error is above); the runner records it with every run, so it must run from a git checkout. Exiting." >&2
    exit 1
fi
# The workflow steps the runner treats specially (commands/researcher-auto-step.md
# defines them all): it re-enters the audit while its status is
# audit_remediating, and the report is the last step. A run that times out at
# or after FAST_TRACK_MIN_STEP skips the audit and compiles the report from what
# exists; an earlier one ends timed_out.
AUDIT_STEP=10
REPORT_STEP=11   # researcher_lib.py's REPORT_STEP is the same step
LAST_STEP=$REPORT_STEP
FAST_TRACK_MIN_STEP=5
# Per-step retry: a connection drop mid-step
# leaves state.md un-advanced; re-running the step from current state recovers it.
# Bounded so a genuinely stuck step still fails instead of looping forever.
STEP_MAX_ATTEMPTS="${RESEARCHER_STEP_ATTEMPTS:-3}"
RETRY_DELAY_SECONDS="${RESEARCHER_RETRY_DELAY_SECONDS:-15}"
# Each call of JOB_WAIT_CMD (a run setting, below) is stopped after this long;
# it covers the `timeout 90` inside the mats profile's command (and agent-board's).
JOB_WAIT_CMD_TIMEOUT_SECONDS="${RESEARCHER_JOB_WAIT_CMD_TIMEOUT_SECONDS:-120}"
JOB_WAIT_POLL_SECONDS="${RESEARCHER_JOB_WAIT_POLL_SECONDS:-120}"
JOB_WAIT_MAX_SECONDS="${RESEARCHER_JOB_WAIT_MAX_SECONDS:-14400}"
JOB_WAIT_MAX_REFUNDS="${RESEARCHER_JOB_WAIT_MAX_REFUNDS:-10}"
# Optional hook: a shell command run before each step ("{run_id}" substituted).
# If it prints anything, its first line is the reason and the run pauses there,
# exactly as on a provider limit: resumable, nothing published. A guard that
# exits non-zero or times out holds the run the same way, with the reason
# "guard failed: ...". Steps are never interrupted, and the run doesn't pause
# while JOB_WAIT_CMD reports jobs or cannot say, unless the line starts with "!"
# (a stop: the jobs keep running and the step is redone on resume).
# agent-board's spare-capacity launcher uses it. Empty: no guard.
GUARD_CMD="${RESEARCHER_GUARD_CMD:-}"
GUARD_CMD_TIMEOUT_SECONDS=300
# Where run_hook keeps the last hook's stderr, and repo_state gh's, for the
# caller's message.
HOOK_STDERR_FILE="${LOG_DIR}/.hook-stderr.$$"
GH_STDERR_FILE="${LOG_DIR}/.gh-stderr.$$"
# A caller that owns one run (agent-board's spare launcher) pins it: with
# RESEARCHER_RUN_DIR it resumes exactly that run or exits 2, and with
# RESEARCHER_NO_RESUME=true a fresh start never picks up another unfinished run.
# RESEARCHER_OWNER marks the runs it creates (owner: in state.md), and a run
# with an owner is only ever resumed by that owner or through RESEARCHER_RUN_DIR.
PIN_RUN_DIR="${RESEARCHER_RUN_DIR:-}"
AMENDMENT_FILE="${RESEARCHER_AMENDMENT_FILE:-}"
REOPEN_CAPPED="${RESEARCHER_REOPEN_CAPPED:-false}"
NO_RESUME="${RESEARCHER_NO_RESUME:-false}"
RUN_OWNER="${RESEARCHER_OWNER:-}"
case "$RUN_OWNER" in
    *[!A-Za-z0-9_.-]*) echo "ERROR: RESEARCHER_OWNER may only hold letters, digits, '_', '.' and '-'." >&2; exit 2 ;;
esac
TOPIC="${1:-}"

SKIP_PUBLISH="${RESEARCHER_SKIP_PUBLISH:-false}"
SKIP_EMAIL="${RESEARCHER_SKIP_EMAIL:-false}"
SKIP_GPU_CHECK="${RESEARCHER_SKIP_GPU_CHECK:-false}"
LINK_OUTPUT="${RESEARCHER_LINK_OUTPUT:-true}"
PAUSED=false

RESEARCH_IDEAS_LABEL=$(python3 "$LIB" research-ideas-label)
# The workflow statuses that end a run (is_terminal_status).
TERMINAL_STATUSES=$(python3 "$LIB" terminal-statuses)

# The runner's functions live in scripts/runner/, one file per concern; this file
# holds the configuration and the top-level flow.
# shellcheck source=runner/common.sh
source "${SCRIPT_DIR}/runner/common.sh"
# shellcheck source=runner/runs.sh
source "${SCRIPT_DIR}/runner/runs.sh"
# shellcheck source=runner/state.sh
source "${SCRIPT_DIR}/runner/state.sh"
# shellcheck source=runner/settings.sh
source "${SCRIPT_DIR}/runner/settings.sh"
# shellcheck source=runner/provider.sh
source "${SCRIPT_DIR}/runner/provider.sh"
# shellcheck source=runner/steps.sh
source "${SCRIPT_DIR}/runner/steps.sh"
# shellcheck source=runner/publish.sh
source "${SCRIPT_DIR}/runner/publish.sh"
# shellcheck source=runner/notify.sh
source "${SCRIPT_DIR}/runner/notify.sh"

# --- The run to resume, and its settings ---
# The run settings (researcher_lib.py RUN_SETTINGS: backend, models, compute
# profile, knowledge base, limits, ...) a run was created with are saved in its
# run-config.json. A resumed run takes each one this launch's environment does
# not set from there; setting one to another value needs the run's owner or
# RESEARCHER_ALLOW_CONFIG_CHANGE=true (RESEARCHER_ALLOW_BACKEND_SWITCH=true, for
# the backend alone), or the run exits 2 (restore_run_settings). Everything
# below that reads a run setting comes after this.
RUN_SETTINGS_LIST=$(python3 "$LIB" run-settings)
mapfile -t RUN_SETTINGS <<< "$RUN_SETTINGS_LIST"
ALLOW_CONFIG_CHANGE="${RESEARCHER_ALLOW_CONFIG_CHANGE:-false}"
ALLOW_BACKEND_SWITCH="${RESEARCHER_ALLOW_BACKEND_SWITCH:-false}"
if is_true "$REOPEN_CAPPED" && [ -n "$AMENDMENT_FILE" ]; then
    log "ERROR: reopen the saved capped design without RESEARCHER_AMENDMENT_FILE."
    exit 2
fi
if { [ -n "$AMENDMENT_FILE" ] || is_true "$REOPEN_CAPPED"; } && { [ -z "$PIN_RUN_DIR" ] || [ -n "$TOPIC" ] \
        || [ -n "${RESEARCHER_ISSUE:-}" ] || is_true "$NO_RESUME"; }; then
    log "ERROR: an amendment or cap recovery requires an exact RESEARCHER_RUN_DIR and no new topic or issue." >&2
    exit 2
fi
# The accepted changes, a JSON list, which write_run_config records.
RUN_CONFIG_CHANGES="[]"
IN_PROGRESS=""
if [ -n "$PIN_RUN_DIR" ]; then
    IN_PROGRESS=$(pinned_run) || exit 2
elif ! is_true "$NO_RESUME"; then
    IN_PROGRESS=$(find_in_progress_run) || IN_PROGRESS=""
fi
if [ -n "$IN_PROGRESS" ]; then
    restore_run_settings "$IN_PROGRESS"
    # A run without a saved allowance predates the funded default. Only an
    # explicit amount in its resume command can give it new spending authority.
    if ! setting_restored RESEARCHER_COMPUTE_BUDGET_USD && ! given_by_launch RESEARCHER_COMPUTE_BUDGET_USD; then
        RESEARCHER_COMPUTE_BUDGET_USD=0
    fi
fi

# The limits the steps keep to (runtime_limits). The step ends the audit loop at
# MAX_AUDIT_ROUNDS; the runner's own ceiling (in the step loop below) is one
# round more, so it only stops a step that ignores the limit.
runtime_limits
# Optional hook: a shell command printing the still-outstanding external
# (e.g. Slurm) job ids for this run; "{run_id}" is substituted. It exits 0 with
# its answer (no output: no jobs); a non-zero exit is an error, logged, and the
# answer is unknown. While it reports jobs, or cannot say, a step that did not
# advance is WAITING on external compute, not failing, so the attempt is
# refunded instead of spent. Empty: no hook.
JOB_WAIT_CMD="${RESEARCHER_JOB_WAIT_CMD:-}"

# Provider selection (select_backend). RESEARCHER_MODEL, when set, overrides
# the selected backend's model (RESEARCHER_CLAUDE_MODEL or RESEARCHER_CODEX_MODEL).
# RESEARCHER_CLAUDE_LOGIN puts every Claude session of the run on that login,
# looked up once here (use_claude_login), and the model of a login that runs
# only its own replaces the configured or saved one.
select_backend launch

PROCESSING_LABEL=$(python3 "$LIB" status-label "$BACKEND" researching)
PROCESSED_LABEL=$(python3 "$LIB" status-label "$BACKEND" processed)
# Who writes and sends the results email, and how (email_settings). Its
# continuation steps name this checkout, the one the run runs in.
email_settings
CONTINUE_DIR="$REPO_DIR"

# How the reader of the results email reaches this machine (resolve_host_alias).
HOST_ALIAS=$(resolve_host_alias) || exit 2

# Compute profile for this run: a human-readable description of the hardware and
# budget experiments may use. Every step reads it from state.md (compute_profile:)
# to size experiments and to triage which limitations are fixable now vs genuine
# future work. RESEARCHER_COMPUTE_PROFILE is `mats`, the text below (not
# recommended for new work), or anything resolve_compute_profile
# (scripts/config.sh) takes: a preset in config/compute-profiles/, or profile
# text. apply_compute_budget validates the allowance and expands it in the
# profile text.
# The text's "30 min" and "Max 5 experiments" are not the configured limits
# (RESEARCHER_EXPERIMENT_MINUTES, RESEARCHER_MAX_EXPERIMENTS): the runtime header
# gives every step those, and they win. The line stays byte-for-byte as it is:
# agent-board's agent-spare reads it by regex.
COMPUTE_PROFILE_MATS="MATS Slurm cluster, driven REMOTELY over SSH from wherever this run is executing (laptop or desktop) - you are NOT on the cluster. Every cluster command is prefixed: ssh mats '<cmd>' for the dev/login node, ssh mats-controller '<cmd>' for the controller (the only place gpu-avail and gpu-cost exist). AUTHORIZED COMPUTE: the FREE 'compute' partition only - one shared always-on node with 8x NVIDIA L40 (48GB VRAM each). Your concurrent cap across all your jobs is 6 GPUs, 124 CPUs, and 384GB RAM; max wall time is 24h per job. Request 1 GPU (--gres=gpu:1) unless the experiment genuinely needs more, and up to 6 when it does (single node, so torchrun/FSDP works). Sizing on 48GB: fp16 inference up to ~20B params, LoRA/QLoRA fine-tuning up to ~7B (13B with care), full fine-tuning only up to ~2-3B. Add --qos=debug for validation runs under 2h to jump the queue. PAID elastic-* partitions (A100/H100) are NOT authorized for autonomous runs (they bill by the hour and need Titus's explicit confirmation): if an experiment needs more than 6 L40s or more VRAM per device, do not attempt it - record a FAIL-on-affordability with the exact resource ask and continue. WORKFLOW for each experiment: (1) write the code and an sbatch script locally under experiments/exp-NNN/; (2) stage it with rsync -avP experiments/exp-NNN/ mats:/mnt/nw/home/t.buckworth/researcher-runs/<run-id>/exp-NNN/; (3) submit with ssh mats 'cd /mnt/nw/home/t.buckworth/researcher-runs/<run-id>/exp-NNN && mkdir -p logs && sbatch run.sbatch' - create logs/ BEFORE sbatch, because Slurm opens the output file at job launch and an in-script mkdir is too late; (4) poll with ssh mats 'squeue -u t.buckworth' until the job leaves the queue (PD pending, R running, CG completing), sleeping 60s between polls rather than busy-looping - the free partition is shared and a PD (Resources) wait of tens of minutes is normal, NOT a failure, so keep waiting; do NOT end the step while a job you submitted is still queued or running - if you must stop, first record the job id and its experiment in state.md so the next attempt resumes waiting instead of resubmitting; and before submitting anything, run squeue and check whether a job for this experiment is already queued or running, because the step may be retried after an interruption and duplicate submissions waste the shared partition; (5) pull results back with rsync -avP mats:.../exp-NNN/ experiments/exp-NNN/ and copy the full slurm log into run.log. NEVER run training, fine-tuning, heavy inference, or long CPU loops in an ssh shell on the dev node - it is the shared login node and that is the cluster's worst etiquette violation. Never run agents or jobs on the controller. The local machine this run executes on is for orchestration, plotting, and light analysis of returned results only - do not silently fall back to a local GPU for experiments under this profile. Job script requirements: all #SBATCH lines must precede the first command (any command above them silently disables every directive below); include --partition=compute, --gres=gpu:1, a realistic --time, --job-name, --cpus-per-task=8, --mem=32G, --output=logs/slurm-%j.out. Storage on the cluster: code, checkpoints, and final results under /mnt/nw/home/t.buckworth (persistent NFS, NOT backed up - pull anything irreplaceable back to this machine); HuggingFace cache, dataset shards, and intermediate outputs under /ephemeral/t.buckworth (fast local scratch, wiped on reboot) via HF_HOME=/ephemeral/t.buckworth/hf. Every job script also exports TMPDIR=/ephemeral/t.buckworth/tmp, XDG_CACHE_HOME=/ephemeral/t.buckworth/cache and WANDB_DIR=/ephemeral/t.buckworth/wandb, and runs mkdir -p on all four first: nothing bulky may go in /tmp, which is the worker's root disk (filling it drains the node for everyone). Inside every job script: source ~/venv/bin/activate (the cluster's shared venv) and run python with -u so logs are not buffered. That venv pins torch 2.5.1+cu121 to match the workers' CUDA 12.2 driver - do NOT upgrade torch or install one from default PyPI, which breaks CUDA on every job. Diagnostics: ssh mats 'scontrol show job <jobid>' explains a stuck job; sacct works only from the controller (it errors with Connection refused on the dev node); nvidia-smi on the dev node fails because there is no GPU there, which is expected; on compute, nvidia-smi inside a job lists all 8 physical GPUs but you only own \$CUDA_VISIBLE_DEVICES; an empty .out file on a running job is usually stdout buffering. scancel anything left idle. Prefer lightweight experiments (small open-weight models), each targeting under 30 min of GPU time. Max 5 experiments."

# COMPUTE_PROFILE_NAME (the preset, or "custom") is for the startup log line.
case "$RESEARCHER_COMPUTE_PROFILE" in
    mats|MATS|mats-cluster)
        COMPUTE_PROFILE="$COMPUTE_PROFILE_MATS"
        COMPUTE_PROFILE_NAME=mats
        # A queued/running job for THIS run means the step is waiting, not failing.
        # grep finding no line of this run is the answer "none" (exit 0); ssh or
        # squeue failing is an error (pipefail), so the answer is unknown.
        # Its own 90 s timeout must stay below JOB_WAIT_CMD_TIMEOUT_SECONDS (default 120),
        # so that it, not run_hook, stops a slow squeue.
        : "${JOB_WAIT_CMD:=set -o pipefail; timeout 90 ssh -o BatchMode=yes -o ConnectTimeout=20 mats \"squeue -u t.buckworth -h -o '%i %Z'\" | (grep -F '{run_id}' || [ \$? -eq 1 ])}"
        ;;
    *)
        # Exits 2 for a value that is no preset, 1 when a preset cannot be read.
        resolve_compute_profile "$RESEARCHER_COMPUTE_PROFILE" || exit
        ;;
esac
apply_compute_budget || exit 2

# The rendered profile forms part of the approved methods. Reuse its saved
# bytes when the settings are unchanged, including an explicit repeat of both.
if [ -n "$IN_PROGRESS" ]; then
    saved_profile=""
    if [ -f "${IN_PROGRESS}/run-config.json" ]; then
        saved_profile=$(jq -r --arg profile "$RESEARCHER_COMPUTE_PROFILE" --arg budget "${RESEARCHER_COMPUTE_BUDGET_USD:-0}" '
            select(.settings.RESEARCHER_COMPUTE_PROFILE == $profile and
                   (.settings.RESEARCHER_COMPUTE_BUDGET_USD // "0") == $budget)
            | .resolved.compute_profile | if type == "string" and length > 0 then .
                                           else error("run-config.json lacks a saved compute profile") end
        ' "${IN_PROGRESS}/run-config.json") || exit 2
    elif ! given_by_launch RESEARCHER_COMPUTE_PROFILE && ! given_by_launch RESEARCHER_COMPUTE_BUDGET_USD; then
        saved_profile=$(state_field "${IN_PROGRESS}/state.md" compute_profile) || exit 2
    fi
    if [ -n "$saved_profile" ]; then COMPUTE_PROFILE="$saved_profile"; fi
fi

# Global research knowledge base (the compounding wiki). Optional: a run works
# identically without one. Set RESEARCHER_KB_DIR=none to disable explicitly, or
# bootstrap one with scripts/kb-init.sh. Only a directory that holds a
# KB-SCHEMA.md is a knowledge base: with RESEARCHER_KB_DIR unset, the default
# path (RESEARCHER_DEFAULT_KB_DIR) without one means no KB; an explicit path
# without one exits 2, rather than sending agents to write pages into an
# unstructured directory or quietly running without the KB that was asked for.
case "${RESEARCHER_KB_DIR:-}" in
    "")
        KB_DIR="$RESEARCHER_DEFAULT_KB_DIR"
        [ -f "${KB_DIR}/KB-SCHEMA.md" ] || KB_DIR=""
        ;;
    none) KB_DIR="" ;;
    *)
        if [ ! -f "${RESEARCHER_KB_DIR}/KB-SCHEMA.md" ]; then
            echo "ERROR: RESEARCHER_KB_DIR=${RESEARCHER_KB_DIR} has no KB-SCHEMA.md. Bootstrap it with scripts/kb-init.sh, or set RESEARCHER_KB_DIR=none." >&2
            exit 2
        fi
        KB_DIR="$RESEARCHER_KB_DIR"
        ;;
esac

if [ -z "${RESEARCHER_OUTPUT_DIR:-}" ] && [ ! -d "$STORAGE_ROOT" ]; then
    echo "ERROR: storage root not mounted at ${STORAGE_ROOT}." >&2
    echo "Set RESEARCHER_OUTPUT_DIR to use a different location." >&2
    exit 1
fi

mkdir -p "$OUTPUT_DIR" "$LOG_DIR"

# Symlink logs and output into the plugin dir for convenience.
if is_true "$LINK_OUTPUT"; then
    ln -sfn "$OUTPUT_DIR" "${REPO_DIR}/output"
    ln -sfn "$LOG_DIR" "${REPO_DIR}/logs"
fi

# --- Lockfile ---
if [ -f "$LOCKFILE" ]; then
    PID=$(cat "$LOCKFILE")
    if kill -0 "$PID" 2>/dev/null; then
        log "ERROR: Another run is active (PID $PID). Exiting."
        exit 0
    else
        log "WARN: Stale lockfile found (PID $PID dead). Removing."
        rm -f "$LOCKFILE"
    fi
fi
echo $$ > "$LOCKFILE"
trap 'rm -f "$LOCKFILE" "$HOOK_STDERR_FILE" "$GH_STDERR_FILE"' EXIT

# --- Health checks ---
if ! command -v "$PROVIDER_BIN" &>/dev/null; then
    log "ERROR: ${BACKEND} CLI not found: ${PROVIDER_BIN}. Exiting."
    exit 1
fi

if [ -z "$TOPIC" ] || ! is_true "$SKIP_PUBLISH"; then
    if ! gh auth status &>/dev/null; then
        log "ERROR: gh CLI not authenticated. Run 'gh auth login'. Exiting."
        exit 1
    fi
fi

if [ "$BACKEND" = "codex" ]; then
    case "$CODEX_SANDBOX" in
        read-only|workspace-write|danger-full-access) ;;
        *)
            log "ERROR: invalid RESEARCHER_CODEX_SANDBOX '${CODEX_SANDBOX}'."
            exit 2
            ;;
    esac
    case "$CODEX_APPROVAL_POLICY" in
        untrusted|on-request|never) ;;
        *)
            log "ERROR: invalid RESEARCHER_CODEX_APPROVAL_POLICY '${CODEX_APPROVAL_POLICY}'."
            exit 2
            ;;
    esac
fi

if ! python3 "$LIB" repo-visibilities | grep -qxF -- "$REPO_VISIBILITY"; then
    log "ERROR: RESEARCHER_REPO_VISIBILITY must be one of: $(python3 "$LIB" repo-visibilities | paste -sd' '); got '${REPO_VISIBILITY}'."
    exit 2
fi

log "Agent backend: ${BACKEND}; model: ${MODEL}${CLAUDE_LOGIN:+ (login ${CLAUDE_LOGIN})}; compute profile: ${COMPUTE_PROFILE_NAME}; knowledge base: ${KB_DIR:-none}; owner: ${RUN_OWNER:-none}; pinned run: ${PIN_RUN_DIR:-none}"

# Check if GPU is busy (>500MB VRAM used by any single process = busy). A GPU
# whose use cannot be read is not taken to be idle: the runner stops (exit 1).
if ! is_true "$SKIP_GPU_CHECK" && command -v nvidia-smi &>/dev/null; then
    if ! GPU_PROCS=$(nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits); then
        log "ERROR: nvidia-smi failed (its error is above), so whether the GPU is busy is unknown. Set RESEARCHER_SKIP_GPU_CHECK=true to run without the check. Exiting."
        exit 1
    fi
    if [ -n "$GPU_PROCS" ]; then
        GPU_MEMS=$(printf '%s\n' "$GPU_PROCS" | awk -F', *' '{print $2}')
        if BAD_MEM=$(printf '%s\n' "$GPU_MEMS" | grep -v -m1 '^[0-9][0-9]*$'); then
            log "ERROR: nvidia-smi reported GPU memory use '${BAD_MEM}', not a number of MiB, so whether the GPU is busy is unknown. Set RESEARCHER_SKIP_GPU_CHECK=true to run without the check. Exiting."
            exit 1
        fi
        MAX_MEM=$(printf '%s\n' "$GPU_MEMS" | sort -n | tail -1)
        if [ "$MAX_MEM" -gt 500 ]; then
            log "GPU busy (process using ${MAX_MEM} MiB). Skipping this run."
            exit 0
        fi
    fi
fi

# --- Find or create run ---
RUN_DIR=""
ISSUE_NUMBER=""
PICKED=""
IS_FOLLOWUP=false
FOLLOWUP_TITLE=""
PARENT_ISSUE=""
PRIOR_REPO_URL=""
PRIOR_RUN_ID=""
FEEDBACK=""
FOLLOWUP_KEY=""

# The run to resume (IN_PROGRESS) was found, and its settings restored, above.
if [ -n "$IN_PROGRESS" ]; then
    RUN_DIR="$IN_PROGRESS"
    STATE_FILE="${RUN_DIR}/state.md"
    # The run's own wrapper-owned fields (see runtime_fields in runner/state.sh),
    # which ensure_runtime_state writes back after every step.
    ISSUE_NUMBER=$(state_field "$STATE_FILE" issue_number)
    [ "$ISSUE_NUMBER" = "none" ] && ISSUE_NUMBER=""
    if [ "$(state_field "$STATE_FILE" is_followup)" = true ]; then
        IS_FOLLOWUP=true
        PARENT_ISSUE=$(state_field "$STATE_FILE" parent_issue)
        PRIOR_REPO_URL=$(state_field "$STATE_FILE" prior_repo)
        PRIOR_RUN_ID=$(state_field "$STATE_FILE" prior_run_id)
        FOLLOWUP_KEY=$(state_field "$STATE_FILE" followup_key)
    fi
    if [ -n "${RESEARCHER_ISSUE:-}" ] && [ "${ISSUE_NUMBER:-}" != "$RESEARCHER_ISSUE" ]; then
        # Finishing in-flight work first is right, but doing it silently is not:
        # a scheduled run targeting a specific issue would otherwise look like it
        # ran that issue when it resumed something else entirely.
        log "WARN: RESEARCHER_ISSUE=${RESEARCHER_ISSUE} was requested, but an in-progress run for issue #${ISSUE_NUMBER:-none} exists."
        log "WARN: resuming that run instead. Re-request #${RESEARCHER_ISSUE} once it finishes."
    fi
    log "Resuming in-progress run: ${RUN_DIR}"
elif [ -n "$TOPIC" ]; then
    create_run_dir
else
    pick_issue
    create_run_dir
fi
if [ -n "$AMENDMENT_FILE" ] || [ -f "${RUN_DIR}/methods-amendment.json" ] || is_true "$REOPEN_CAPPED"; then
    exec {AMENDMENT_LOCK}>>"${RUN_DIR}/.amendment-run.lock"
    if ! flock -n "$AMENDMENT_LOCK"; then
        log "ERROR: another launch is handling this methods amendment." >&2
        exit 2
    fi
fi
if { [ -n "$AMENDMENT_FILE" ] || is_true "$REOPEN_CAPPED"; } && [ "$(get_status)" = complete ]; then
    AMEND_HOLD=$(guard_hold)
    if [ -n "$AMEND_HOLD" ] || ! AMEND_JOBS=$(outstanding_jobs) || [ -n "${AMEND_JOBS// /}" ]; then
        log "ERROR: recovery deferred by the run guard or outstanding jobs." >&2
        exit 2
    fi
    if is_true "$REOPEN_CAPPED"; then
        reopen_declined_methods || exit 2
    fi
fi
if [ -n "$AMENDMENT_FILE" ]; then
    python3 "${SCRIPT_DIR}/methods_amendment.py" "$RUN_DIR" "$AMENDMENT_FILE" || exit 2
fi
write_run_config
if [ -n "$AMENDMENT_FILE" ]; then
    python3 "${SCRIPT_DIR}/methods_amendment.py" "$RUN_DIR" "$AMENDMENT_FILE" --activate || exit 2
fi
AMENDMENT_ID=$(state_field "${RUN_DIR}/state.md" amendment_id)

# A resumed run that an older rule stopped at a review cap goes on under the
# current one: a methods-stop.md that only the approver's former one-revision
# limit wrote is superseded (the run re-enters Step 8), and a draft Step 11 held
# at the final reader's round cap is released (docs/AUTONOMOUS.md, Resuming a run).
if [ -n "$IN_PROGRESS" ]; then
    # A new review must see the launch settings that the runner will preserve
    # after the step. The amendment archive already contains the prior settings.
    if [ -n "$AMENDMENT_ID" ] || [ "$RUN_CONFIG_CHANGES" != "[]" ]; then
        ensure_runtime_state || { log "ERROR: could not restore run settings to state.md before resuming."; exit 1; }
    fi
    REOPEN_RC=0
    reopen_declined_methods || REOPEN_RC=$?
    case "$REOPEN_RC" in
        0) ;;
        1) release_held_report ;;
        *) exit 1 ;;
    esac
fi

# --- Step loop ---
START_TIME=$(date +%s)
# The run's time budget, TIMEOUT_SECONDS, ends at the deadline, by which the report
# should be finished. Its last share is kept for the report: at REPORT_START the
# runner stops any earlier step still running and starts the report
# (docs/WORKFLOW.md, Time Budget).
read -r REPORT_START DEADLINE_TEXT REPORT_START_TEXT \
    < <(python3 "$LIB" run-deadline --start "$START_TIME" --budget-seconds "$TIMEOUT_SECONDS")
ensure_runtime_state || { log "ERROR: could not record the run's deadline in state.md."; exit 1; }
log "Deadline ${DEADLINE_TEXT}; the report starts by ${REPORT_START_TEXT} at the latest."
# The provider output of the last step attempt (run_step sets it), for the
# session that writes a missing next-steps.md.
LAST_STEP_LOG=""
# Bash-owned ceiling for the Step 10 audit-remediation loop, independent of any
# agent-written field, so a missing or garbage audit_round can never wedge the run.
# AUDIT_ROUNDS counts the re-entries, so the ceiling allows MAX_AUDIT_ROUNDS + 1 rounds.
AUDIT_ROUNDS=0
AUDIT_ROUND_CEILING=$((MAX_AUDIT_ROUNDS + 1))

# A timeout is recorded in state.md, so a run paused during its timeout
# fast-track still reports the skipped audit when it is resumed.
TIMED_OUT=false
if [ "$(state_field "${RUN_DIR}/state.md" timed_out)" = true ]; then
    TIMED_OUT=true
fi

# The run's owner (RESEARCHER_OWNER when it was created) stays in state.md and is
# restored after every step, so a plain cron never resumes a run someone else
# runs under its own guard and budget.
RUN_DIR_OWNER=$(state_field "${RUN_DIR}/state.md" owner)
[ -n "$RUN_DIR_OWNER" ] || RUN_DIR_OWNER="$RUN_OWNER"
if [ -n "$RUN_DIR_OWNER" ]; then
    set_state_field owner "$RUN_DIR_OWNER"
fi

# Main step loop
while true; do
    CURRENT_STEP=$(get_current_step)
    STATUS=$(get_status)

    # A withheld draft retries release, preserving the original scientific status.
    if [ "$STATUS" = release_pending ]; then
        break
    fi
    if is_terminal_status "$STATUS"; then
        log "Run reached terminal state: ${STATUS}"
        break
    fi
    case "$CURRENT_STEP" in
        ''|*[!0-9]*)
            log "ERROR: state.md has no valid current_step ('${CURRENT_STEP}'). Marking the run failed."
            set_status failed
            break
            ;;
    esac

    if [ "$(date +%s)" -ge "$REPORT_START" ]; then
        TIMED_OUT=true
        set_state_field timed_out true
        log "The report's time (${REPORT_START_TEXT}, before the deadline ${DEADLINE_TEXT}) reached at step ${CURRENT_STEP}."
        STEP_RC=0
        if [ "$CURRENT_STEP" -ge "$FAST_TRACK_MIN_STEP" ]; then
            # Bypass the audit on a timed-out run (never re-enter a
            # multi-hour remediation re-run) and compile whatever exists.
            log "Skipping the results audit and compiling the report from what exists."
            # current_step too, so a pause inside the report resumes at the report
            # rather than re-running the remaining steps and the audit.
            set_state_field current_step "$AUDIT_STEP"
            set_status audit_complete
            run_step "$REPORT_STEP" || STEP_RC=$?
        fi
        if [ "$STEP_RC" -eq 2 ]; then
            pause_run "$REPORT_STEP"
        elif [ "$(get_status)" != "complete" ]; then
            # Only a run whose report did NOT complete is marked timed out; a
            # finished report keeps status complete (tasks#1874).
            set_status timed_out
        fi
        break
    fi

    # Audit-remediation re-entry: stay on the audit while the auditor asks for another
    # round. AUDIT_ROUNDS (bash-owned) is the authoritative ceiling; no agent field is needed.
    if [ "$CURRENT_STEP" -eq "$AUDIT_STEP" ] && [ "$STATUS" = "audit_remediating" ]; then
        AUDIT_ROUNDS=$((AUDIT_ROUNDS + 1))
        if [ "$AUDIT_ROUNDS" -ge "$AUDIT_ROUND_CEILING" ]; then
            # Hand over to the report like any other audit exit; the report's
            # own success or failure then decides the status.
            log "Audit-remediation ceiling reached (${AUDIT_ROUNDS} rounds). Forcing the report."
            set_status audit_complete
            continue
        fi
        NEXT_STEP=$AUDIT_STEP
    else
        AUDIT_ROUNDS=0
        NEXT_STEP=$((CURRENT_STEP + 1))
    fi

    if [ "$NEXT_STEP" -gt "$LAST_STEP" ]; then
        log "All steps completed."
        # The last step advanced current_step but left a non-terminal status.
        set_status complete
        break
    fi

    if guard_holds_run; then
        pause_run "$NEXT_STEP"
        break
    fi

    STEP_RC=0
    run_step "$NEXT_STEP" || STEP_RC=$?
    if [ "$STEP_RC" -eq 2 ]; then
        pause_run "$NEXT_STEP"
        break
    elif [ "$STEP_RC" -eq 3 ]; then
        # Stopped at its time limit: the loop's first check starts the report.
        continue
    elif [ "$STEP_RC" -ne 0 ]; then
        log "Step ${NEXT_STEP} did not complete. Stopping."
        break
    fi
done

# --- Post-completion: publish to GitHub (git init in place, no copying) ---
STATUS=$(get_status)
RETRYING_RELEASE=false
if [ "$STATUS" = release_pending ]; then
    RETRYING_RELEASE=true
    STATUS=$(state_field "${RUN_DIR}/state.md" release_status)
fi
# The run id is the directory name; ensure_runtime_state keeps run_id in step.
RUN_ID=$(basename "$RUN_DIR")
TOPIC_LINE=$(state_field "${RUN_DIR}/state.md" topic)
[ -n "$TOPIC_LINE" ] || TOPIC_LINE=$(head -1 "${RUN_DIR}/topic.txt" 2>/dev/null || true)
[ -n "$TOPIC_LINE" ] || TOPIC_LINE="$RUN_ID"

# Step 11 writes next-steps.md. A run that ended without one gets it here,
# before publishing, so the repo holds the file the email and the issue comment
# point to; a paused run writes it in Step 11 when it resumes. A session that
# fails is logged by write_next_steps, and the outcome reports next-steps.md
# missing.
if ! is_true "$PAUSED" && [ ! -s "${RUN_DIR}/next-steps.md" ]; then
    write_next_steps || true
fi

# Every delivered draft, including a timeout report or an early stop summary,
# must be read in the form being released. The helper reuses an exact receipt.
# If the diagnostic writer failed and left no draft, there is only an operational
# failure notice to deliver.
if ! is_true "$PAUSED" && { [ -s "${RUN_DIR}/next-steps.md" ] || [ -s "${RUN_DIR}/briefing.md" ] \
    || [ -s "${RUN_DIR}/paper/paper.tex" ] || has_experiment_results; }; then
    REVIEW_RC=0
    review_evidence || REVIEW_RC=$?
    if [ "$REVIEW_RC" -eq 0 ]; then
        review_run presentation || REVIEW_RC=$?
    fi
    # At the final reader's round cap the last draft it read goes out, with its
    # open blocking findings listed (docs/WORKFLOW.md, Review Ledger). The
    # evidence round above runs even then: a report step may have edited the
    # evidence after its last round, and the receipt it adds changes no draft,
    # so the release lists its open blocking findings too (cap-findings).
    if [ "$REVIEW_RC" -eq 5 ] && release_at_review_cap; then
        REVIEW_RC=0
    fi
    if [ "$REVIEW_RC" -ne 0 ]; then
        set_state_field release_status "$STATUS"
        set_status release_pending
        if [ "$REVIEW_RC" -eq 5 ]; then
            set_review_hold "The draft changed after the final reader's last round (its round cap; reviews/presentation/ledger.json), so no reviewed draft is left to release. Restore the draft that round read, or run methods_review.py presentation RUN --new-cycle REASON on the new one, then resume."
        else
            set_review_hold "Review of the release draft failed or requested changes. Resolve the review and resume to retry delivery."
        fi
        pause_run "$REPORT_STEP"
    fi
fi

if is_true "$RETRYING_RELEASE" && ! is_true "$PAUSED"; then
    set_status "$STATUS"
fi

# The blocking findings the run went past at a round cap go with what it publishes.
CAP_NOTES=()
if ! is_true "$PAUSED"; then
    record_cap_findings
fi

# Publication result, consumed by the outcome, the email and the issue comment.
#   PUBLISH_STATE: pushed (the remote branch verifiably holds this run's HEAD),
#                  failed, or skipped (deliberately not published)
PUBLISH_STATE="skipped"
PUBLISH_ERROR=""
REPO_WEB=""
REPO_BRANCH="main"
# The visibility actually read back from GitHub, which is what reports state.
PUBLISHED_VISIBILITY="$REPO_VISIBILITY"
# Caveats from publishing (files left out), passed into the outcome.
PUBLISH_NOTES=()

if is_true "$SKIP_PUBLISH"; then
    log "Skipping GitHub publication (RESEARCHER_SKIP_PUBLISH=${SKIP_PUBLISH})."
else
    # Every path through publishing ends pushed or failed-with-a-reason; an
    # unexpected stop must still be recorded, never a silently missing repo.
    # (publish_run's own reason is kept: it is the useful one.)
    publish_run || true
    cd "$REPO_DIR"
    if [ "$PUBLISH_STATE" = "skipped" ]; then
        publish_fail "publishing stopped before it finished (see log)"
    fi
fi

# --- Post-completion: final outcome ---
# The run's final status, from what actually exists: did the workflow finish,
# are there valid results, and is it on GitHub. Recorded in state.md and
# run-outcome.json, and used verbatim by the email and the issue comment.
NOTE_ARGS=()
for note in ${CAP_NOTES[@]+"${CAP_NOTES[@]}"} ${PUBLISH_NOTES[@]+"${PUBLISH_NOTES[@]}"}; do
    NOTE_ARGS+=(--note "$note")
done
OUTCOME_JSON=$(python3 "$LIB" outcome \
    ${NOTE_ARGS[@]+"${NOTE_ARGS[@]}"} \
    --run-dir "$RUN_DIR" \
    --status "$STATUS" \
    --timed-out "$TIMED_OUT" \
    --publish-state "$PUBLISH_STATE" \
    --publish-error "$PUBLISH_ERROR" \
    --paused "$PAUSED") \
    || OUTCOME_JSON=$(jq -n --arg s "$STATUS" --arg p "$PUBLISH_STATE" \
        '{outcome: "unknown", success: false, status: $s, publish_state: $p, reasons: ["the outcome could not be computed; see the cron log"]}')
# The deliverables: run-outcome.json, the email, the issue comment and the issue
# labels. Each is attempted whatever happened to the others; one that fails is
# logged and listed here, and makes the run exit 5 (see the end).
FAILED_DELIVERABLES=()
if ! printf '%s\n' "$OUTCOME_JSON" > "${RUN_DIR}/run-outcome.json"; then
    log "ERROR: could not write ${RUN_DIR}/run-outcome.json."
    FAILED_DELIVERABLES+=("run-outcome.json")
fi
FINAL_OUTCOME=$(echo "$OUTCOME_JSON" | jq -r '.outcome')
OUTCOME_REASONS=$(echo "$OUTCOME_JSON" | jq -r '.reasons[]' | sed 's/^/  - /')
log "Final outcome: ${FINAL_OUTCOME} (workflow status ${STATUS}, publish ${PUBLISH_STATE})"
[ -n "$OUTCOME_REASONS" ] && printf '%s\n' "$OUTCOME_REASONS"

# --- Post-completion: Send email ---

if is_true "$SKIP_EMAIL"; then
    log "Skipping email (RESEARCHER_SKIP_EMAIL=${SKIP_EMAIL})."
elif ! send_email; then
    FAILED_DELIVERABLES+=("email")
elif [ "$EMAIL_WRITER" = notice ]; then
    # A notice went, but not the report itself.
    FAILED_DELIVERABLES+=("email (a notice went instead)")
fi

# --- Post-completion: report back on the GitHub issue ---

if ! is_true "$SKIP_PUBLISH" && [ -n "$ISSUE_NUMBER" ] && [ "$ISSUE_NUMBER" != "none" ]; then
    comment_on_issues || FAILED_DELIVERABLES+=("issue comment")
    # Attempted whatever happened above, or the issue stays claimed for ever.
    mark_issue_processed || FAILED_DELIVERABLES+=("issue labels")
fi

FAILED_LIST="none"
if [ "${#FAILED_DELIVERABLES[@]}" -gt 0 ]; then
    printf -v FAILED_LIST '%s, ' "${FAILED_DELIVERABLES[@]}"
    FAILED_LIST="${FAILED_LIST%, }"
    log "ERROR: not delivered in full: ${FAILED_LIST}."
fi

# Recorded after the deliverables, so that a state.md the runner cannot write
# (which stops it) does not also keep the results from Titus. `undelivered`
# names the deliverables that failed, or none, whatever the exit code says: a
# launcher reads it there, since exits 3 and 4 take precedence over 5.
set_state_field final_outcome "$FINAL_OUTCOME"
set_state_field publish_state "$PUBLISH_STATE"
set_state_field undelivered "$FAILED_LIST"

# Exit 3 (paused) and 4 (no usable result) take precedence over 5: they say
# more about the run, and the line above and state.md's `undelivered` already
# name what was not delivered.
if is_true "$PAUSED"; then
    # Distinct exit code: a paused run must not look like a completed one to
    # cron, `at`, or any wrapper checking the status.
    log "PAUSED (not complete). Run directory: ${RUN_DIR}"
    exit 3
fi

if ! outcome_is_success; then
    # Distinct exit code for a run that finished without a usable, published
    # result, so it cannot pass for a completed one.
    log "Done, but the run is NOT complete (outcome: ${FINAL_OUTCOME}). Run directory: ${RUN_DIR}"
    exit 4
fi

if [ "${#FAILED_DELIVERABLES[@]}" -gt 0 ]; then
    log "Done, but the results were not delivered in full (see above). Run directory: ${RUN_DIR}"
    exit 5
fi

log "Done. Run directory: ${RUN_DIR}"
