"""Prepare an explicit prospective amendment of a finished autonomous run."""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import shutil
import sys
from pathlib import Path

from researcher_files import atomic_write, write_json
from researcher_lib import read_frontmatter, scan_experiments

REQUEST = "methods-amendment.json"
PENDING = ".methods-amendment-pending"
MOVES = (
    "audit", "reviews", "challenge", "methods-decision.md", "methods-stop.md", "fresh-lockbox-plan.md",
    "rethink-rationale.md", "briefing.md", "paper", "next-steps.md",
    "review-figures.json", "open-review-findings.md", "run-outcome.json",
    "email-draft.html", "email-subject.txt", "email-images.txt", "email-choices.json",
    ".email-sent", ".email-held", ".email-prompt.txt", REQUEST,
)
RESET = {
    "current_step", "status", "amendment_id", "audit_round", "audit_exit_reason",
    "criteria_approved", "approved_revision", "methods_revision_count",
    "methods_admitted_at_cap", "methods_gate_replanned", "methods_reopened",
    "release_status", "review_hold", "last_pause_reason", "step_incomplete",
    "timed_out", "final_outcome", "publish_state", "undelivered",
}


def request_at(path: Path) -> dict:
    request = json.loads(path.read_text())
    if not isinstance(request, dict) or set(request) != {"id", "experiment", "direction", "lockbox"}:
        raise ValueError("the amendment needs id, experiment, direction and lockbox")
    if any(not isinstance(value, str) or not value.strip() for value in request.values()):
        raise ValueError("amendment fields must be nonempty strings")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,59}", request["id"]):
        raise ValueError("use a stable lower-case amendment ID (up to 60 letters, digits, underscores and hyphens)")
    if not re.fullmatch(r"exp-[A-Za-z0-9_-]+", request["experiment"]):
        raise ValueError("invalid amendment experiment ID")
    return request


def history_for(run: Path, request: dict) -> Path:
    return run / "superseded" / f"amendment-{request['id']}"


def current_amendment(run: Path) -> dict | None:
    active = run / REQUEST
    if not active.is_file():
        if read_frontmatter(run / "state.md").get("amendment_id"):
            raise ValueError("the active methods amendment is missing")
        return None
    request = request_at(active)
    if request != request_at(history_for(run, request) / "request.json"):
        raise ValueError("the active methods amendment differs from its saved request")
    if read_frontmatter(run / "state.md").get("amendment_id") != request["id"]:
        raise ValueError("the methods amendment does not match state.md")
    return request


def create_receipt(run: Path, history: Path, request: dict) -> dict:
    state = read_frontmatter(run / "state.md")
    outcome = json.loads((run / "run-outcome.json").read_text())
    if (state.get("mode"), state.get("status"), outcome.get("status"), outcome.get("outcome")) != (
            "autonomous", "complete", "complete", "no-results"):
        raise ValueError("only a finished autonomous no-results run can be amended")
    published = run / ".repo_url"
    if outcome.get("publish_state") == "pushed" and (not published.is_file() or not published.read_text().strip()):
        raise ValueError("the published run is missing its original branch reference")
    target = request["experiment"]
    if not any(entry["id"] == target and entry["verdict"] == "INCONCLUSIVE" for entry in scan_experiments(run)):
        raise ValueError("the named prerequisite must have an inconclusive result")
    experiment = run / "experiments" / target
    if experiment.resolve() != experiment or not (experiment / "plan.md").is_file():
        raise ValueError("the prerequisite must have a local experiment directory and plan")
    criteria = run / "success-criteria.md"
    if not criteria.is_file() or not criteria.read_text().strip():
        raise ValueError("the original success criteria are required for a prospective amendment")
    history.mkdir(parents=True, exist_ok=True)
    if history.resolve() != history:
        raise ValueError("the amendment archive must be inside the run")
    if (history / "request.json").exists() and request_at(history / "request.json") != request:
        raise ValueError("this amendment ID already names another request")
    for name in ("state.md", "run-config.json", ".repo_url", ".publish_repo", ".publish_branch",
                 "method-spec.md", "success-criteria.md", "methods-order.json"):
        source = run / name
        if source.is_file():
            shutil.copy2(source, history / name)
    for plan in sorted((run / "experiments").glob("exp-*/plan.md")):
        destination = history / "plans" / plan.parent.name / plan.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(plan, destination)
    write_json(history / "request.json", request)
    relative_paths = (*MOVES, f"experiments/{target}")
    receipt = {"moves": [name for name in relative_paths if (run / name).exists() or (run / name).is_symlink()]}
    write_json(history / "receipt.json", receipt)
    return receipt


def apply(run: Path, request: dict, activate: bool) -> None:
    history = history_for(run, request)
    state = run / "state.md"
    fields = read_frontmatter(state)
    pending = run / PENDING
    if pending.is_file():
        previous_id = pending.read_text().strip()
        if previous_id == fields.get("amendment_id"):
            current_amendment(run)
            pending.unlink()
        elif previous_id != request["id"]:
            raise ValueError(f"resume the interrupted amendment {previous_id} first")
    if fields.get("amendment_id") == request["id"]:
        if current_amendment(run) != request:
            raise ValueError("this amendment ID already names another request")
        if fields.get("status") in {"complete", "failed", "timed_out"}:
            raise ValueError("this amendment has already finished; its ID cannot be replayed")
        return
    if fields.get("mode") != "autonomous" or fields.get("status") != "complete":
        raise ValueError("an amendment must start from a finished autonomous run")
    if activate and (not pending.is_file() or not (history / "receipt.json").is_file()):
        raise ValueError("prepare the amendment before activating it")
    if (history / "receipt.json").is_file():
        if request_at(history / "request.json") != request:
            raise ValueError("this amendment ID already names another request")
        if state.read_bytes() != (history / "state.md").read_bytes():
            raise ValueError("the original run state changed after this request was recorded")
        receipt = json.loads((history / "receipt.json").read_text())
    else:
        receipt = create_receipt(run, history, request)
    atomic_write(pending, request["id"] + "\n")
    for name in receipt["moves"]:
        source, destination = run / name, history / name
        if destination.exists() or destination.is_symlink():
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        source.rename(destination)
    target = run / "experiments" / request["experiment"]
    target.mkdir(exist_ok=True)
    shutil.copy2(history / "plans" / target.name / "plan.md", target / "plan.md")
    write_json(run / REQUEST, request)
    if not activate:
        return

    lines = state.read_text().splitlines(keepends=True)
    end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    remaining = [line.rstrip("\n") for line in lines[1:end] if line.split(":", 1)[0] not in RESET]
    amended = ["---", *[line for line in remaining if line], "current_step: 5", "status: methods_amended",
               f"amendment_id: {request['id']}", "---"]
    atomic_write(state, "\n".join(amended) + "\n" + "".join(lines[end + 1:]))
    pending.unlink()
    print(f"Resuming at design under {request['id']}; original records are in {history.relative_to(run)}.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("request", type=Path)
    parser.add_argument("--activate", action="store_true")
    args = parser.parse_args()
    try:
        run = args.run.resolve(strict=True)
        request = request_at(args.request)
        with (run / ".methods-amendment.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            apply(run, request, args.activate)
        return 0
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"Methods amendment: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
