# Research Workflow Specification

This document defines the provider-neutral 11-step AI Safety R&D research
workflow. The orchestrator (`commands/researcher.md`) reads it at startup and
follows it step by step through Claude Code or OpenAI Codex.

## Architecture Constraints

- **The orchestrator is the sole hub.** It handles all user dialogue, manages
  workflow state, spawns agents as leaf-node workers, and implements all loop
  logic. `AskUserQuestion` and `Task` are the canonical Claude vocabulary;
  Codex skill and cron adapters translate them into conversation turns and
  Codex subagents.
- **Agents are thin workers.** They read input files, do focused work, write output files. They never interact with the user and never spawn other agents.
- **State survives context compaction.** The orchestrator writes `state.md` after every step. If context is lost, it re-reads `state.md` to recover.
- **Backend is per-run.** Autonomous state records `agent_backend` and
  `agent_model`; the wrapper refuses accidental cross-backend resume.
- **Plugin root is portable.** `${CLAUDE_PLUGIN_ROOT}` is retained as the
  canonical command placeholder. Claude resolves it natively; Codex adapters
  resolve it to the installed plugin root.

## Run Directory

Every run creates `output/<run-id>/` where `run-id` = `YYYY-MM-DD-<slugified-topic>`.
Files marked (autonomous) are written only by the autonomous runner, whose
follow-up runs also hold `prior/` ([AUTONOMOUS.md](AUTONOMOUS.md#follow-up-run-directory)).

```
output/<run-id>/
├── state.md                    # Workflow state (YAML frontmatter + narrative)
├── topic.txt                   # The topic as given (autonomous)
├── run-config.json             # The run's settings, kept for a resume (autonomous)
├── search-plan.md              # Approved search plan
├── literature/
│   ├── kb-prior.md             # What the global wiki already holds (Step 2, with a knowledge base)
│   ├── search-001-academic.md  # arXiv + Semantic Scholar results
│   ├── search-002-blogs.md     # Lab blog results
│   ├── search-003-community.md # LessWrong, MIRI, ARC results
│   └── synthesis.md            # Synthesised literature review
├── method-spec.md              # Binding definition of each named method/metric (Step 1)
├── novelty-assessment.md
├── success-criteria.md
├── decomposition.md            # Steinhardt lambda table + component details
├── methods-order.json          # Experiment IDs in their reviewed execution order
├── methods-brief.md            # Human methods decision (Step 7)
├── reviews/                    # Plan critiques, approval, evidence and final reader receipts,
│                               # and each stage's ledger.json (see Review Ledger)
├── review-figures.json         # Headline figure files for the final reader
├── challenge/
│   ├── kb-lessons.md           # The wiki's lessons/ for this design (Step 6, with a knowledge base)
│   └── limitation-triage.md    # Design-time limitation triage (autonomous)
├── rethink-rationale.md        # Why the approach does not hold, after RETHINK or UNSALVAGEABLE (autonomous)
├── methods-stop.md             # Why a stated stop ended the proposal before execution
├── open-review-findings.md     # Blocking review findings the run went past at a round cap (autonomous)
├── superseded/                 # Earlier reports and decisions, filed by amendment ID or approval revision
├── experiments/
│   ├── exp-001/
│   │   ├── plan.md
│   │   ├── preflight.md        # Pre-flight checks (method fidelity, training sanity, metric separation)
│   │   ├── results.md          # Verdict: PASS | FAIL | INCONCLUSIVE
│   │   ├── run.log             # Full raw stdout/stderr; the auditor re-derives from this
│   │   ├── report-section.md
│   │   └── ...                 # The experiment's code and outputs
│   └── exp-002/ ...
├── audit/
│   ├── results-audit.md        # Results auditor's findings (Step 10)
│   └── claim-anchor-*.md       # Round-1 results, frozen across remediation rounds
├── knowledge/                  # This research line's knowledge base (Step 11; layout in KNOWLEDGE-BASE.md)
├── next-steps.md               # Reflection + ranked next round (always written)
├── briefing.md                 # Run summary for review/continue (autonomous)
├── references.bib              # Accumulated throughout workflow
├── citation-registry.md        # cite_key -> one-line description
├── run-outcome.json            # The final outcome (autonomous)
└── paper/
    ├── preamble.tex
    ├── paper.tex
    ├── references.bib
    ├── sections/*.tex
    ├── Makefile
    └── paper.pdf
```

---

## Step 1: Clarify the Research Topic

**Actor**: Orchestrator (direct user dialogue)
**No agent spawned**: the orchestrator handles this interactively.

### Process

1. Acknowledge the user's topic.
2. Extract the following from the brief. Bundle any clarifications that would materially change the study into one question:
   - **Key terms**: What do specific terms mean in their context? What definitions are they working with?
   - **Prior exposure**: What papers, blog posts, or resources have they already read? What do they already know?
   - **Success criteria**: What would a successful outcome look like? A survey paper? A novel technique? A proof of concept?
   - **Scope boundaries**: What's explicitly out of scope? Any constraints on compute, time, or domain?
   - **Threat model / assumptions**: What assumptions are they making about the problem setting?
3. Create the run directory: `output/<run-id>/`.
4. Write `state.md` with YAML frontmatter:

```yaml
---
run_id: <run-id>
topic: <user's topic>
current_step: 1
status: clarified
mode: interactive    # the autonomous runner never resumes an interactive run
agent_backend: <claude|codex>
agent_model: <the model running the orchestrator>
compute_profile: <$RESEARCHER_COMPUTE_PROFILE if set; else the compute the user named; else the configured RESEARCHER_COMPUTE_PROFILE>
knowledge_base: <$RESEARCHER_KB_DIR, else the configured RESEARCHER_DEFAULT_KB_DIR, if it contains KB-SCHEMA.md; else none>
deadline: <only when the brief sets a time limit: the UTC time the report is due (Time Budget)>
clarifications:
  - q: <question>
    a: <answer>
decisions: []
---
```

   `scripts/config.sh <KEY>` prints a configured value. Write the profile
   `scripts/config.sh --compute-profile <value>` prints. Interactive sessions
   use the budget explicitly supplied to the helper. The experiment, results-auditor
   and report agents read `compute_profile`. Autonomous runs use their
   [configured experiment allowance](AUTONOMOUS.md#compute-profile-hardware-agnostic).
5. Write `method-spec.md`: for every named method, condition, intervention and metric in the topic, the verbatim source wording, an operational definition, a *defining property* a small code test can assert, the near-miss methods that must not be substituted under that name, and (for metrics) what a known positive and a known negative should score. Confirm any non-obvious definition with the user. Advance to Step 2.

### Completion Criteria

- The question, scope and decision that would change are established.
- `state.md` exists with clarifications recorded.
- `method-spec.md` exists. Later steps implement and audit against it, so a method cannot drift into a different one under the same name (for example, a method defined as token alternation implemented as logit ensembling).

---

## Step 2: Research the Literature

**Agents**: `search-planner` then parallel `search` instances

### Process

1. **Create search plan**: Spawn the `search-planner` agent with:
   - Input: topic + clarifications from `state.md`
   - Output: `search-plan.md` containing structured search tasks grouped by source (academic, lab blogs, community). `agents/search-planner.md` defines the APIs and sites for each group.

2. **Review search plan**: The hub checks scope and proceeds. Ask Titus about a material change to the study.

3. **Execute searches in parallel**: Spawn one `search` agent per source group (typically 3 agents running concurrently):
   - Agent 1: Academic sources (arXiv API + Semantic Scholar API)
   - Agent 2: Lab blog sources (WebSearch with site: filters)
   - Agent 3: Community sources (WebSearch with site: filters)
   - Each writes results to `literature/search-NNN-<group>.md`
   - Each appends found citations to `references.bib` and `citation-registry.md`

4. **Synthesise**: The orchestrator reads all search results and writes `literature/synthesis.md` summarising:
   - Key findings by theme
   - Consensus vs disagreements
   - Most relevant papers/posts
   - Gaps in coverage

5. Update `state.md`: `current_step: 2, status: research_complete`.

### Citation Handling

Citations are accumulated as BibTeX entries throughout the workflow. Each search agent:
- Extracts bibliographic data from found sources
- Writes BibTeX entries to `references.bib`
- Registers `cite_key -> one-line description` in `citation-registry.md`

BibTeX sources (in order of preference):
1. CrossRef API (for DOI-bearing papers)
2. arXiv API (for arXiv papers)
3. Semantic Scholar API (fallback)
4. Manual construction from available metadata

---

## Step 3: Assess Novelty

**Agent**: `novelty-analyst`

### Process

1. Spawn `novelty-analyst` with:
   - Input: topic + clarifications + all literature files
   - Output: `novelty-assessment.md`

2. The agent evaluates:
   - Has this exact idea been done before?
   - How close are existing approaches?
   - What differentiates the proposed approach?
   - Verdict: `NOVEL`, `PARTIALLY_NOVEL`, or `ALREADY_DONE`

3. **If `ALREADY_DONE`**: Present the assessment to the user via AskUserQuestion with options:
   - "Refine the topic and search again" -> Loop to Step 2 with refined queries
   - "Proceed anyway: my approach differs because..." -> User explains differentiation, continue
   - "Abandon this topic" -> End the workflow

4. **If `PARTIALLY_NOVEL`**: Carry the overlap into the methods decision. Ask about a pivot if the research question would change.

5. **If `NOVEL`**: Proceed to Step 4.

6. Update `state.md`: `current_step: 3, novelty_verdict: <verdict>`.

### Loop Condition

Step 3 can loop back to Step 2 if the user wants to refine the search after discovering overlapping work. The orchestrator appends new search tasks to the existing plan and spawns additional search agents.

---

## Step 4: Define Success Criteria

**Agent**: `criteria`

### Process

1. Spawn `criteria` agent with:
   - Input: topic + clarifications + literature synthesis + novelty assessment
   - Output: `success-criteria.md`

2. The agent identifies:
   - **State of the art (SOTA)**: Current best results/methods for the relevant task
   - **Benchmarks**: Standard evaluation benchmarks, datasets, metrics
   - **Publishability criteria**: What would make this work publishable? What venue? What bar?
   - **Minimum viable contribution**: The smallest result that would still be valuable

3. The hub resolves routine benchmark choices and drafts the primary criterion and smallest meaningful effect. Ask Titus when the intended decision is ambiguous. Include the criteria in the methods decision.
4. Record `current_step: 4, criteria_approved: false`. Approval in Step 8 covers this revision of the criteria.

### Loop Conditions

- Disagreement with SOTA -> Step 2 (more research needed)
- Disagreement with benchmarks or novelty framing -> Step 3 (reassess novelty)

---

## Step 5: Fail Quickly (Steinhardt Decomposition)

**Agent**: `decomposition`

### Process

1. Spawn `decomposition` agent with:
   - Input: topic + clarifications + literature + criteria
   - Output: `decomposition.md`

2. The agent decomposes the project into components and for each estimates:
   - **P_success**: Probability this component can be achieved (calibrated by the rubric in `agents/decomposition.md`)
   - **T** (hours): Estimated time to test/validate this component
   - **lambda = -ln(P_success) / T**: Information rate; high lambda means fast learning about likely failure

3. Components are ordered by **descending lambda** (highest lambda = test first).

4. For components needing empirical evidence for P_success estimation, the orchestrator spawns additional `search` agents to gather data, then re-runs decomposition with updated information.

5. Update `state.md` with the lambda table.

`agents/decomposition.md` also defines the edge cases (P = 0, P = 1, T = 0) and the lambda table format.

---

## Step 6: Write and challenge the methods

The hub writes the actual methods before commissioning a review or starting any experiment. The shared helper is `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/methods_review.py" ACTION RUN`, where RUN is the current run directory. Both interactive and autonomous hubs use this entry point.

1. Retrieve design lessons from the wiki when enabled and run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/harness_lessons.py" checks RUN` for applicable checks. Use relevant lessons to design controls. Keep other projects’ private records out of published artifacts.
2. Select the experiments that answer the motivating question within budget. Use the lambda order and account for dependencies. In autonomous mode omit components marked `[SKIP]` and apply the experiment cap. On follow-ups, reuse prior evidence and number new experiments `exp-f01`, `exp-f02`, etc. Exclude a prior pass unless the follow-up calls for a repeat. Write `methods-order.json` as a JSON array of the selected directory names in execution order.
3. Try every tool the experiments depend on before writing a plan that relies on it. Make one real call to each API or grader, load each model and dataset, and run the measurement end to end on one item. Record what each returned in `tool-check.md`; the plan reviewers read it. Write the plans from what the tools actually do, not from what they are documented to do.
4. Write `experiments/<id>/plan.md` for each selected experiment. A plan records the science only, in at most 600 words; `plan` refuses a longer one. Cover:
   - the decision the answer would change;
   - the conditions compared, the strongest competing explanation and the control that distinguishes them;
   - the data, its unit and its train/validation/test partition or a justified equivalent;
   - the primary measure, its uncertainty and the pass mark;
   - the stopping rule on results, time and cost.

   A cheap prerequisite that can settle whether to proceed goes first. A readiness check of a grader or other instrument gives a target and, below it, a floor at which the instrument is clearly broken. Between the two the check passes with the shortfall recorded, and later experiments run with their results labelled provisional. [The scientific reporting guide](SCIENTIFIC-REPORTING.md) lists the questions a plan answers.

   Implementation is not part of the plan: code, tool and API calls, response fields, retries, rate limits, batching, timing arithmetic, files, locks and logging. The experiment agent decides it during execution and records what it changed (Step 9).
5. From the hub, run `plan RUN` with the helper. It starts independent assumption, mentor and pre-mortem reviews of the same revision in parallel. It prints the revision and records the three reports under `reviews/plan/`. Read all three, and answer each open blocking finding as the [review ledger](#review-ledger) describes. Fix a finding in the plan when it concerns the science. Decline it with a one-line reason when it concerns implementation or would not change the answer. Never answer a finding by adding implementation rules to a plan. Record the rivals, proposed checks and remaining uncertainty in `challenge/limitation-triage.md` using [limitation triage](#limitation-triage). A conclusion fixed by construction requires a new design or a stop. If changing any reviewed input, run the reviews again, up to the round cap. Retain historical observations and revisions.
6. If a tractable plan remains, record `current_step: 6, status: challenge_complete`. If no feasible comparison can resolve the question, record why and proceed to the audit and write-up without running experiments. Only a supported theoretical result warrants `rethink-rationale.md`; an unresolved design merits an inconclusive account.

## Step 7: Present the methodology decision

Present one short decision covering the question, comparison, strongest competing explanation and distinguishing control. Say what the pilot can settle and what needs confirmation. Cite the revision and link its methods and objections.

Before asking a human, save the decision in `methods-brief.md`. Keep it within three pages or one visual page accompanied by the same text. For each experiment, in plan order, use a `## exp-ID` heading. Start an `Example:` line with a concrete item or worked case from the study's actual material, such as a document excerpt, an observation record or a simulation input. Start a `Measured:` line with what is measured. Existing briefs using `Subject sees:` and `Counted:` remain accepted. State the decision it informs, cost and stop conditions. Run `methods_review.py check-brief RUN` on that text before sending it. The offline check enforces a text budget, checks the experiment blocks and flags copied plans. The hub checks that each example matches the study's source material and that the rendered brief fits.

Present the revision of the latest plan round, listing its open blocking findings, if any, as unresolved objections, and offer the hub's proposed repairs for them as the revision option. In interactive mode offer **approve these methods**, **revise** and **stop**. For a decision already being handled by email, use the mailroom’s native plain-text Markdown `choices` block with no `--html`. Set the default to wait. Wait for an explicit answer before execution. Record the approved revision, the source of the response and any conditions in state.md. Treat a conditional answer that changes the methods as a revision. A revision Titus asks for starts a new plan review cycle (`plan RUN --new-cycle REASON`, citing his reply). In automatic mode the separate approver reads the full reviewed dossier. Routine progress, reviewer coordination and execution belong to the hub.

When an autonomous run hands the decision to Titus and switches to interactive mode, use the exact reviewed revision sent to him with `approve-human RUN REVISION`. The human receipt is recorded separately from the automatic decision. Any change to the reviewed inputs requires another review and approval.

## Step 8: Record approval

- **Interactive.** After Titus explicitly approves the revision presented in Step 7, run `approve-human RUN REVISION`. Recheck the receipt with `verify RUN`. A reply about a previous revision cannot approve the new one.
- **Autonomous.** Run `approve-auto RUN`. The fresh approver may approve (exit 0), request a revision (3) or stop (4), in up to `RESEARCHER_MAX_REVIEW_ROUNDS` rounds, the cap of every review loop ([Review Ledger](#review-ledger)). On 3 answer the approver's blocking findings in the approval ledger. Run any [eligible previously approved comparisons](#scoped-comparison-dispatch), then return deferred work to Step 6 in the cycle the approver's request started. When the approver still asks for revision in its last round, `approve-auto` exits 5. The last request to revise admits the exact reviewed revision for execution, including amended studies and plans with a dependency map. Verify it with `verify RUN`; Step 9 still checks each experiment's prerequisites and launch conditions. List the approver's and critics' open findings in Limitations with `cap-findings RUN`. A stop (4) ends this experiment proposal: record why in `methods-stop.md` and go to the no-experiments audit. If experiments already ran, preserve their scope and audit their evidence without further empirical work. Other nonzero exits are operational errors, which leave the run resumable and confer no approval.
- Record the disposition, revision, `criteria_approved` and stopping agreement in state.md. Interactive mode carries out the decision already made in Step 7. Automatic mode adopts the reviewed stopping rules, which stop the experiments only on results (Step 9). A change to the science of an approved plan (its criteria, conditions, controls, data or splits, measure, pass mark, analysis, execution order or stopping rule) needs another round of reviews and approval before the changed work runs; once the approver has had its rounds, the changed work does not run and the report says so. An implementation change needs neither (Step 9). Record when prior outcomes were observed.

## Step 9: Execute Experiments

**Agent**: `experiment` (one per experiment)

### Process

1. Execute experiments in **lambda order** (highest lambda first).

2. For each experiment:
   a. Before each new dispatch run `verify-experiment RUN ID --start`. It checks the approval and records an exclusive start. Use the reviewed experiment plan. Continue with other eligible comparisons when one is deferred, and return deferred work to Step 6.
   b. Spawn `experiment` agent with:
      - Input: experiment plan + relevant literature + success criteria + `method-spec.md`
      - Output: `experiments/exp-NNN/preflight.md`, then `experiments/exp-NNN/results.md` with clear **PASS** or **FAIL** against predefined criteria, or **INCONCLUSIVE** when the pipeline could not answer the question
   c. Read results. When an INCONCLUSIVE verdict comes from an implementation problem (a tool, response field, parser, timeout, or a plan rule about how a tool behaves) rather than a quantity that cannot be measured, send the experiment back once to fix and log it (below). Before resending, move its `results.md` and `preflight.md` into `superseded-attempt/` in the experiment directory, which keeps the original verdict.

   **Pre-flight gate.** Before its main run, every experiment checks and records (`templates/preflight.md`, tooling in `scripts/preflight_checks.py`): method fidelity (a test asserting the spec'd method's defining property), an end-to-end smoke test on a known answer, training sanity (finite decreasing loss; generations not degenerate compared with the base model), organism validity (the implanted behaviour fires on triggers and not on controls), metric separation (the metric tells a known positive from a known negative, and is not saturated), and the statistics plan (independent unit of analysis, seeds, intervals, multiple-comparison correction). A failed check that no implementation change can fix within the budget makes the verdict INCONCLUSIVE: a broken pipeline is never reported as a negative result.

   **Fix and log.** When a tool behaves differently from what the plan or the agent assumed (a response field, a format, a rate limit, a timing estimate), the agent changes the implementation so that the planned measurement is still made as intended, records each change under `Deviations` in `results.md`, and carries on. A rule in a plan about how a tool behaves is implementation, even when the plan calls it binding. Only a change to the science waits for a new approval. A readiness check that reaches its floor but not its target is a PASS with the shortfall stated, and the results that depend on it are labelled provisional.

3. **On FAIL or INCONCLUSIVE** (and fail_fast_agreement is true):
   - Stop further experiments
   - Present the result to the user: what was found, why, implications
   - Ask: "Pivot topic?" / "Adjust approach?" / "Write up the result?"
   - In every case the next step is Step 10 (audit), which triages whether the FAIL is a genuine null or a botched run before write-up

4. **On PASS**:
   - If possible, split: spawn next experiment AND spawn `experiment` agent to write `experiments/exp-NNN/report-section.md` (parallel execution)
   - Continue to next experiment in lambda order

5. **Parallel execution**: Independent experiments (no shared components) can run concurrently. The orchestrator tracks which experiments are independent based on the decomposition.

6. Update `state.md` after each experiment: record result, update status in lambda table.

---

## Step 10: Audit the Results (Audit-Remediation Loop)

**Agent**: `results-auditor` (one per round)

An independent auditor checks the experiment outputs before write-up. The result can be positive, negative or inconclusive. Repeat the audit only when a repair could change a claim. `RESEARCHER_MAX_AUDIT_ROUNDS` sets the maximum number of rounds (R_MAX). The autonomous runtime header records it, and `scripts/config.sh RESEARCHER_MAX_AUDIT_ROUNDS` prints it. A round is *stuck* when the defect set has not shrunk since the previous round, or a claim has narrowed while its verdict improved.

### Process

1. **Zero completed experiments** (e.g. a theory-only rethink): write a minimal `audit/results-audit.md` (`NO-EXPERIMENTS`) and advance to Step 11. Otherwise copy each experiment's `results.md` to `audit/claim-anchor-<exp>.md` unless that claim anchor already exists, so a remediation re-run cannot overwrite the round-1 claim.

2. **For each round with results**, the hub verifies approval before commissioning any fresh empirical audit or remediation. In parallel, run `evidence RUN` and dispatch a fresh `results-auditor`. The independent evidence critic reads the current primary artifacts. A fresh training seed from the active auditor only counts for the variation it tests. Wait for both reports; record disagreements and which claim each changes in the audit. An evidence review's revise/stop is a scientific objection: qualify, withdraw or re-test the claim within the approved design, and answer each open blocking evidence finding in the [review ledger](#review-ledger). A failed reviewer invocation leaves the review incomplete. If a historical run lacks prospective approval, use retained data only, explicitly label the analysis retrospective, and withhold any unverified claim. Give the auditor:
   - The original topic, the criteria saved in the reviewed methods, and the approval record showing which observations were already available. Identify later changes explicitly.
   - The permitted activity for this audit. Use retained data only for terminal stops and legacy runs lacking approval. For a requested empirical repeat, identify the operation, verified methods revision and resource limits.
   - This run's experiments only (`experiments/exp-*`; ignore `prior/`), including each `run.log`, `preflight.md` and code files
   - `method-spec.md`, against which it checks method fidelity in the code (a different method under the requested name is `UNSALVAGEABLE` for claims about that method), and `scripts/preflight_checks.py` to re-check generations, metric separation and clustered statistics itself. A FAIL from a pipeline that fails these checks is never `TRUE-NULL`.
   - On round > 1: the prior `audit/results-audit.md` reports + the claim anchors `audit/claim-anchor-*.md`

3. The auditor re-derives numbers from primary records and, if the hub requested an empirical repeat, checks the load-bearing experiment within the authorized design. It classifies each finding:
   - `SUPPORTED`: the claim is backed by the evidence
   - `FIXABLE-DEFECT`: a defect that could plausibly flip PASS/FAIL (leakage, missing baseline, too few seeds, grader/harness gaming). **Loop on these.**
   - `TRUE-NULL`: sound setup with sufficient precision to exclude effects of the prespecified practical size in the tested population. **Exit to an honest negative** (do not loop: that would be p-hacking).
   - `UNSALVAGEABLE`: the framing itself is broken → write up "why this doesn't work".

   It also produces a **results-time limitation triage** by the [Limitation Triage](#limitation-triage) rubric. Fix-now-free re-analyses are done in the write-up; fix-now items that would flip a claim become `FIXABLE-DEFECT`; future-work items carry their resource asks into Step 11's Future Work section.

4. **Orchestrator/executor acts on the disposition**:
   - All `SUPPORTED`, or only `TRUE-NULL` → record `audit_exit_reason`, go to Step 11.
   - `FIXABLE-DEFECT` and round < R_MAX and not stuck → check `verify RUN` immediately before any rerun; return to Step 6 first for a method change. Re-run ONLY the flagged experiment (handing back the defect *class*, not a fix; requiring a reported seed), then re-audit.
   - round == R_MAX or stuck → go to Step 11 with the unresolved findings carried into Limitations.

5. **Stuck**: a stuck round exits with `audit_exit_reason: narrowed-claim-residual`.

6. **Independence.** A fresh [results auditor](../agents/results-auditor.md) re-derives the claims from primary records each round. It returns findings to the hub. The experiment worker owns changes to experiment code.

### Loop Condition

Step 10 loops on itself (re-run the flagged experiment, then re-audit) up to R_MAX times. It can also surface an `UNSALVAGEABLE` framing that loops back to Step 5/4.

---

## Step 11: Compile Research Report

**Agent**: `report`

### Process

1. Spawn `report` agent with:
   - Input: ALL artefacts from the run directory (including `challenge/` files and `audit/results-audit.md`)
   - Templates from `${CLAUDE_PLUGIN_ROOT}/templates/`
   - Output: `paper/` directory with complete LaTeX project

2. The agent produces:
   - **Title**: Descriptive, specific
   - **Abstract**: 150-250 words
   - **Introduction**: Key points as structured bullets (to be expanded later)
   - **Related Work**: Synthesised from literature review with proper citations
   - **Methodology**: From decomposition + experiment plans
   - **Experiments & Results**: From completed experiment reports; **opens with a headline results table** (main comparison × key metrics) and, where the data supports one, a summary figure near the top
   - **Discussion**: Preliminary interpretation of results
   - **Limitations**: From the pre-mortem residual risks plus unresolved audit findings and the `audit_exit_reason`. **Each limitation carries a triage disposition** (addressed / attempted-but-too-costly / deferred), never a bare disclaimer
   - **Future Work**: A precise, resource-scoped next-round plan (its own section, right after Limitations), built from the future-work rows of the design-time and results-time triage. For each next step: the experiment, the hypothesis, and the resources required (model size, hardware/backend, rough compute/$, data). Precise enough to seed a follow-up run
   - **Conclusion**: Brief synthesis
   - **References**: Real BibTeX only; no fabricated citations

3. **BibTeX verification**: The agent verifies all citations exist in `references.bib` and cross-checks against `citation-registry.md`. Missing BibTeX is fetched from:
   - CrossRef API (DOI lookup)
   - arXiv API
   - Semantic Scholar API

4. **LaTeX compilation**: run `make` in `paper/`; `templates/Makefile` chooses the LaTeX toolchain. If the build fails because no toolchain is installed, inform the user and leave the .tex files for manual compilation.

5. Draft a short `briefing.md` with the answer, decision, uncertainty, and strongest remaining rival. Follow the scientific reporting guide in the report, briefing and figures.

6. **Write `next-steps.md`** from `templates/next-steps.md`: the ranked
   next-round plan, written for whoever picks the work up rather than for a
   reader of the paper, and written for every outcome. The results email and
   `/researcher-continue` both read it.

7. Before publication or presentation to Titus, write `review-figures.json` listing every headline figure, for example `{"figures":["paper/figures/primary.png"],"reason":""}`. Use run-relative PNG or JPEG paths. For a report without figures give the reason, for example `{"figures":[],"reason":"Only a theoretical bound was derived."}`. A diagnostic containing only next steps can omit the manifest. Run `presentation RUN` on the actual paper, figures, briefing and next steps. Read the reviewer’s findings. Correct the blocking ones, answer each in the [review ledger](#review-ledger), then rerun the reader on the edited files; take non-blocking findings or leave them. A stop or an open blocking finding withholds the draft; at the round cap take the presentation exit the review ledger gives. An operational failure is resumable. The same check applies to partial reports and early-exit findings, with the missing evidence stated. Present the approved summary and paper location.

8. **Ingest into the knowledge bases** (see [Knowledge Bases](#knowledge-bases)).
   Global: thread page, the result (including a null) into concept pages, and what
   the *process* learned into `lessons/`. Repo: write `knowledge/`, extending
   `prior/knowledge/` on a follow-up rather than restarting it. A failed ingest is
   recorded in `state.md`, never fatal to a completed run.

---

## Time Budget

A run may have a deadline, the time by which its report should be finished. The autonomous runner gives every launch one, its time budget (`RESEARCHER_TIMEOUT_HOURS`, [AUTONOMOUS.md](AUTONOMOUS.md#operational-overrides)) after it starts, and records it in `state.md` as `deadline`, with `report_start`: the deadline less the report's share of the whole budget. An interactive run records `deadline` in Step 1 when the brief sets a time limit, and has no `report_start`. Both are UTC times such as `2026-12-04T19:20:00Z`.

Each step has a share of the time left. The shares are `STEP_TIME_SHARES` in `scripts/researcher_lib.py`, in percent of the budget: 50 for the experiments (Step 9), 18 for the report (Step 11), 9 for the audit and 1 to 6 for each earlier step. A step before the report shares the time left until `report_start` with the steps after it, in those proportions, so a step that overruns leaves less to the later ones. `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/researcher_lib.py" time-budget --run-dir RUN --step N` prints a step's share and when it should end; the runner gives this in each step's prompt.

A step fits its work to its share, dropping first what changes the study least:
- **Step 2**: one search agent with the queries most specific to the design, instead of one per source group.
- **Steps 3 to 5**: the hub writes the novelty assessment, the criteria and the decomposition itself when dispatching an agent would take a large part of the share.
- **Step 6**: the tool checks the first experiment needs, the plans in one pass and one review round.
- **Step 9**: the main comparison and its control first. Start no experiment that cannot finish within the share, and record the results there are when it ends.
- **Step 10**: one audit round.
- **Step 11**: the report from the results there are.

When `report_start` comes, the runner stops any earlier step still running and starts the report, skipping the audit; a run that has not finished Step 5 by then ends `timed_out`. The report is not stopped at the deadline, since stopping it would leave no report.

## Review Ledger

### Scoped comparison dispatch

Each new finding names the contrasts it could invalidate in its text and
records the corresponding experiment IDs. The experiment remains the launch
unit when it contains several contrasts. A finding
with `["*"]`, an unknown scope, or a scope missing from an older receipt is
treated as study-wide. A study-wide stop blocks dispatch.

To use scoped dispatch, include `methods-dependencies.json` in the reviewed
methods. It maps every experiment ID to its earlier prerequisites, for
example `{"exp-001":[],"exp-002":["exp-001"]}`. An empty list declares an
independent comparison. The comparison order and dependency map are shared
review inputs.

`methods_review.py eligible-experiments RUN` lists outstanding eligible
comparisons. Run `methods_review.py verify-experiment RUN ID --start` immediately
before dispatch. The scoped start record binds the comparison to its approved
material and prerequisite evidence. The retained-evidence audit can verify
that record after unrelated methods change. While revision rounds remain open, this
requires a fresh review of that revision and a prior affirmative approval of
the exact comparison and dependency plans. Shared inputs must be unchanged.
Blocking findings cannot affect the comparison or a prerequisite. Every
prerequisite needs a recorded PASS with a readable pre-flight record.
An affirmative methods approval can accept earlier plan objections. Open
evidence objections still block affected comparisons and their dependents.
Previously approved work that meets these checks can proceed while the hub
resolves other comparisons. At the autonomous approval cap, use the last reviewed
revision under [Step 8](#step-8-record-approval). Older studies without a
dependency map keep whole-plan verification.

### Findings and review rounds

Each review stage (plan, approval, evidence, presentation) runs in rounds, one per revision of its inputs. `methods_review.py` keeps the stage's findings in `reviews/<stage>/ledger.json` and gives that ledger to every later round, so that each reviewer re-checks what was already raised and how the hub answered it, rather than reviewing each revision afresh and reopening settled points.

- **Findings.** Each finding has a stable id (`presentation-3`), a title, a blocking flag and a status, open or resolved. The reviewer that raised a finding re-checks it in every later round until it is resolved. A resolved finding is settled: a reviewer reopens it only with a new finding that names it and gives a new reason. [`templates/review/instructions.md`](../templates/review/instructions.md) defines a blocking finding for each stage and gives the reviewers these rules.
- **Decisions.** A review asks for revision (`revise`, exit 3) only while one of its blocking findings is open; non-blocking findings never withhold anything. A stated stop stands. A receipt keeps a stated decision that differs from the recorded one as `stated_decision`.
- **The certified range.** A round certifies what it reviewed, as the checklist review gate of Titus's code repositories does: that gate records its verdict for exactly the reviewed state, and once a review has passed, later reviews cover only what was added since, so a pass is never re-litigated. Each new finding names its sources, the reviewed inputs it concerns. From a stage's second round on, in any cycle, a new finding blocks only when one of its sources changed since the round of that stage that last reviewed it (or was not reviewed at that stage before), or when it reopens a settled finding with a new reason, of its own stage or, for the automatic approver, of the plan stage it decides on. `methods_review.py` compares each input's fingerprint with the receipt of the round that last reviewed it, tells the reviewer which inputs changed, and records any other new blocking finding as non-blocking; a re-check cannot make a non-blocking finding blocking unless one of its sources changed. A point seen late on unchanged material is still recorded, as a non-blocking finding.
- **A cap on new blocking findings.** In each round only a reviewer's first `MAX_NEW_BLOCKING` new blocking findings (`scripts/review_ledger.py`), in its order of consequence, block; `methods_review.py` gives reviewers the number and records any further one as non-blocking. A finding recorded as non-blocking for either reason keeps the reviewer's flag as `stated_blocking` and the reason as `demoted` in the ledger.
- **Responses.** Before the next round, answer each open blocking finding with `methods_review.py respond RUN STAGE FINDING fixed|limit|declined NOTE`, the note saying where the reviewed material now has the fix, states the limitation or gives the reason for declining. Put a limitation or a reason in the material itself, where a reader of the plan or report needs it too: a response changes no reviewed input, so on its own it leaves the cached review of that revision standing. A non-blocking finding needs no response.
- **Cycles and the round cap.** Rounds form cycles. In the plan, approval and presentation stages a cycle has at most `RESEARCHER_MAX_REVIEW_ROUNDS` rounds; a further call on a new revision exits 5 without a review and prints the last reviewed revision. The approval or presentation of the revision its last round reviewed also exits 5 while that round asks for revision (Step 8, Step 11). A presentation packet that differs from what the reader's last round read only in review receipts `methods_review.py` wrote since (inputs under `reviews/`, such as the evidence round the runner records at release) is still the draft that round read, so that round's decision stands for it. Any other change is a new draft. Start a new cycle (`--new-cycle REASON`, recorded in the ledger) only after a decision by Titus or the automatic approver; the approver's request for a revision starts the plan's next cycle itself. The automatic approver's rounds form one cycle per run. R_MAX caps the audit loop. The evidence critic reviews each submitted revision, including the original and corrected records during an [autonomous measurement repair](AUTONOMOUS.md#measurement-repairs-after-fail-fast).

At the round cap each stage ends this way:

| Stage | Exit |
|---|---|
| Plan | Present the last reviewed revision, unedited, with its open blocking findings as unresolved objections (Step 7); in automatic mode the approver decides on that revision (Step 8). Approval binds to the reviewed inputs, so first undo any edit made after that round: `reviews/plan/<revision>.json` keeps the reviewed methods text under `methods`. |
| Approval (automatic) | Proceed to execution under [Step 8](#step-8-record-approval). |
| Evidence | The audit loop ends at R_MAX (Step 10), and the open findings go to Limitations. |
| Presentation | Interactive: ask Titus whether to release the last reviewed draft with its open blocking findings listed, or to revise it in a new cycle. Automatic: release the last reviewed draft, unedited, with its open blocking findings listed in `open-review-findings.md` and the run's outcome, which the email and the issue comment carry. A review whose receipt was recorded after the reader's last round, which the reader did not see, adds its stage's open blocking findings to that list (`cap-findings`), whether the reader's last round asked for revision or approved. |

---

## Limitation Triage

Each limitation calls for a decision: fix it now, or defer it. Wherever limitations are surfaced
(Step 6 for the design, Step 10 for the results) and when they are written up
(Step 11), classify each one against the run's `compute_profile` and the
remaining budget (experiment-cap headroom, wall-clock left):

1. **fix-now-free**: addressable by re-analysis of data or artefacts the run
   already has (add a CI, a paired statistic, a held-out re-score). It costs
   nothing, so do it.
2. **fix-now-cheap**: addressable by a small new run that fits the
   `compute_profile`, the experiment cap and the time budget. Do it, and name
   the cost.
3. **future-work**: needs resources beyond the current profile (a bigger model,
   cloud or multi-GPU, human labels, days of compute) or beyond the cap. Defer
   it, and record precisely what a fix would require (model size,
   hardware/backend, rough compute/$, data). These rows become the paper's
   Future Work.

Prefer free re-analysis, then a cheap run, then future work. The cap is part of
the rubric: "just run 20 more" when the budget is spent is future work, not a
fix. Fix what is cheaply fixable now and defer the rest precisely; never turn a
fixable flaw into a bare "limitation".

---

## Knowledge Bases

Two optional knowledge bases let research compound across runs; see
[`KNOWLEDGE-BASE.md`](KNOWLEDGE-BASE.md) for their layout and setup.

- **Global wiki**: the path in `knowledge_base:` in `state.md` (`none` when the
  run has none). Literature, entities, concepts, and `lessons/`: what the
  research process itself has learned.
- **Per-repo**: `<run-dir>/knowledge/`, published with the research line's repo
  so a follow-up run can resume without re-deriving.

The private cross-run register also serves runs without a global wiki. At the start of Step 1 the hub runs `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/harness_lessons.py" weekly RUN`. The cron runner starts the same check before dispatching Step 1. When `review` contains a packet path, dispatch the knowledge leaf with `Operation: review-harness`, that packet and the run directory. Wait for its decisions. The leaf records an acceptance with a prospective check and a proposed regression test, a deferral with a reason, or a rejection. If the worker fails, the hub runs `release RUN` with the same helper, records the failure and continues the research. The next run can pick up the packet. The [lesson register](KNOWLEDGE-BASE.md#harness-lessons) defines how accepted changes reach a tested PR.

At Step 6, `checks RUN` returns prospective checks and `pending_pr`. Include the count of pending harness changes in the private update to Titus when positive. Keep packet paths, private evidence and correspondence in the register. At audit or early exit, have the knowledge leaf capture a verified missed confound or harness fault under `Operation: record-harness`, including evidence of what happened and which earlier check would have caught it.

Wiki queries and ingestion go through the `researcher:knowledge` agent
(`agents/knowledge.md`, whose Input section lists what to pass it), at these points:

| Step | Operation | Scope | Purpose |
|------|-----------|-------|---------|
| 2, before searching | query | global | Aim searches at the gaps: writes `literature/kb-prior.md` for the search planner |
| 2, after synthesis | ingest | global | File the new sources |
| 3 | query (the novelty analyst reads `literature/kb-prior.md`) | global | Novelty against accumulated knowledge: prior runs count against novelty exactly as published work does |
| 6 | query | global | Read `lessons/` before committing to a design: writes `challenge/kb-lessons.md` for the challenge agents |
| 11 | ingest | both | File the outcome, the process lessons, and the repo KB |

When `knowledge_base:` is `none`, skip every global action silently apart from
one log line saying the run has no knowledge base, and do not create a wiki
mid-run; the Step 11 ingest still writes the repo KB. A knowledge-base action
never blocks the workflow, but a failed one is recorded: if the agent errors,
returns nothing, or reports the configured wiki missing, write
`kb_<operation>_step<N>: "failed (<reason>)"` into `state.md` (for example
`kb_ingest_step11`) and carry on with the step. The results email reports it.

In interactive mode, ask the user before writing to the global wiki: it is
shared by every project, and they may want to see the diff first.

---

## State Management

`state.md` uses YAML frontmatter for machine-readable state and a narrative body for human readability.

`status` values include: `clarified`, `research_complete`, `decomposition_complete`, `challenge_complete`, `methods_revision_requested` (the automatic approver asked for a revision; Step 6 revises the plan), `methods_declined` (the approver stopped the proposal), `methods_reopened` (a resumed run superseded a stop of a former rule; Step 8 decides again, see [AUTONOMOUS.md](AUTONOMOUS.md#a-run-stopped-at-a-review-cap-by-a-former-rule)), `experiments_complete`, `audit_remediating` (the auditor requested another remediation round; the autonomous wrapper re-enters Step 10), `audit_complete` (audit done, ready for the report), `release_pending` (the runner holds a draft for review), `complete`, and `failed`. The audit-remediation loop also carries `audit_round` (int) and `audit_exit_reason` (string).

```yaml
---
run_id: "2026-02-07-interpretability-of-sparse-autoencoders"
topic: "Interpretability of Sparse Autoencoders"
current_step: 5
status: decomposition_complete
clarifications:
  - q: "What do you mean by interpretability?"
    a: "Feature-level interpretability: can we assign human-readable labels to SAE features?"
  - q: "What prior work have you read?"
    a: "Anthropic's Scaling Monosemanticity, Cunningham et al. 2023"
decisions:
  - step: 3
    decision: "Novel: no prior work on automated SAE feature labelling at scale"
  - step: 4
    decision: "Proposed criterion: more than 80% agreement between automated and human labels on the top 100 features"
novelty_verdict: NOVEL
criteria_approved: false
# Step 8 records methodology approval and the agreed stopping rules.
lambda_table:
  - component: "SAE training convergence"
    p_success: 0.85
    t_hours: 2.0
    lambda: 0.08
    status: SKIP
  - component: "Automated labelling pipeline"
    p_success: 0.40
    t_hours: 1.0
    lambda: 0.92
    status: PENDING
experiments_completed: []
experiments_failed: []
audit_round: 0
audit_exit_reason: ""
---

# Workflow Progress

## Step 1: Clarifications
Topic clarified. User interested in automated feature labelling for SAEs.

## Step 2: Literature Review
Completed. Found 23 relevant sources across academic, blog, and community channels.

## Step 3: Novelty Assessment
Verdict: NOVEL. Closest existing work is manual labelling by Anthropic team.

## Step 4: Success Criteria
Draft criterion for the methods decision. Target more than 80% agreement between human and automated labels on the top 100 features.

## Step 5: Decomposition
Lambda table computed. 6 components identified, ordered by information rate.
```

### Context Recovery

The orchestrator must re-read `state.md` at the start of every step. If it
loses context (through context compaction), it must:

1. Read `state.md` to determine the current step.
2. Read the artefact files the current step uses.
3. Resume from where it left off.
