#!/usr/bin/env python3
"""Independent scientific review and verification of versioned research plans.

Usage:
  methods_review.py plan|presentation RUN [--new-cycle REASON]
  methods_review.py evidence|approve-auto|verify|verify-evidence|verify-presentation RUN
  methods_review.py eligible-experiments RUN
  methods_review.py finish-auto-review RUN
  methods_review.py verify-experiment RUN ID [--start]
  methods_review.py approve-human RUN REVISION
  methods_review.py check-brief RUN
  methods_review.py respond RUN STAGE FINDING fixed|limit|declined NOTE
  methods_review.py cap-findings|reopen-declined RUN

The hub calls the review actions; verify actions are offline. Decisions use exit 0
(approved), 3 (revision requested), or 4 (stop); a review asks for revision only
for an open blocking finding. A capped stage (plan, approval, presentation) has at
most RESEARCHER_MAX_REVIEW_ROUNDS rounds in a cycle. Exit 5 means the cap is
reached: a further call on a new revision runs no review and prints the last
reviewed revision; and the approval or presentation of the revision reviewed at
the cap, when its reviewer still asks for revision, exits 5 too, for the stage's
exit at the cap (docs/WORKFLOW.md, Review Ledger): the experiments run on that
revision, or the draft is released, with the open blocking findings reported
(cap-findings lists them). A presentation packet that differs from the one read
at the cap only in review receipts written since (inputs under reviews/) is that
draft still. `verify` admits the exact design reviewed at the autonomous approval
cap (exit 0). A dependency map also permits previously approved comparisons
to proceed while revision rounds remain. Errors use
exit 1. Each stage keeps a review ledger (review_ledger.py) that every later round
of it sees; a later round's new blocking finding must concern an input changed
since the round that last reviewed it (the certified range). respond records the
hub's answer to one finding. All completed design critiques are returned to the
approver, including objections. Evidence objections are returned to the auditor
for disposition. reopen-declined restores the last reviewed design of an
unstarted study stopped by a former automatic approval rule. See
docs/AUTONOMOUS.md for the pinned, owner-checked recovery of a completed run.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from methods_amendment import REPORT_FILES, REQUEST, current_amendment, history_for
from researcher_files import atomic_write, digest, file_digest, write_json
from researcher_lib import (MEASUREMENT_REPAIR_DIR, RUN_CONFIG_FILE, VALID_VERDICTS, log, parse_verdict,
                            read_frontmatter, replace_state_fields, scan_experiments)
from review_ledger import (DISPOSITIONS, MAX_NEW_BLOCKING, RECEIPT_FINDING_KEYS, STAGES, Ledger, REVIEWS,
                           comparison_scope)

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates" / "review"
ROLES = ("assumption-challenger", "mentor-review", "pre-mortem")
EXIT = {"approve": 0, "revise": 3, "stop": 4}
ROUND_CAP_EXIT = 5
MODEL_KEY = "RESEARCHER_REVIEW_MODEL"
EFFORT_KEY = "RESEARCHER_REVIEW_REASONING"
ROUNDS_KEY = "RESEARCHER_MAX_REVIEW_ROUNDS"
# Stages with their own review cycle caps. The automatic approver has one
# cycle per run. For audit limits, see docs/WORKFLOW.md's Review Ledger.
CAPPED_STAGES = ("plan", "approval", "presentation")
# The stages a decision may start a new cycle of (--new-cycle).
CYCLE_STAGES = ("plan", "presentation")
# The stages whose decision on the revision reviewed at the cap is itself the
# stage's exit (exit 5) when its reviewer still asks for revision, and what their
# reviewer is told in its last round.
LAST_ROUND = {
    "approval": "This is the last approval round: if you still ask for revision, the experiments run on this "
                "revision and your open blocking findings are reported with the results as limitations.",
    "presentation": "This is the last round: if you still ask for revision, the draft may be released with your "
                    "open blocking findings listed beside it.",
}
CAP_EXIT_STAGES = tuple(LAST_ROUND)
# The drafts a final reader reads; any one of them makes a presentation packet.
DRAFTS = ("briefing.md", "next-steps.md", "paper/paper.tex")
# The ledgers each stage's reviewers see: their own, and the one the stage builds on.
CONTEXT_STAGES = {"plan": ("plan",), "approval": ("plan", "approval"),
                  "evidence": ("evidence",), "presentation": ("evidence", "presentation")}
# A reviewer gets both ends of a long log, with the omission explicitly marked.
# The receipt fingerprints all its bytes. Active re-execution belongs to the auditor.
LOG_EXCERPT_BYTES = 32768
# Text budget for the human decision, including examples for all experiments.
BRIEF_WORDS = 750
# Text budget for each reviewed experiment plan, which holds the science only (docs/WORKFLOW.md Step 6).
PLAN_WORDS = 600


def json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True).encode()


def string_list(value, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"{label}: expected an array of nonempty strings")
    return value


DEPENDENCIES = "methods-dependencies.json"


@dataclass
class Packet:
    """The exact evidence shown to one review, plus full source fingerprints."""
    documents: dict[str, str]
    hashes: dict[str, str]
    figures: list[Path]

    def add(self, run: Path, name: str) -> None:
        path = run / name
        if not path.resolve().is_relative_to(run) or not path.is_file():
            raise ValueError(f"missing or external review input: {name}")
        is_log = path.name in {"run.log", "original-run.log"}
        with path.open("rb") as source:
            if path.suffix.lower() in {".png", ".jpg", ".jpeg"} or is_log:
                self.hashes[name] = file_digest(source)
                if not is_log:
                    self.figures.append(path)
                    return
                source.seek(0)
                data = source.read(LOG_EXCERPT_BYTES)
                size = path.stat().st_size
                if size > len(data):
                    n = LOG_EXCERPT_BYTES // 2
                    source.seek(-n, os.SEEK_END)
                    omitted = size - 2 * n
                    data = data[:n] + f"\n[{omitted} middle bytes omitted from reviewer input]\n".encode() + source.read(n)
            else:
                data = source.read()
                self.hashes[name] = digest(data)
        text = data.decode("utf-8", errors="replace" if is_log else "strict")
        if not text.strip():
            if path.name.removeprefix("original-") in {"preflight.md", "run.log", "results.md"}:
                text = "[This file is empty. It supplies no evidence.]"
            else:
                raise ValueError(f"empty review input: {name}")
        self.documents[name] = text

    def revision(self) -> str:
        return digest(json_bytes(self.hashes))


def dependency_map(text: str, order: list[str]) -> dict[str, list[str]]:
    graph = json.loads(text)
    if not isinstance(graph, dict) or set(graph) != set(order):
        raise ValueError(f"{DEPENDENCIES} must name every planned comparison")
    for index, name in enumerate(order):
        prior = string_list(graph[name], f"{DEPENDENCIES} prerequisites for {name}")
        if any(dep not in order[:index] for dep in prior) or len(set(prior)) != len(prior):
            raise ValueError(f"{name} prerequisites must name distinct earlier comparisons")
    return graph


def packet(run: Path, phase: str) -> Packet:
    state = read_frontmatter(run / "state.md")
    mode = state.get("mode")
    if mode is None and phase in {"evidence", "presentation"}:
        state["mode"] = "unknown (historical run)"
    elif mode not in {"interactive", "autonomous"}:
        raise ValueError("state.md must record mode interactive or autonomous")
    identity = {k: state[k] for k in ("run_id", "mode", "topic", "compute_profile") if k in state}
    identity.setdefault("run_id", run.name)
    p = Packet({"study": json_bytes(identity).decode()}, {"study": digest(json_bytes(identity))}, [])
    optional = ["topic.txt", "followup-context.md", "prior/success-criteria.md"]
    required = []
    dirs = sorted(d for d in (run / "experiments").glob("exp-*") if d.is_dir())
    completed = [d for d in dirs if (d / "results.md").is_file()]
    if phase == "plan":
        required.extend(["method-spec.md", "success-criteria.md"])
        p.add(run, "methods-order.json")
        order = string_list(json.loads(p.documents["methods-order.json"]), "methods-order.json")
        if (not order or len(set(order)) != len(order) or
                set(order) != {d.name for d in dirs} or
                any(not re.fullmatch(r"exp-[A-Za-z0-9_-]+", item) for item in order)):
            raise ValueError("methods-order.json must name every current experiment directory exactly once in execution order")
        required.extend(f"experiments/{item}/plan.md" for item in order)
        if (run / DEPENDENCIES).is_file():
            p.add(run, DEPENDENCIES)
            dependency_map(p.documents[DEPENDENCIES], order)
        amendment = current_amendment(run)
        if amendment:
            experiment = amendment["experiment"]
            plan = f"experiments/{experiment}/plan.md"
            history = history_for(run, amendment)
            previous = history / "plans" / experiment / "plan.md"
            if experiment not in order or (run / plan).read_bytes() == previous.read_bytes():
                raise ValueError("the amended prerequisite needs a revised plan")
            original_criteria = history / "success-criteria.md"
            if not original_criteria.is_file():
                raise ValueError("the archived original success criteria are missing")
            if original_criteria.read_bytes() != (run / "success-criteria.md").read_bytes():
                raise ValueError("a methods amendment must retain the original success criteria")
            required.extend([REQUEST, "fresh-lockbox-plan.md"])
        optional.extend(["literature/synthesis.md", "novelty-assessment.md", "challenge/kb-lessons.md", "tool-check.md"])
    if phase == "evidence":
        if not completed:
            raise ValueError("no completed experiment to review")
        optional.extend(["method-spec.md", "success-criteria.md", "methods-order.json"])
        amendment = current_amendment(run)
        if amendment:
            history = history_for(run, amendment).relative_to(run)
            experiment = f"experiments/{amendment['experiment']}"
            optional.extend([REQUEST, "fresh-lockbox-plan.md", str(history / "run-outcome.json"),
                             str(history / experiment / "results.md")])
            result = run / experiment / "results.md"
            provenance = f"{experiment}/lockbox-provenance.md"
            if result.is_file() and parse_verdict(result.read_text()) in VALID_VERDICTS:
                required.append(provenance)
            else:
                optional.append(provenance)
        optional.extend(str((d / "plan.md").relative_to(run)) for d in dirs)
        for directory in completed:
            marker = directory / "started"
            if not marker.is_file() or not marker.stat().st_size:
                continue
            try:
                approval_path = verified_dispatch(run, directory.name, marker)
                summary = f"Verified prospective dispatch for {directory.name}."
                optional.extend(str(path.relative_to(run)) for path in (marker, approval_path))
            except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
                summary = f"Scoped dispatch for {directory.name} could not be verified: {error}"
            key = f"dispatch provenance: {directory.name}"
            p.documents[key] = summary
            p.hashes[key] = digest(summary.encode())
        # A missing or stale design precludes new execution. The same condition
        # is a finding for a retrospective audit of existing observations.
        try:
            actor = "human" if mode == "interactive" else "auto"
            plan, approval_path = approval_target(run, packet(run, "plan"))
            plan_revision = plan.revision()
            approval = checked_approval(run, plan_revision, actor, approval_path)
            provenance = f"Recorded methods decision: {approval['reviews'][0]['decision']}."
            if revision_request_at_cap(run, "approval", plan_revision, approval["reviews"][0]):
                provenance += (" The automatic approver still asked for revision in its last round (the round cap). "
                               "This reviewed revision was admitted with its open findings as limitations. "
                               "Assess the retained results against their recorded methods and prerequisites.")
            p.add(run, str(approval_path.relative_to(run)))
        except (FileNotFoundError, ValueError) as error:
            provenance = f"Prospective agreement cannot be verified: {error}"
        p.documents["design provenance"] = provenance
        p.hashes["design provenance"] = digest(provenance.encode())
        for d in completed:
            for name in ("results.md", "preflight.md", "run.log"):
                relative = str((d / name).relative_to(run))
                if (run / relative).is_file():
                    required.append(relative)
                else:
                    p.documents[relative] = "[Missing from this run; the corresponding checks cannot be verified.]"
        optional.extend(f"{MEASUREMENT_REPAIR_DIR}/{name}" for name in (
            "experiment", "methods-revision", "original-results.md", "original-preflight.md",
            "original-run.log", "original-audit.md", "results.md", "preflight.md", "run.log",
        ))
        optional.extend(str(f.relative_to(run)) for f in sorted(run.glob("prior/experiments/exp-*/results.md")))
    if phase == "presentation":
        if completed:
            p = packet(run, "evidence")
            critique = receipt_path(run, "evidence", p.revision())
            if critique.exists():
                p.add(run, str(critique.relative_to(run)))
            else:
                p.documents["evidence review"] = "[No independent critique is recorded for these exact evidence inputs.]"
        if not any((run / name).is_file() for name in DRAFTS):
            raise ValueError("no briefing, next steps or paper to review")
        optional.extend([*DRAFTS, "rethink-rationale.md", "methods-stop.md", "audit/results-audit.md", "success-criteria.md"])
        optional.extend(str(path.relative_to(run)) for path in sorted(run.glob("paper/sections/*.tex")))
        if (run / "briefing.md").is_file() or (run / "paper/paper.tex").is_file() or (run / "review-figures.json").exists():
            p.add(run, "review-figures.json")
            manifest = json.loads(p.documents["review-figures.json"])
            if not isinstance(manifest, dict):
                raise ValueError("review-figures.json must contain figures and reason")
            figures = string_list(manifest.get("figures"), "review-figures.json figures")
            if not figures and not (isinstance(manifest.get("reason"), str) and manifest["reason"].strip()):
                raise ValueError("give a reason for omitting a headline figure in review-figures.json")
            for name in figures:
                if Path(name).is_absolute() or Path(name).suffix.lower() not in {".jpg", ".jpeg", ".png"}:
                    raise ValueError(f"expected a run-relative PNG/JPEG figure: {name}")
                p.add(run, name)
    for name in required + [n for n in optional if (run / n).is_file()]:
        if name not in p.hashes:
            p.add(run, name)
    return p


@dataclass
class ReviewSettings:
    """The reviewer CLI and model, and the round cap of a capped stage's cycle."""
    binary: str
    model: str
    effort: str
    max_rounds: int


def settings(run: Path) -> ReviewSettings:
    keys = ["RESEARCHER_CODEX_BIN", MODEL_KEY, EFFORT_KEY, ROUNDS_KEY]
    environment = os.environ.copy()
    if (run / RUN_CONFIG_FILE).is_file():
        saved = json.loads((run / RUN_CONFIG_FILE).read_text())["settings"]
        for key in (MODEL_KEY, EFFORT_KEY, ROUNDS_KEY):
            if saved.get(key):
                environment[key] = saved[key]
    result = subprocess.run([ROOT / "scripts/config.sh", *keys], env=environment, text=True,
                            stdout=subprocess.PIPE, check=True)
    binary, model, effort, rounds = result.stdout.splitlines()
    if not re.fullmatch(r"[1-9][0-9]*", rounds):
        raise ValueError(f"{ROUNDS_KEY} must be a whole number of at least 1, got {rounds!r}")
    return ReviewSettings(binary, model, effort, int(rounds))


def check_report(report: dict) -> None:
    """A stored review's decision, summary and findings. Receipts recorded before the
    review ledger give findings as plain text; verify still reads them."""
    if report.get("decision") not in EXIT or not isinstance(report.get("summary"), str) or not report["summary"].strip():
        raise ValueError("invalid review decision or missing summary")
    findings = report.get("findings")
    if not isinstance(findings, list) or not all(
            (isinstance(f, str) and f.strip()) or (isinstance(f, dict) and RECEIPT_FINDING_KEYS <= set(f))
            for f in findings):
        raise ValueError("review findings: expected ledger findings, or text in a receipt that predates them")


# The Codex features that would give a reviewer tools, agents or side effects. A review
# switches off each one its CLI release has; an older release lacks some (Codex 0.145.0 has
# no view_image) and refuses to disable a feature it does not have. Every release has the
# shell and agent features, so a listing without them is misread, and no review runs on it.
REVIEWER_FEATURES_OFF = ("multi_agent", "multi_agent_v2", "shell_tool", "unified_exec",
                         "apps", "plugins", "hooks", "goals", "view_image")
REVIEWER_FEATURES_EVERY_RELEASE = ("multi_agent", "shell_tool", "unified_exec")


def cli_features(binary: str) -> set[str]:
    """The feature names the Codex CLI `binary` has: the first column of `features list`."""
    listing = subprocess.run([binary, "features", "list"], text=True, stdout=subprocess.PIPE, check=True,
                             stdin=subprocess.DEVNULL, timeout=60).stdout
    names = {line.split()[0] for line in listing.splitlines() if line.strip()}
    missing = [name for name in REVIEWER_FEATURES_EVERY_RELEASE if name not in names]
    if missing:
        raise ValueError(f"{binary} features list does not name {', '.join(missing)}, "
                         "so the reviewer's tools could not be switched off")
    return names


def review(prompt_name: str, p: Packet, config: ReviewSettings, schema: dict, context: list[str]) -> dict:
    """One reviewer's raw response to packet `p`, with the call's model, time and usage.
    `context` holds the prompt's review stage, round and ledger sections."""
    role_dir = ROOT / "agents" if prompt_name in ROLES else TEMPLATES
    prompt = "\n\n".join([(role_dir / f"{prompt_name}.md").read_text(), (TEMPLATES / "instructions.md").read_text(),
                          (ROOT / "docs/SCIENTIFIC-REPORTING.md").read_text(), *context,
                          "Study materials (JSON keyed by source path):", json_bytes(p.documents).decode()])
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="researcher-review-") as temp:
        work = Path(temp)
        answer = work / "answer.json"
        schema_file = work / "verdict.schema.json"
        schema_file.write_text(json.dumps(schema))
        args = [config.binary, "--ask-for-approval", "never", "exec", "--ephemeral", "--ignore-user-config",
                "--skip-git-repo-check", "--cd", str(work), "--sandbox", "read-only",
                "--model", config.model, "-c", f"model_reasoning_effort={json.dumps(config.effort)}",
                "-c", 'web_search="disabled"', "--json",
                "--output-schema", str(schema_file), "--output-last-message", str(answer)]
        known = cli_features(config.binary)
        absent = [feature for feature in REVIEWER_FEATURES_OFF if feature not in known]
        if absent:
            log(f"The reviewer CLI has no feature {', '.join(absent)} to switch off")
        for feature in REVIEWER_FEATURES_OFF:
            if feature in known:
                args.extend(["--disable", feature])
        for figure in p.figures:
            args.extend(["--image", str(figure)])
        log(f"Reviewing {prompt_name} with {config.model} ({config.effort})")
        # Only the last message and usage totals are retained; no tool transcript is published.
        with tempfile.TemporaryFile(mode="w+") as events:
            subprocess.run([*args, "-"], input=prompt, text=True, cwd=work, stdout=events, check=True)
            events.seek(0)
            usage = [event["usage"] for line in events if line.strip()
                     for event in [json.loads(line)] if event.get("type") == "turn.completed" and "usage" in event]
        response = json.loads(answer.read_text())
    return {"model": config.model, "reasoning": config.effort, "elapsed_seconds": round(time.monotonic() - start, 2),
            "usage": usage, "response": response}


def input_changes(run: Path, stage: str, ledger: Ledger, hashes: dict[str, str]) -> tuple[str | None, set[str] | None]:
    """The certified range of the stage's next round: for its reviewer, which reviewed
    inputs changed since the round of this stage (in any cycle) that last reviewed
    them; and the set of inputs a new blocking finding may concern, those changed or
    not yet reviewed at this stage (None on the stage's first round)."""
    seen: dict[str, str] = {}
    last: dict[str, str] = {}
    for entry in ledger.rounds:   # run_action writes each round's receipt before the ledger records it
        last = json.loads(receipt_path(run, stage, entry["revision"]).read_text())["inputs"]
        seen.update(last)
    if not seen:
        return None, None
    changes = {"changed": sorted(name for name in hashes if name in seen and seen[name] != hashes[name]),
               "added": sorted(set(hashes) - set(seen)), "removed": sorted(set(last) - set(hashes)),
               "unchanged": sorted(name for name in hashes if seen.get(name) == hashes[name])}
    text = (f"Reviewed inputs compared with the round of this stage that last reviewed each (JSON): "
            f"{json.dumps(changes)}. An earlier round reviewed the unchanged ones: a new finding blocks only when "
            "one of its sources is changed or added, or when it reopens a settled finding.")
    return text, set(changes["changed"]) | set(changes["added"])


def commission(stage: str, actor: str, run: Path, p: Packet, config: ReviewSettings, ledger: Ledger,
               new_cycle: str | None) -> list[dict]:
    """Run one review round of `stage` on `p`, record it in `ledger`, and return its reports."""
    roles = ROLES if stage == "plan" else (actor if stage == "approval" else stage,)
    prompt_names = dict(zip(roles, ROLES if stage == "plan" else (stage,)))
    unanswered = ledger.unanswered()
    if unanswered:
        log(f"WARNING: no hub response recorded for open blocking findings: {', '.join(unanswered)}")
    in_cycle = 1 if new_cycle else ledger.rounds_in_cycle() + 1
    header = (f"Review stage: {stage}. Ledger round {len(ledger.rounds) + 1}. At most {MAX_NEW_BLOCKING} of "
              "your new findings in this round can block, the first ones you list.")
    if stage in CAPPED_STAGES:
        header += f" Round {in_cycle} of at most {config.max_rounds} in this review cycle."
        if stage in LAST_ROUND and in_cycle >= config.max_rounds:
            header += " " + LAST_ROUND[stage]
    context = [header]
    settled_elsewhere = []
    for name in CONTEXT_STAGES[stage]:
        shown = ledger if name == stage else Ledger.load(run, name)
        if name != stage:
            settled_elsewhere.extend(shown.settled_ids())
        if shown.findings:
            context.append(f"Review ledger of the {name} stage (JSON):\n{shown.context()}")
    changes, changed = input_changes(run, stage, ledger, p.hashes)
    if changes:
        context.append(changes)
    sources = sorted(p.hashes)
    comparisons = sorted({m[1] for name in sources
                          if (m := re.fullmatch(r"experiments/(exp-[A-Za-z0-9_-]+)/(?:plan|results)\.md", name))})
    template = json.loads((TEMPLATES / "verdict.schema.json").read_text())

    def one(role: str) -> dict:
        return review(prompt_names[role], p, config,
                      ledger.response_schema(template, role, sources, settled_elsewhere, comparisons), context)

    if stage == "plan":
        with ThreadPoolExecutor(max_workers=len(ROLES)) as workers:
            calls = list(workers.map(one, roles))
    else:
        calls = [one(roles[0])]
    responses = [(role, ledger.check_response(role, call.pop("response"), sources, settled_elsewhere, comparisons))
                 for role, call in zip(roles, calls)]
    reports = []
    for (role, response), call, (findings, decided) in zip(
            responses, calls, ledger.record_round(p.revision(), responses, new_cycle, changed)):
        report = {"role": role, **call, "decision": decided, "summary": response["summary"], "findings": findings}
        if decided != response["decision"]:
            report["stated_decision"] = response["decision"]
        reports.append(report)
    blocking = [f["id"] for f in ledger.open_blocking()]
    demoted: dict[str, list[str]] = {}
    for r in reports:
        for f in r["findings"]:
            if f.get("demoted"):
                demoted.setdefault(f["demoted"], []).append(f["id"])
    log(f"{stage} ledger round {len(ledger.rounds)}: "
        + ", ".join(f"{r['role']} {r['decision']}" + (f" (stated {r['stated_decision']})" if "stated_decision" in r else "")
                    for r in reports)
        + f"; open blocking findings: {', '.join(blocking) or 'none'}")
    for reason, ids in demoted.items():
        log(f"Recorded as non-blocking, although the reviewer marked them blocking ({reason}): {', '.join(ids)}")
    if stage in CAPPED_STAGES and in_cycle >= config.max_rounds:
        log(f"NOTE: this was the last round of the {stage} review cycle. Take the stage's exit on this revision "
            "without editing its inputs (docs/WORKFLOW.md, Review Ledger).")
    return reports


def named(findings: list[dict]) -> str:
    """Findings as "id (title); ...", or "none"."""
    return "; ".join(f"{f['id']} ({f['title']})" for f in findings) or "none"


def round_cap_reached(ledger: Ledger, cap: int) -> int:
    last = ledger.rounds[-1]["revision"]
    listing = named(ledger.open_blocking())
    if ledger.stage == "approval":
        then = (f"Restore the plan to that revision from the methods of reviews/plan/{last}.json and run "
                "approve-auto again: it returns that round's decision (docs/WORKFLOW.md, Step 8).")
    else:
        then = ("Take this stage's exit (docs/WORKFLOW.md, Review ledger); start a new cycle with --new-cycle "
                "REASON only on a decision by Titus or the automatic approver.")
    log(f"{ledger.stage} review: round cap reached ({cap} rounds in cycle {ledger.cycle()}), so no review ran. "
        f"Open blocking findings: {listing}. Last reviewed revision: {last}. {then}")
    print(last)
    return ROUND_CAP_EXIT


def approver_cycle_reason(approval_round: int) -> str:
    """Why the plan's next review cycle starts when the automatic approver asks for a revision."""
    return f"the automatic approver requested a revision (approval round {approval_round})"


def at_round_cap(run: Path, stage: str, revision: str) -> bool:
    """Whether `revision` is the one the last round of `stage` reviewed, in a cycle
    that has had RESEARCHER_MAX_REVIEW_ROUNDS rounds."""
    ledger = Ledger.load(run, stage)
    return bool(ledger.rounds) and not ledger.pending_cycle and latest_at_cap(ledger.rounds, revision, settings(run).max_rounds)


def latest_at_cap(rounds: list[dict], revision: str, limit: int) -> bool:
    if not rounds or rounds[-1]["revision"] != revision:
        return False
    return sum(r["cycle"] == rounds[-1]["cycle"] for r in rounds) >= limit


def revision_request_at_cap(run: Path, stage: str, revision: str, review: dict) -> bool:
    return (stage in CAP_EXIT_STAGES and review["decision"] == "revise"
            and (stage != "approval" or review["role"] == "auto") and at_round_cap(run, stage, revision))


def receipt_path(run: Path, phase: str, revision: str) -> Path:
    return run / REVIEWS / phase / f"{revision}.json"


def receipt_stage(name: str) -> str | None:
    """The stage of a packet input that is a review receipt (REVIEWS/<stage>/...), or None for any other input."""
    parts = Path(name).parts
    return parts[1] if len(parts) > 2 and parts[0] == REVIEWS else None


def reviewed_draft(run: Path, p: Packet) -> tuple[str, list[str]]:
    """The presentation revision whose review covers the draft of packet `p`, and the
    review receipts in `p` added or changed since that review. A receipt of `p`'s own
    revision covers it. Failing that, at the round cap, the last round's does when
    `p` differs from what that round read only in receipts this helper wrote (inputs
    under reviews/, such as an evidence round recorded at release): the draft is the
    one the reader read, and those receipts are what it did not see."""
    revision = p.revision()
    ledger = Ledger.load(run, "presentation")
    if (receipt_path(run, "presentation", revision).is_file() or not ledger.rounds
            or not at_round_cap(run, "presentation", ledger.rounds[-1]["revision"])):
        return revision, []
    last = ledger.rounds[-1]["revision"]
    read = json.loads(receipt_path(run, "presentation", last).read_text())["inputs"]

    def material(hashes: dict[str, str]) -> dict[str, str]:
        return {name: value for name, value in hashes.items() if receipt_stage(name) is None}

    if material(read) != material(p.hashes):
        return revision, []
    return last, sorted(name for name, value in p.hashes.items()
                        if receipt_stage(name) is not None and read.get(name) != value)


def approval_target(run: Path, plan: Packet, requested: str | None = None) -> tuple[Packet, Path]:
    revision = plan.revision()
    path = receipt_path(run, "approval", revision)
    study = json.loads(plan.documents["study"])
    if study["mode"] != "interactive" or requested == revision or (requested is None and path.is_file()):
        return plan, path

    # An automatic-to-human handoff may name the existing panel. Recompute
    # its revision from the current plan with only the workflow mode changed.
    study["mode"] = "autonomous"
    data = json_bytes(study)
    offered = Packet({**plan.documents, "study": data.decode()},
                     {**plan.hashes, "study": digest(data)}, plan.figures)
    offered_revision = offered.revision()
    handoff = receipt_path(run, "approval", offered_revision).with_suffix(".human.json")
    if requested == offered_revision or (requested is None and handoff.is_file()):
        return offered, handoff
    return plan, path


def checked_approval(run: Path, revision: str, actor: str, path: Path) -> dict:
    panel = receipt_path(run, "plan", revision)
    reviewed = load_receipt(panel, revision, ROLES)
    saved = load_receipt(path, revision, (actor,))
    if saved.get("panel_digest") != digest(panel.read_bytes()):
        raise ValueError("approval does not match the recorded independent critiques")
    methods = reviewed.get("methods", {})
    if REQUEST in methods:
        target = json.loads(methods[REQUEST])["experiment"]
        reason = prospective_approval_error(saved, target, json.loads(methods["methods-order.json"]))
        if reason:
            raise ValueError(reason)
    return saved


def prospective_approval_error(approval: dict, name: str, order: list[str]) -> str | None:
    earlier = approval.get("results_already_present")
    if (not isinstance(earlier, list) or any(item not in order for item in earlier)
            or len(set(earlier)) != len(earlier)):
        return "methods approval lacks a valid prior-results record"
    if name in earlier:
        return "the original experiment lacks prospective approval"
    return None


def comparison_closure(graph: dict, name: str) -> set[str]:
    closure = {name}
    pending = [name]
    while pending:
        for prerequisite in graph[pending.pop()]:
            if prerequisite not in closure:
                closure.add(prerequisite)
                pending.append(prerequisite)
    return closure


def scoped_inputs(inputs: dict, graph: dict, name: str) -> tuple[set[str], dict]:
    closure = comparison_closure(graph, name)
    excluded = {f"experiments/{item}/plan.md" for item in set(graph) - closure}
    return closure, {key: value for key, value in inputs.items() if key not in excluded}


def prerequisite_hashes(run: Path, names: set[str]) -> dict:
    return {str(path.relative_to(run)): digest(path.read_bytes())
            for name in sorted(names) for file in ("results.md", "preflight.md")
            for path in (run / "experiments" / name / file,)}


def mark_started(directory: Path, record: dict | None = None) -> None:
    if (directory / "results.md").exists():
        raise ValueError(f"{directory.name} already has results")
    with (directory / "started").open("x") as marker:
        if record is not None:
            marker.write(json.dumps(record, sort_keys=True) + "\n")
            marker.flush()
            os.fsync(marker.fileno())


def approval_inputs(inputs: dict, study: str, path: Path) -> dict:
    if path.name.endswith(".human.json"):
        offered = {**json.loads(study), "mode": "autonomous"}
        return {**inputs, "study": digest(json_bytes(offered))}
    return inputs


def record_dispatch(run: Path, plan: Packet, name: str, approval_path: Path) -> None:
    order = json.loads(plan.documents["methods-order.json"])
    graph = dependency_map(plan.documents[DEPENDENCIES], order)
    current, _ = approval_target(run, plan)
    closure, inputs = scoped_inputs(current.hashes, graph, name)
    record = {
        "comparison": name, "reviewed_revision": current.revision(),
        "approval_file": approval_path.name, "inputs": inputs, "study": current.documents["study"],
        "prerequisites": prerequisite_hashes(run, closure - {name}),
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    approval = json.loads(approval_path.read_text())["reviews"][0]
    if approval["decision"] == "revise":
        record["approval_round_limit"] = settings(run).max_rounds
    mark_started(run / "experiments" / name, record)


def verified_dispatch(run: Path, name: str, marker: Path) -> Path:
    record = json.loads(marker.read_text())
    filename = record["approval_file"]
    revision = record["reviewed_revision"]
    if (record["comparison"] != name or not re.fullmatch(r"[0-9a-f]{64}", revision)
            or not re.fullmatch(r"[0-9a-f]{64}(?:\.human)?\.json", filename)):
        raise ValueError("invalid scoped dispatch identity")
    reviewed = load_receipt(receipt_path(run, "plan", revision), revision, ROLES)
    order = json.loads(reviewed["methods"]["methods-order.json"])
    graph = dependency_map(reviewed["methods"][DEPENDENCIES], order)
    closure, reviewed_inputs = scoped_inputs(reviewed["inputs"], graph, name)
    approval_path = run / REVIEWS / "approval" / filename
    actor = json.loads(approval_path.read_text())["reviews"][0]["role"]
    if actor not in {"auto", "human"}:
        raise ValueError("invalid scoped approval actor")
    approved = checked_approval(run, filename.split(".", 1)[0], actor, approval_path)
    _, approved_inputs = scoped_inputs(approved["inputs"], graph, name)
    study = record["study"]
    review = approved["reviews"][0]
    admitted = review["decision"] == "approve"
    started = datetime.fromisoformat(record["started_at"])
    if review["decision"] == "revise" and actor == "auto" and revision == approved["revision"]:
        # Reconstruct the approval cycle at launch. Later rounds and configuration
        # changes govern new dispatches and leave this observation's history intact.
        limit = record["approval_round_limit"]
        ledger = Ledger.load(run, "approval")
        rounds = [r for r in ledger.rounds if datetime.fromisoformat(r["recorded_at"]) <= started]
        admitted = (type(limit) is int and limit > 0 and latest_at_cap(rounds, revision, limit)
                    and rounds[-1]["decisions"].get("auto") == "revise")
    if (not admitted or prospective_approval_error(approved, name, order)
            or datetime.fromisoformat(approved["recorded_at"]) > started
            or record["inputs"] != reviewed_inputs or digest(study.encode()) != reviewed_inputs["study"]
            or approval_inputs(reviewed_inputs, study, approval_path) != approved_inputs
            or record["prerequisites"] != prerequisite_hashes(run, closure - {name})):
        raise ValueError("scoped dispatch does not match its approved inputs or current prerequisite evidence")
    return approval_path


@dataclass(frozen=True)
class Eligibility:
    """The comparisons of methods-order.json that may start now, each with the approval
    receipt that admits it, and every other one with why it may not and what would clear that."""
    eligible: dict[str, Path]
    blocked: dict[str, str]


def disputed_comparisons(ledgers, order: list[str]) -> dict[str, list[tuple[str, str]]]:
    """Each comparison an open blocking finding of `ledgers` concerns, with the stage and id of
    each such finding. A finding scoped to the whole study, or to an unknown comparison, concerns them all."""
    disputed: dict[str, list[tuple[str, str]]] = {}
    for ledger in ledgers:
        for finding in ledger.open_blocking():
            scope = comparison_scope(finding)
            for name in scope if set(scope) <= set(order) else order:
                disputed.setdefault(name, []).append((ledger.stage, finding["id"]))
    return disputed


def dispute_reason(disputed: dict[str, list[tuple[str, str]]], order: list[str], closure: set[str],
                   name: str) -> str | None:
    """The open blocking findings that concern comparison `name` or a prerequisite in its `closure`, or None."""
    concerned = [item for item in order if item in closure and item in disputed]
    if not concerned:
        return None
    findings = list(dict.fromkeys(finding for item in concerned for finding in disputed[item]))
    stages = list(dict.fromkeys(stage for stage, _ in findings))
    ids = ", ".join(finding_id for _, finding_id in findings)
    prerequisites = [item for item in concerned if item != name]
    if not prerequisites:
        target = name
    elif name in concerned:
        target = f"{name} and its prerequisite{'s' if len(prerequisites) > 1 else ''} {', '.join(prerequisites)}"
    else:
        target = f"{', '.join(prerequisites)}, which {name} depends on"
    if len(findings) == 1:
        return (f"open blocking {stages[0]} finding {ids} concerns {target}; answer it with `methods_review.py "
                f"respond`, and it stops blocking once a later {stages[0]} round resolves it")
    return (f"open blocking {' and '.join(stages)} findings {ids} concern {target}; answer them with `methods_review.py "
            f"respond`, and they stop blocking once a later {' or '.join(stages)} round resolves them")


def prerequisite_gaps(run: Path) -> dict[str, str | None]:
    """Each experiment of the run with what it lacks to count as a passed prerequisite, or None when it
    counts: a PASS with a clean pre-flight and, for the prerequisite of a methods amendment, lockbox provenance."""
    gaps: dict[str, str | None] = {}
    for entry in scan_experiments(run):
        if entry["verdict"] in ("MISSING", "PLANNED"):
            gap = "has no results.md"
        elif entry["verdict"] != "PASS":
            gap = f"has verdict {entry['verdict']}, not PASS" + (f" ({entry['note']})" if entry["note"] else "")
        elif entry["preflight"] == "missing":
            gap = "has no preflight.md"
        elif entry["preflight"] == "unreadable":
            gap = "has a preflight.md with no readable check row"
        elif entry["preflight"] != "ok":
            gap = f"failed pre-flight checks {', '.join(entry['preflight_failed'])}"
        else:
            gap = None
        gaps[entry["id"]] = gap
    amendment = current_amendment(run)
    if amendment and amendment["experiment"] in gaps and gaps[amendment["experiment"]] is None:
        provenance = run / "experiments" / amendment["experiment"] / "lockbox-provenance.md"
        if not provenance.is_file() or not provenance.read_text().strip():
            gaps[amendment["experiment"]] = "has no lockbox-provenance.md, which its methods amendment requires"
    return gaps


def passed_prerequisites(run: Path) -> set[str]:
    return {name for name, gap in prerequisite_gaps(run).items() if gap is None}


def prerequisite_reason(gaps: dict[str, str | None], order: list[str], closure: set[str], name: str) -> str | None:
    """What the prerequisites in the `closure` of comparison `name` lack, or None when every one has passed."""
    unmet = [f"prerequisite {item} {gaps[item]}" for item in order if item in closure - {name} and gaps[item]]
    if not unmet:
        return None
    return "; ".join(unmet) + " (a prerequisite needs a results.md with verdict PASS and a preflight.md with no failed check)"


def changed_plans_reason(changed: set[str], order: list[str], closure: set[str]) -> str | None:
    """The comparisons in `closure` whose plan is among the `changed` inputs, or None."""
    plans = [item for item in order if item in closure and f"experiments/{item}/plan.md" in changed]
    if not plans:
        return None
    return f"the plan{'s' if len(plans) > 1 else ''} of {', '.join(plans)} changed since the earlier approved revision"


def eligible_comparisons(run: Path, plan: Packet) -> Eligibility:
    """Read the run's review receipts, ledgers and prerequisite results to decide which comparisons may start.

    Each eligible comparison maps to the approval receipt that admits it, and every other one to the reason
    it may not. A study-wide reason applies to every comparison."""
    order = json.loads(plan.documents["methods-order.json"])
    graph = dependency_map(plan.documents[DEPENDENCIES], order)
    ledgers = {stage: Ledger.load(run, stage) for stage in ("plan", "approval", "evidence")}

    def everywhere(reason: str) -> Eligibility:
        return Eligibility({}, dict.fromkeys(order, reason))

    stops = []
    for stage, ledger in ledgers.items():
        stopped = [role for role, decided in (ledger.rounds[-1]["decisions"] if ledger.rounds else {}).items()
                   if decided == "stop"]
        if stopped:
            stops.append(f"the last {stage} review round decided stop ({', '.join(stopped)}); "
                         f"no comparison starts until a later {stage} round decides otherwise")
    if stops:
        return everywhere("; ".join(stops))
    actor = "human" if json.loads(plan.documents["study"])["mode"] == "interactive" else "auto"
    current, path = approval_target(run, plan)
    current_revision = current.revision()
    approval = checked_approval(run, current_revision, actor, path) if path.is_file() else None

    gaps = prerequisite_gaps(run)
    closure = {name: comparison_closure(graph, name) for name in order}

    def admitted(receipt: dict, receipt_file: Path, disputed: dict, changed: set[str]) -> Eligibility:
        """The comparisons the approval `receipt` admits, and why it admits no other."""
        eligible, blocked = {}, {}
        for name in order:
            reasons = [reason for reason in (
                prerequisite_reason(gaps, order, closure[name], name),
                prospective_approval_error(receipt, name, order),
                dispute_reason(disputed, order, closure[name], name),
                changed_plans_reason(changed, order, closure[name]),
            ) if reason]
            if reasons:
                blocked[name] = "; ".join(reasons)
            else:
                eligible[name] = receipt_file
        return Eligibility(eligible, blocked)

    if approval and (approval["reviews"][0]["decision"] == "approve"
                     or revision_request_at_cap(run, "approval", current_revision, approval["reviews"][0])):
        return admitted(approval, path, disputed_comparisons([ledgers["evidence"]], order), set())
    who = "Titus's" if actor == "human" else "the automatic"
    if approval and approval["reviews"][0]["decision"] != "revise":
        return everywhere(f"{who} approval of the current methods revision decided "
                          f"{approval['reviews'][0]['decision']}, which admits no comparison")
    # The current revision is not approved; an earlier approval may admit the comparisons it covers unchanged.
    if approval:
        unapproved = f"{who} approval of the current methods revision asks for revision"
        hint = "answer its blocking findings and revise the plan for another review round (WORKFLOW.md Steps 6 to 8)"
    elif actor == "human":
        unapproved = f"Titus has not approved the current methods revision {current_revision}"
        hint = "it needs his explicit approval (WORKFLOW.md Step 7)"
    else:
        unapproved = "the current methods revision has no automatic approval"
        hint = "run `methods_review.py approve-auto RUN` (WORKFLOW.md Step 8)"
    if current_amendment(run):
        return everywhere(f"{unapproved}, and during a methods amendment no earlier approval admits a comparison; {hint}")
    if not ledgers["plan"].rounds or ledgers["plan"].rounds[-1]["revision"] != current_revision:
        unreviewed = ("the last plan review round did not review it" if ledgers["plan"].rounds
                      else "the plan has no review round")
        return everywhere(f"{unapproved}, and {unreviewed}; run `methods_review.py plan RUN`")
    load_receipt(receipt_path(run, "plan", current_revision), current_revision, ROLES)
    if actor == "auto" and not approval:
        return everywhere(f"{unapproved}; {hint}")
    if actor == "auto" and (not ledgers["approval"].rounds
                            or ledgers["approval"].rounds[-1]["revision"] != current_revision):
        return everywhere(f"{unapproved}, and the last approval round did not review it; {hint}")

    disputed = disputed_comparisons(ledgers.values(), order)
    if not disputed:
        return everywhere(f"{unapproved}; {hint}")

    approvals = []
    for candidate_path in sorted((run / REVIEWS / "approval").glob("*.json")):
        if not re.fullmatch(r"[0-9a-f]{64}(?:\.human)?\.json", candidate_path.name):
            continue
        revision = candidate_path.name.split(".", 1)[0]
        if revision == current_revision:
            continue
        raw = json.loads(candidate_path.read_text())
        if [entry["role"] for entry in raw["reviews"]] != [actor]:
            continue
        prior = checked_approval(run, revision, actor, candidate_path)
        if prior["reviews"][0]["decision"] == "approve":
            approvals.append((prior, candidate_path))
    if not approvals:
        earlier = "Titus's approval" if actor == "human" else "an automatic approval"
        return everywhere(f"{unapproved}, and no earlier revision has {earlier}; {hint}")
    prior, prior_path = max(approvals, key=lambda entry: entry[0]["recorded_at"])
    prior_inputs = prior["inputs"]
    current_inputs = approval_inputs(current.hashes, current.documents["study"], prior_path)
    comparison_files = {f"experiments/{name}/plan.md" for name in order}
    all_inputs = set(prior_inputs) | set(current_inputs)
    changed = {name for name in all_inputs if prior_inputs.get(name) != current_inputs.get(name)}
    if changed - comparison_files:
        return everywhere(f"{unapproved}, and inputs other than comparison plans changed since the earlier approved "
                          f"revision ({', '.join(sorted(changed - comparison_files))}); {hint}")
    earlier = admitted(prior, prior_path, disputed, changed)
    return Eligibility(earlier.eligible, {name: f"{unapproved}, and the earlier approval does not admit {name}: {reason}"
                                          for name, reason in earlier.blocked.items()})


def check_comparisons(run: Path, experiment: str | None, start: bool) -> int:
    require_running_study(run)
    plan = packet(run, "plan")
    order = json.loads(plan.documents["methods-order.json"])
    if experiment is not None and experiment not in order:
        raise ValueError(f"unknown comparison {experiment}")
    if DEPENDENCIES not in plan.documents:
        if experiment is None:
            raise ValueError(f"partial execution needs {DEPENDENCIES}")
        rc = run_action("verify", run, None, None)
        if rc != 0:
            return rc
        amendment = current_amendment(run)
        if (amendment and experiment in order[order.index(amendment["experiment"]) + 1:]
                and amendment["experiment"] not in passed_prerequisites(run)):
            raise ValueError("the amended prerequisite needs a passing pre-flight and result with lockbox provenance")
        if start:
            mark_started(run / "experiments" / experiment)
        return 0
    eligibility = eligible_comparisons(run, plan)
    if experiment is None:
        finished = {name for name in order if (run / "experiments" / name / "results.md").is_file()}
        pending = [name for name in eligibility.eligible if name not in finished]
        if not pending:
            # One line per reason, naming the comparisons it holds back in plan order.
            held: dict[str, list[str]] = {}
            for name in order:
                held.setdefault("finished" if name in finished else eligibility.blocked[name], []).append(name)
            raise ValueError("no eligible unfinished comparison:"
                             + "".join(f"\n  {', '.join(names)}: {reason}" for reason, names in held.items()))
        print("\n".join(pending))
    elif experiment in eligibility.blocked:
        raise ValueError(f"comparison {experiment} is not eligible for dispatch: {eligibility.blocked[experiment]}")
    else:
        if start:
            record_dispatch(run, plan, experiment, eligibility.eligible[experiment])
        print(experiment)
    return 0


def require_running_study(run: Path) -> None:
    if (run / "methods-stop.md").exists():
        raise ValueError("a recorded study-wide stop blocks execution")


def finish_auto_review(run: Path) -> int:
    """Read the approval ledger and verify the reviewed design before Step 9.

    Reuse the final receipt or call the automatic reviewer and record its decision.
    Return ROUND_CAP_EXIT when the final revision request admits the current plan.
    """
    if read_frontmatter(run / "state.md").get("mode") != "autonomous" or (run / "methods-stop.md").exists():
        return 0
    ledger = Ledger.load(run, "approval")
    limit = settings(run).max_rounds
    rounds = ledger.rounds_in_cycle()
    if rounds < limit - 1 or not (run / REVIEWS / "plan").is_dir():
        return 0
    revision = packet(run, "plan").revision()
    if not receipt_path(run, "plan", revision).is_file():
        return 0
    if rounds >= limit and not latest_at_cap(ledger.rounds, revision, limit):
        return 0
    for stage in (ledger, Ledger.load(run, "plan"), Ledger.load(run, "evidence")):
        if stage.rounds and "stop" in stage.rounds[-1]["decisions"].values():
            return 0
    # All non-cap decisions return to the ordinary Step 8 writer, which reuses
    # this receipt. No extra reviewer or extra round is commissioned.
    if run_action("approve-auto", run, None, None) != ROUND_CAP_EXIT:
        return 0
    if run_action("verify", run, None, None) != 0:
        raise ValueError("the final automatic revision request does not cover the current methods")
    return ROUND_CAP_EXIT


def run_action(action: str, run: Path, approved_revision: str | None, new_cycle: str | None) -> int:
    if action == "verify":
        require_running_study(run)
    phase = {"approve-auto": "approval", "approve-human": "approval", "verify": "approval"}.get(
        action, action.removeprefix("verify-"))
    source_phase = "plan" if phase == "approval" else phase
    p = packet(run, source_phase)
    source_revision = p.revision()
    mode = json.loads(p.documents["study"])["mode"]
    actor = "human" if mode == "interactive" else "auto"
    late: list[str] = []
    if phase == "approval":
        p, path = approval_target(run, p, approved_revision)
        rev = p.revision()
    else:
        # At the reader's cap, review receipts recorded since its last round leave the draft it read.
        rev, late = (reviewed_draft(run, p) if phase == "presentation" and not new_cycle
                     else (source_revision, []))
        path = receipt_path(run, phase, rev)
    amendment = current_amendment(run) if phase == "approval" else None
    if amendment and not path.is_file():
        target = run / "experiments" / amendment["experiment"]
        if (target / "started").exists() or (target / "results.md").exists():
            raise ValueError("the amended prerequisite already started without prospective approval")
    if action == "approve-human" and (actor != "human" or approved_revision != rev):
        raise ValueError("explicit human approval must name the current reviewed revision in interactive mode")
    if action == "approve-auto" and actor != "auto":
        raise ValueError("auto approval requires autonomous mode")

    if phase == "approval":
        panel_file = receipt_path(run, "plan", rev)
        panel = load_receipt(panel_file, rev, ROLES)
        p.documents["independent critiques"] = json_bytes(panel["reviews"]).decode()
    if action.startswith("verify") or path.is_file():
        saved = (checked_approval(run, rev, actor, path) if phase == "approval"
                 else load_receipt(path, rev, ROLES if phase == "plan" else (phase,)))
        reviews = saved["reviews"]
        decision = reviews[0]["decision"]
        if new_cycle:
            raise ValueError(f"a receipt already covers revision {rev}; a new cycle starts on a revision not yet reviewed")
        if not action.startswith("verify") and action != "approve-human":
            note_cached(run, phase, rev)
    else:
        ledger = None
        if action == "approve-human":
            reviews = [{"role": "human", "decision": "approve", "summary": "Explicit approval of this revision.", "findings": []}]
        else:
            config = settings(run)
            ledger = Ledger.load(run, phase)
            if phase in CAPPED_STAGES and not new_cycle and ledger.rounds_in_cycle() >= config.max_rounds:
                return round_cap_reached(ledger, config.max_rounds)
            if phase == "plan":
                check_plan_length(p)
            reviews = commission(phase, actor, run, p, config, ledger, new_cycle)
            if (phase == "approval" and reviews[0]["decision"] == "revise"
                    and ledger.rounds_in_cycle() < config.max_rounds):
                # The approver's request for a revision is the decision that starts the plan's next cycle.
                plan = Ledger.load(run, "plan")
                plan.arm_cycle(approver_cycle_reason(len(ledger.rounds)))
                plan.save()
        if packet(run, source_phase).revision() != source_revision:
            raise ValueError("review inputs changed during review; rerun on the current revision")
        record = {"revision": rev, "inputs": p.hashes, "reviews": reviews,
                  "recorded_at": datetime.now(timezone.utc).isoformat()}
        if phase == "plan":
            # Preserve the version Titus or the automatic approver could authorize.
            # Literature, wiki lessons and prior discussions are fingerprinted only.
            bound = {DEPENDENCIES, "methods-order.json", "method-spec.md", "success-criteria.md", "prior/success-criteria.md",
                     REQUEST, "fresh-lockbox-plan.md"}
            record["methods"] = {name: text for name, text in p.documents.items()
                                 if name in bound or name.endswith("/plan.md")}
        if phase == "approval":
            record["panel_digest"] = digest(panel_file.read_bytes())
            record["results_already_present"] = sorted(
                path.parent.name for path in (run / "experiments").glob("exp-*/results.md") if path.is_file()
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, record)
        if ledger is not None:
            ledger.save()
        decision = reviews[0]["decision"]
    log(f"{phase} review: {path}")
    if rev != source_revision:
        log(f"{phase} review: the draft is the one the last round of its cycle read (revision {rev}, the cap); "
            f"only review receipts this helper wrote changed since ({', '.join(late) or 'removed ones'}), so that "
            "round's decision stands. cap-findings lists their stages' open blocking findings, which the reader "
            "did not see.")
    if action == "verify-evidence":
        print(f"{decision} {path}")
        return 0
    capped = revision_request_at_cap(run, phase, rev, reviews[0])
    if capped:
        log(f"{phase} review: revision {rev} was reviewed in the last round of its cycle and its reviewer still "
            f"asks for revision. Take the stage's exit at the round cap (docs/WORKFLOW.md, Review Ledger): "
            + ("the experiments run on this revision, its open blocking findings reported as limitations."
               if phase == "approval" else "release this draft with its open blocking findings listed.")
            + " cap-findings lists them.")
    print(rev)
    if phase == "plan":
        return 0
    if capped:
        return 0 if action == "verify" else ROUND_CAP_EXIT
    return EXIT[decision]


def note_cached(run: Path, stage: str, revision: str) -> None:
    """Say why a repeated review call reused its receipt instead of running a round."""
    ledger = Ledger.load(run, stage)
    reviewed = ledger.round_of(revision)
    if reviewed is not None and ledger.responses_after(reviewed):
        log(f"NOTE: the responses recorded after ledger round {reviewed} change no reviewed input, so its review "
            "stands. State a limit or the reason for a declined finding in the reviewed material itself.")


def load_receipt(path: Path, revision: str, roles) -> dict:
    saved = json.loads(path.read_text())
    if (not isinstance(saved, dict) or saved.get("revision") != revision
            or digest(json_bytes(saved.get("inputs"))) != revision
            or not isinstance(saved.get("reviews"), list)
            or [r.get("role") for r in saved["reviews"] if isinstance(r, dict)] != list(roles)):
        raise ValueError(f"invalid review receipt: {path}")
    for report in saved["reviews"]:
        check_report(report)
    return saved


def cap_findings(run: Path) -> int:
    """Print, as JSON, the blocking findings the run went past at a round cap: the
    automatic approver's (and the plan critics' open ones) for a revision the
    approver still asked to revise in its last round; the final reader's when its
    last round left the current draft with blocking findings open; and, at the
    reader's cap, whatever it decided, the open ones of every stage whose receipts
    were recorded after that round (reviewed_draft), which the reader did not see.
    `markdown`
    lists them for the report and the run directory, `notes` gives one line per
    stage for the run's outcome, and `ids` names them."""
    sections, notes, ids = [], [], []

    def listing(findings: list[dict]) -> list[str]:
        return [f"- **{f['id']}** ({f['title']}): {Ledger.current(f)['text']}" for f in findings]

    # The approver's capped round is its last one, whatever the plan files hold now
    # (a report step may have edited one since); the reader's is the current draft's
    # (reviewed_draft: review receipts recorded since its last round leave it the same).
    stages, late = [], []
    approval = Ledger.load(run, "approval")
    if approval.rounds:
        stages.append(("approval", approval.rounds[-1]["revision"]))
    if any((run / name).is_file() for name in DRAFTS):
        revision, late = reviewed_draft(run, packet(run, "presentation"))
        stages.append(("presentation", revision))
    for stage, revision in stages:
        ledger = Ledger.load(run, stage)
        receipt = receipt_path(run, stage, revision)
        # the current draft may not have been reviewed yet; every approval round has its receipt
        if (stage == "presentation" and not receipt.is_file()) or not at_round_cap(run, stage, revision):
            continue
        decision = json.loads(receipt.read_text())["reviews"][0]["decision"]
        # The stages whose receipts the reader's last round did not see, and their open blocking findings.
        later = [s for s in STAGES if stage == "presentation" and decision != "stop"
                 and any(receipt_stage(name) == s for name in late)]
        late_open = [f for s in later for f in Ledger.load(run, s).open_blocking()]
        if decision != "revise" and not late_open:
            continue
        open_findings = ledger.open_blocking() if decision == "revise" else []
        rounds = ledger.rounds_in_cycle()
        listed = named(open_findings)
        ids.extend(f["id"] for f in open_findings)
        ids.extend(f["id"] for f in late_open)   # each id carries its stage's prefix
        if stage == "approval":
            plan_open = Ledger.load(run, "plan").open_blocking()
            ids.extend(f["id"] for f in plan_open)
            authorization = f"The cap permits autonomous execution on revision {revision}."
            if read_frontmatter(run / "state.md").get("mode") == "interactive":
                authorization = f"Human approval could not be verified for revision {revision}."
                try:
                    plan, path = approval_target(run, packet(run, "plan"))
                    if plan.revision() == revision:
                        human = checked_approval(run, revision, "human", path)
                        if human["reviews"][0]["decision"] == "approve":
                            authorization = f"Titus explicitly approved revision {revision}."
                except (FileNotFoundError, ValueError) as error:
                    log(f"Could not verify human approval for capped revision {revision}: {error}")
            sections.append("\n".join([
                "## Methods approval at its round cap", "",
                f"The automatic approver still asked for revision in its last round ({rounds} rounds, the cap). "
                f"{authorization} Its open blocking findings:", "",
                *listing(open_findings),
                *(["", "The plan critics' blocking findings open at that revision:", "", *listing(plan_open)]
                  if plan_open else [])]))
            notes.append(f"The automatic approver still asked to revise at its round cap ({rounds} rounds); "
                         f"open blocking findings: {listed} (open-review-findings.md). {authorization}")
        else:
            reviews = " and ".join(later) + " review" + ("s" if len(later) > 1 else "")
            if decision == "revise":
                read = [f"The final reader still asked for revision in its last round ({rounds} rounds, the cap), so "
                        f"this draft (revision {revision}) was released as reviewed, with these blocking findings "
                        "open:", "", *listing(open_findings)]
                note = f"Released at the final reader's round cap ({rounds} rounds) with blocking findings open: {listed}"
                if late_open:
                    note += f"; and, from the {reviews} recorded after its last round, {named(late_open)}"
            else:
                read = [f"The final reader approved this draft (revision {revision}) in its last round ({rounds} "
                        "rounds, the cap)."]
                note = (f"Released as the final reader approved it at its round cap ({rounds} rounds), with blocking "
                        f"findings open from the {reviews} recorded after its last round: {named(late_open)}")
            if late_open:
                read += ["", f"The runner recorded the {reviews} after that round ({', '.join(late)}). The draft did "
                         f"not change, so it was released as the reader read it, with these blocking findings of the "
                         f"{reviews} open as well, which the reader did not see:", "", *listing(late_open)]
            sections.append("\n".join(["## Final reading at its round cap", "", *read]))
            notes.append(note + " (open-review-findings.md)")
    markdown = ""
    if sections:
        markdown = "# Review findings left open at a round cap\n\n" + "\n\n".join(sections) + "\n"
    print(json.dumps({"markdown": markdown, "notes": notes, "ids": ids}))
    return 0


def completed_cap_stop(run: Path, history: Path, revision: str, approval_time: str) -> str | None:
    """Read the saved outcome, final report receipt and later decisions.

    Return a reason to keep the study closed, or None for a documented cap stop.
    """
    outcome_file = run / "run-outcome.json"
    if not outcome_file.exists():
        outcome_file = history / "run-outcome.json"  # A retry after the old report was moved.
    if not outcome_file.is_file():
        return "no saved outcome identifies the former approval cap"
    outcome = json.loads(outcome_file.read_text())
    if (outcome.get("status"), outcome.get("outcome")) != ("complete", "no-results"):
        return "this is not a finished no-results study"
    if outcome.get("publish_state") == "pushed" and not any(
            path.is_file() and path.read_text().strip() for path in (run / ".repo_url", history / ".repo_url")):
        return "the original published branch is missing"
    old_rules = (f"The cap did not authorize the amended prerequisite on revision {revision}.",
                 "Only individually eligible comparisons with prior affirmative approval could proceed.")
    if not any(note.startswith("The automatic approver still asked to revise at its round cap ")
               and note.endswith(old_rules) for note in outcome.get("reasons", [])):
        return "the saved outcome does not identify a stop under a former approval cap rule"
    reader = Ledger.load(run, "presentation")
    if not reader.rounds:
        return "the final reader did not record the stop it reviewed"
    last = reader.rounds[-1]["revision"]
    report = load_receipt(receipt_path(run, "presentation", last), last, ("presentation",))
    stop = run / "methods-stop.md"
    fingerprint = digest(stop.read_bytes()) if stop.is_file() else None
    if report["inputs"].get("methods-stop.md") != fingerprint:
        return "the study stop changed after the final reading"
    if fingerprint:
        # The automated outcome note can coexist with a separate hub stop.
        # Recover only when the stop itself identifies the approval cap.
        heading = stop.read_text().lstrip().partition("\n")[0].lower()
        if not (re.search(r"\b(?:cap|limit)\b", heading) and re.search(r"\b(?:approv(?:al|er)|revision)\b", heading)):
            return "the reviewed stop does not attribute the decision to the approval cap"
    evidence = Ledger.load(run, "evidence")
    if evidence.open_blocking() or (evidence.rounds and "stop" in evidence.rounds[-1]["decisions"].values()):
        return "an independent evidence objection or stop still stands"
    for path in (run / REVIEWS / "approval").glob("*.json"):
        if path.name == "ledger.json":
            continue
        roles = [entry["role"] for entry in json.loads(path.read_text())["reviews"]]
        if roles != ["human"]:
            continue
        saved = checked_approval(run, path.name.split(".")[0], "human", path)
        if datetime.fromisoformat(saved["recorded_at"]) >= datetime.fromisoformat(approval_time):
            return "a later human methods decision takes precedence"
    return None


def reopen_declined(run: Path) -> int:
    """Reopen an unstarted study halted by a former approval rule.

    Archive its stop and report, restore the reviewed methods, update the ledgers
    and state for Step 8, and print the recovery decision as JSON.
    """
    def stays(why: str) -> int:
        print(json.dumps({"reopened": False, "why": why}))
        return 0

    state_file = run / "state.md"
    state = read_frontmatter(state_file)
    stop = run / "methods-stop.md"
    if not stop.is_file() and not (state.get("status") == "complete" and (run / DEPENDENCIES).is_file()
                                   and not state.get("methods_reopened")):
        return stays("there is no methods-stop.md")
    if state.get("mode") != "autonomous":
        return stays("the run is not autonomous")
    started = sorted(d.name for d in (run / "experiments").glob("exp-*")
                     if (d / "started").exists() or (d / "results.md").exists())
    if started:
        return stays(f"experiments already started ({', '.join(started)})")
    approval = Ledger.load(run, "approval")
    if not approval.rounds:
        return stays("no round of the automatic approver is recorded")
    last = approval.rounds[-1]
    decided = sorted(set(last["decisions"].values()))
    if decided != ["revise"]:
        return stays(f"the approver's last round decided {', '.join(decided) or 'nothing'}, not revise")
    revision = last["revision"]
    history = run / "superseded" / f"approval-{revision}"
    if history.resolve() != history:
        raise ValueError("the approval archive must be inside the run")
    if (history / "methods-stop.md").exists():
        return stays("the stop for this approval revision was already superseded")
    plan_rounds = Ledger.load(run, "plan").rounds
    if plan_rounds and plan_rounds[-1]["revision"] != revision:
        return stays(f"the plan was revised and reviewed again after approval round {last['round']}, so the stop "
                     "came after that revision, not from the approver's revision limit")
    config = settings(run)
    rounds = approval.rounds_in_cycle()
    original = history / "state.md"
    before = read_frontmatter(original) if original.is_file() else state
    if before.get("status") == "complete" or current_amendment(run):
        if before.get("status") != "complete" or rounds < config.max_rounds:
            return stays("the completed study did not stop at the automatic approval cap")
        why = completed_cap_stop(run, history, revision, last["recorded_at"])
        if why:
            return stays(why)
    recorded = checked_approval(run, revision, "auto", receipt_path(run, "approval", revision))
    if recorded["reviews"][0]["decision"] != "revise":
        return stays("the automatic approval receipt did not request revision")
    receipt = load_receipt(receipt_path(run, "plan", revision), revision, ROLES)
    methods, reviewed = receipt["methods"], receipt["inputs"]
    current = packet(run, "plan").hashes
    differ = sorted(name for name in set(current) | set(reviewed) if current.get(name) != reviewed.get(name))
    kept = [name for name in differ if name not in methods]
    if kept:
        return stays(f"inputs changed since approval round {last['round']} that its plan receipt does not keep "
                     f"({', '.join(kept)}), so the reviewed revision cannot be restored")
    history.mkdir(parents=True, exist_ok=True)
    for name in ("state.md", RUN_CONFIG_FILE, ".repo_url", ".publish_branch", "README.md"):
        # The original publication and branch remain usable by the runner.
        # Keep its README under a separate name from the archive's explanation.
        snapshot = history / ("published-README.md" if name == "README.md" else name)
        if (run / name).is_file() and not snapshot.exists():
            atomic_write(snapshot, (run / name).read_bytes().decode("utf-8"))
    moved = []
    # Retain the stop until all other moves and the state transition have succeeded.
    for name in (*REPORT_FILES, "audit/results-audit.md"):
        if name == "methods-stop.md":
            continue
        if (history / name).exists():
            moved.append(name)
            continue
        if (run / name).exists():
            (history / name).parent.mkdir(parents=True, exist_ok=True)
            (run / name).rename(history / name)
            moved.append(name)
    for name in differ:
        (run / name).parent.mkdir(parents=True, exist_ok=True)
        (run / name).write_text(methods[name], encoding="utf-8")
    if packet(run, "plan").revision() != revision:
        raise ValueError(f"restoring {', '.join(differ)} did not give back revision {revision}")
    reason = (f"the automatic approver asked for revision at its {config.max_rounds}-round cap"
              if rounds >= config.max_rounds else
              f"methods-stop.md came only from the automatic approver's former one-revision limit: its round "
              f"{last['round']} asked for revision, and approval now allows {config.max_rounds} rounds")
    if stop.exists():
        moved.append("methods-stop.md")
    (history / "README.md").write_text(
        f"# Superseded methods stop\n\n{reason}. These files were written after that stop and are kept as "
        f"history: {', '.join(moved)}. The resumed run re-entered Step 8 on revision {revision}"
        + (f"; restored from reviews/plan/{revision}.json: {', '.join(differ)}." if differ else ".") + "\n",
        encoding="utf-8")
    if rounds < config.max_rounds:
        plan = Ledger.load(run, "plan")
        plan.arm_cycle(f"{approver_cycle_reason(last['round'])}; {reason}")
        plan.save()
    presentation = Ledger.load(run, "presentation")
    if presentation.rounds:
        presentation.arm_cycle(f"{reason}: the draft it led to is superseded, and a new draft follows")
        presentation.save()
    replace_state_fields(state_file, {
        "current_step": "7", "status": "methods_reopened", "audit_round": "0",
        "methods_reopened": json.dumps(f"{reason}; superseded files in {history.relative_to(run)}"),
        "methods_reopened_revision": revision,
    }, {"audit_exit_reason", "review_hold", "timed_out", "final_outcome", "publish_state", "undelivered",
        "release_status", "paper_compiled", "presentation_revision", "presentation_released_at_cap"})
    if stop.exists():
        stop.rename(history / "methods-stop.md")
    log(f"Reopened the methods decision: {reason}. Moved to {history.relative_to(run)}: {', '.join(moved)}"
        + (f"; restored {', '.join(differ)}" if differ else ""))
    print(json.dumps({"reopened": True, "revision": revision, "approval_rounds": rounds, "cap": config.max_rounds,
                      "at_cap": rounds >= config.max_rounds, "moved_to": str(history.relative_to(run)),
                      "moved": moved, "restored": differ, "reason": reason}))
    return 0


def respond(run: Path, stage: str, finding: str, disposition: str, note: str) -> int:
    ledger = Ledger.load(run, stage)
    ledger.respond(finding, disposition, note)
    ledger.save()
    log(f"Recorded the response {disposition} to {finding} in the {stage} review ledger")
    return 0


def check_plan_length(p: Packet) -> None:
    """Refuse to commission a review of an experiment plan longer than PLAN_WORDS."""
    long = {name: len(text.split()) for name, text in p.documents.items()
            if name.startswith("experiments/") and name.endswith("/plan.md") and len(text.split()) > PLAN_WORDS}
    if long:
        raise ValueError(f"an experiment plan holds only the science, in at most {PLAN_WORDS} words "
                         "(docs/WORKFLOW.md Step 6); implementation belongs in the experiment's code: "
                         + ", ".join(f"{name} has {words}" for name, words in long.items()))


def check_brief(run: Path) -> int:
    """Read run/methods-brief.md and packet(run, "plan") inputs to check the
    human-facing Markdown before sending it. No reviewer is called.
    """
    plan = packet(run, "plan")
    brief = (run / "methods-brief.md").read_text()
    if len(brief.split()) > BRIEF_WORDS:
        raise ValueError(f"methods-brief.md exceeds {BRIEF_WORDS} words; link the full plan")
    order = json.loads(plan.documents["methods-order.json"])
    sections = re.split(r"(?m)^##[ \t]+(exp-[\w-]+)[ \t]*$", brief)
    if sections[1::2] != order:
        raise ValueError(f"methods-brief.md needs one heading per experiment, in order: {', '.join(order)}")
    for experiment, section in zip(order, sections[2::2]):
        for labels in (("Example", "Subject sees"), ("Measured", "Counted")):
            if not any(re.search(rf"^{label}:[ \t]+\S", section, re.MULTILINE) for label in labels):
                expected = " or ".join(f"'{label}:'" for label in labels)
                raise ValueError(f"methods-brief.md: {experiment} needs a nonempty {expected} line")
    normalized = " ".join(brief.split())
    for name in ("method-spec.md", *(f"experiments/{experiment}/plan.md" for experiment in order)):
        if " ".join(plan.documents[name].split()) in normalized:
            raise ValueError(f"methods-brief.md includes all of {name}; link it instead")
    log(f"Checked the methods brief for {len(order)} experiments")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("plan", "presentation", "evidence", "approve-auto", "verify", "verify-evidence", "verify-presentation"):
        action = actions.add_parser(name)
        action.add_argument("run", type=Path)
        if name in CYCLE_STAGES:
            action.add_argument("--new-cycle", metavar="REASON",
                                help="start a new review cycle, giving the decision that warrants it")
    actions.add_parser("finish-auto-review").add_argument("run", type=Path)
    actions.add_parser("eligible-experiments").add_argument("run", type=Path)
    comparison = actions.add_parser("verify-experiment")
    comparison.add_argument("run", type=Path)
    comparison.add_argument("experiment")
    comparison.add_argument("--start", action="store_true")
    human = actions.add_parser("approve-human")
    human.add_argument("run", type=Path)
    human.add_argument("revision")
    brief = actions.add_parser("check-brief", help="check the saved human methods brief before sending it")
    brief.add_argument("run", type=Path)
    answer = actions.add_parser("respond", help="record the hub's response to one finding of a review ledger")
    answer.add_argument("run", type=Path)
    answer.add_argument("stage", choices=STAGES)
    answer.add_argument("finding")
    answer.add_argument("disposition", choices=DISPOSITIONS)
    answer.add_argument("note")
    for name, text in (("cap-findings", "print the blocking findings the run went past at a round cap"),
                       ("reopen-declined", "supersede a methods-stop.md from the former one-revision limit")):
        actions.add_parser(name, help=text).add_argument("run", type=Path)
    args = parser.parse_args()
    new_cycle = getattr(args, "new_cycle", None)
    if new_cycle is not None and not new_cycle.strip():
        parser.error("--new-cycle needs the decision that warrants the new cycle")
    try:
        run = args.run.resolve(strict=True)
        if args.action == "check-brief":
            return check_brief(run)
        with (run / ".methods-review.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if args.action == "finish-auto-review":
                return finish_auto_review(run)
            if args.action in {"eligible-experiments", "verify-experiment"}:
                return check_comparisons(run, getattr(args, "experiment", None), getattr(args, "start", False))
            if args.action == "respond":
                return respond(run, args.stage, args.finding, args.disposition, args.note)
            if args.action == "cap-findings":
                return cap_findings(run)
            if args.action == "reopen-declined":
                return reopen_declined(run)
            return run_action(args.action, run, getattr(args, "revision", None), new_cycle)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        log(f"Review failed ({args.action}): {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
