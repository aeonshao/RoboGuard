"""Workflow manager: runs one case review as a LangGraph graph.

    scope ──► intake ──► plan ──► dispatch ──► adjudicate ──► plan … ──► recall ──► decide
      └──────────────────────(out of scope)────────────────────────────────────────┘

scope       Semantic scope check; a clear out-of-scope verdict ends the review UNSUPPORTED.
intake      Intake builds the manifest; rules become obligations, open rules, or (for an
            evidenced N/A on a non-screening rule) closed rules.
plan        Supervisor proposes tasks; the manager drops invalid ones and backfills gaps.
dispatch    Tasks run in prerequisite order; findings pass the Finding validator.
adjudicate  Detected conflicts go to the Adjudicator.
recall      Precedent search: the case and its findings are described, embedded and
            compared with past decisions, so the Policy Engine receives the matches. A
            failed search leaves the case with no precedents; the review goes on.
decide      The Policy Engine maps current findings to a DecisionProposal; unresolved
            work after the round/attempt budget makes the case INCOMPLETE.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langgraph.graph import END, START, StateGraph

from roboguard import config, supervisor
from roboguard.adjudicator import adjudicate as adjudicate_conflict
from roboguard.checks import (
    complete_scopes,
    computed_fact_conflicts,
    disqualified_evidence_conflicts,
    reference_resolves,
    validate_findings,
)
from roboguard.contracts import (
    CaseContext,
    EvidenceRef,
    Finding,
    InvestigationTask,
    Obligation,
    Status,
)
from roboguard.evidence import CaseKey, EvidenceStore, enumerate_subjects
from roboguard.mcp_auth import ROLE_TOOLS, TokenIssuer
from roboguard.policy import PolicyPack
from roboguard.policy_engine import decide as engine_decide
from roboguard.precedents import PrecedentStore, describe_case
from roboguard.runner import Budget, SpecialistRun, run_specialist
from roboguard.scope import check_scope
from roboguard.specialists import (
    SpecialistSpec,
    check_coverage,
    intake_specialist,
    specialist_for,
    traits,
)
from roboguard.state import (
    Conflict,
    PlanStats,
    RerunSeed,
    ReviewState,
    TaskRecord,
    TrajectoryEvent,
    pair_key,
)
from roboguard.supervisor import REQUIRED_KINDS, WorkItem

MANAGER = "workflow manager"
# State of a run that ends before Intake (out of scope): no work, no findings.
_EMPTY_RUN: dict = {
    "catalog": [], "manifest": [], "obligations": [], "open_rules": [], "findings": {},
    "current": {}, "attempts": {}, "queue": [], "tasks": [], "conflicts": [],
    "seen_conflicts": [], "round": 0, "halted_reason": None,
}  # fmt: skip
DEFAULT_QUESTION = (
    "Evaluate the assigned rules for the listed subjects, or establish which subjects they "
    "apply to."
)
EXCERPT_CHARS = 400
Pair = tuple[str, str]


@dataclass(frozen=True)
class ReviewDeps:
    """Everything a review needs that is not case state. Built once per process."""

    pack: PolicyPack
    store: EvidenceStore
    model: BaseChatModel
    issuer: TokenIssuer
    mcp_url: str
    max_rounds: int = config.MAX_ROUNDS
    max_attempts: int = config.MAX_ATTEMPTS
    concurrency: int = config.MAX_CONCURRENCY
    budget: Budget = field(default_factory=Budget)
    # Precedent search runs only when both a store and an embeddings model are given.
    precedents: PrecedentStore | None = None
    embedder: Embeddings | None = None


def pin_case(
    store: EvidenceStore, key: CaseKey, pack: PolicyPack, reference_date: date
) -> CaseContext:
    """Lifecycle step 1 (Ingest): pin case revision, policy text and evidence snapshot."""
    case = store.case(key)
    return CaseContext(
        case_id=case.case_id,
        revision=case.revision,
        policy_id=pack.policy_id,
        policy_version=pack.version,
        policy_profile=pack.profile,
        policy_sha256=pack.sha256,
        reference_date=reference_date,
        evidence_snapshot_id=case.snapshot_id,
    )


class ReviewManager:
    def __init__(self, deps: ReviewDeps) -> None:
        self.d = deps
        check_coverage(deps.pack)  # fail closed before any case runs

    # ======================================================================== helpers

    @staticmethod
    def _key(state: ReviewState) -> CaseKey:
        ctx = state["context"]
        return ctx.case_id, ctx.revision

    @staticmethod
    def _event(
        state: ReviewState, actor: str, action: str, detail: str = ""
    ) -> list[TrajectoryEvent]:
        event = TrajectoryEvent(
            round=state.get("round", 0), actor=actor, action=action, detail=detail
        )
        return [*state.get("trajectory", []), event]

    @staticmethod
    def _registered(state: ReviewState) -> set[Pair]:
        return {(o.rule_id, o.subject_id) for o in state.get("obligations", [])}

    def _current(self, state: ReviewState) -> dict[Pair, Finding]:
        findings = state.get("findings", {})
        out = {}
        for pk, fid in state.get("current", {}).items():
            rule_id, subject_id = pk.split("|", 1)
            out[(rule_id, subject_id)] = findings[fid]
        return out

    def _outstanding(self, state: ReviewState) -> list[Pair]:
        current = self._current(state)
        attempts = state.get("attempts", {})
        return sorted(
            p
            for p in self._registered(state)
            if p not in current and attempts.get(pair_key(*p), 0) < self.d.max_attempts
        )

    def _open(self, state: ReviewState) -> list[str]:
        attempts = state.get("attempts", {})
        return [
            r
            for r in state.get("open_rules", [])
            if attempts.get(f"{r}|*", 0) < self.d.max_attempts
        ]

    def _unknowns(self, state: ReviewState) -> list[Pair]:
        attempts = state.get("attempts", {})
        return sorted(
            p
            for p, f in self._current(state).items()
            if f.status is Status.UNKNOWN and attempts.get(pair_key(*p), 0) < self.d.max_attempts
        )

    def _manifest_closed(self, state: ReviewState) -> list[str]:
        return sorted(
            p[0] for p, f in self._current(state).items() if f.finding_id.endswith(":manifest")
        )

    def _last_problem(self, state: ReviewState, pair: Pair) -> str:
        for rec in reversed(state.get("tasks", [])):
            for r in rec.rejected:
                if (r.rule_id, r.subject_id) == pair:
                    return r.reason
            if rec.error and pair in {(o.rule_id, o.subject_id) for o in rec.obligations}:
                return f"task failed: {rec.error[:120]}"
        return ""

    def _briefing(
        self, spec: SpecialistSpec, pairs: Iterable[Pair] | None, key: CaseKey
    ) -> list[str]:
        """Claim descriptors and cited-report excerpts for a specialist without case access."""
        if "get_case" in ROLE_TOOLS[spec.role]:
            return []
        content = self.d.store.content(key)
        claims = content.get("claims") or []
        subjects = (
            {s for _, s in pairs}
            if pairs is not None
            else {f"claim:{i}" for i in range(len(claims))}
        )
        reports = content.get("cited_reports") or []
        notes = []
        for i, claim in enumerate(claims):
            if f"claim:{i}" not in subjects:
                continue
            cited, rev = claim.get("cited_report"), claim.get("cited_report_revision")
            cites = f"{cited} rev {rev}" if rev else f"{cited}"
            note = f'claim:{i}: "{claim.get("text")}" (cites report {cites})'
            match = next(
                (
                    r
                    for r in reports
                    if r.get("report_id") == cited and (rev is None or r.get("revision") == rev)
                ),
                None,
            )
            if match and self.d.store.report_body_readable(key, match):
                excerpt = str(match.get("findings"))[:EXCERPT_CHARS]
                note += f'. Internal fact, cited report findings: "{excerpt}"'
            elif match:
                note += ". Internal fact: the cited report's content could not be retrieved."
            else:
                note += ". Internal fact: the cited report is not among the submitted reports."
            notes.append(note)
        return notes

    def _task(
        self,
        round_: int,
        n: int,
        capability: str,
        rule_ids: Iterable[str],
        subjects: Iterable[str],
        question: str,
    ) -> InvestigationTask:
        return InvestigationTask(
            task_id=f"r{round_}-t{n}-{capability}",
            capability=capability,
            rule_ids=tuple(dict.fromkeys(rule_ids)),
            subject_ids=tuple(dict.fromkeys(subjects)),
            question=question,
        )

    # ======================================================================== scope

    async def scope(self, state: ReviewState) -> dict:
        """Semantic scope check. A clear OUT_OF_SCOPE verdict ends the review as UNSUPPORTED
        without running any specialist; anything else proceeds to Intake."""
        if state.get("seed"):
            return {}  # a re-run reviews a case already found in scope
        content = self.d.store.content(self._key(state))
        verdict, error = await check_scope(self.d.model, self.d.pack, content)
        if verdict is None:
            return {
                "trajectory": self._event(
                    state, "scope check", "check failed; reviewing anyway", error or ""
                )
            }
        update: dict = {
            "trajectory": self._event(
                state, "scope check", verdict.verdict.replace("_", " ").lower(), verdict.reason
            )
        }
        if verdict.verdict == "OUT_OF_SCOPE":
            update |= {"unsupported_reason": verdict.reason, **_EMPTY_RUN}
        return update

    def after_scope(self, state: ReviewState) -> str:
        return "decide" if state.get("unsupported_reason") else "intake"

    # ======================================================================== intake

    async def intake(self, state: ReviewState) -> dict:
        if state.get("seed"):
            return self._reopen(state, state["seed"])
        ctx, key, pack = state["context"], self._key(state), self.d.pack
        catalog = enumerate_subjects(self.d.store.content(key))
        spec = intake_specialist()
        caps = sorted(spec.capabilities & pack.capabilities)
        task = InvestigationTask(
            task_id="r0-intake",
            capability=caps[0],
            rule_ids=tuple(r.rule_id for c in caps for r in pack.rules_for_capability(c)),
            question="Build the manifest: one entry for every rule in the rule index.",
        )
        run = await self._run(spec, task, ctx, catalog, None, [], [], build_manifest=True)
        registered: set[Pair] = set()
        findings: dict[str, Finding] = {}
        current: dict[str, str] = {}
        attempts: dict[str, int] = {}
        open_rules: list[str] = []
        notes: list[str] = []

        def accept(f: Finding) -> None:
            registered.add((f.rule_id, f.subject_id))
            findings[f.finding_id] = f
            current[pair_key(f.rule_id, f.subject_id)] = f.finding_id
            attempts[pair_key(f.rule_id, f.subject_id)] = 1

        by_rule = {m.rule_id: m for m in run.manifest}
        for rule in pack.rules.values():
            entry = by_rule.get(rule.rule_id)
            if entry is not None and entry.applicability == "APPLICABLE" and entry.subject_ids:
                registered.update((rule.rule_id, s) for s in entry.subject_ids)
            elif entry is not None and entry.applicability == "NOT_APPLICABLE":
                closed = self._close_not_applicable(rule, entry, task, spec, ctx, key)
                if isinstance(closed, Finding):
                    accept(closed)
                    continue
                notes.append(f"{rule.rule_id} N/A not accepted: {closed}")
            if not any(r == rule.rule_id for r, _ in registered):
                open_rules.append(rule.rule_id)

        record = self._record(0, task, spec, None, run, [], list(run.rejected))
        closed = sum(fid.endswith(":manifest") for fid in current.values())
        summary = (
            f"{len(registered)} obligations registered, {closed} rules closed as not "
            f"applicable, {len(open_rules)} open"
        )
        action = "built manifest" if run.manifest else "failed to build manifest"
        trajectory = self._event(state, spec.name, action, run.error or summary)
        for n in notes:
            trajectory.append(
                TrajectoryEvent(round=0, actor=MANAGER, action="kept rule open", detail=n)
            )
        return {
            "catalog": catalog,
            "manifest": list(run.manifest),
            "obligations": [Obligation(rule_id=r, subject_id=s) for r, s in sorted(registered)],
            "open_rules": open_rules,
            "findings": findings,
            "current": current,
            "attempts": attempts,
            "queue": [],
            "tasks": [record],
            "conflicts": [],
            "seen_conflicts": [],
            "round": 0,
            "trajectory": trajectory,
            "halted_reason": None,
            "decision": None,
        }

    def _reopen(self, state: ReviewState, seed: RerunSeed) -> dict:
        """Re-run after a reviewer rejection: keep findings for undisputed rules, reopen the
        disputed ones (their specialist re-establishes subjects), and skip Intake."""
        ctx, key = state["context"], self._key(state)
        reopened = [r for r in seed.reopen_rules if r in self.d.pack.rules]
        pins = (ctx.policy_id, ctx.policy_version, ctx.case_id, ctx.revision)
        kept = [
            f
            for f in seed.findings
            if f.rule_id not in reopened
            and (f.policy_id, f.policy_version, f.case_id, f.revision) == pins
        ]
        registered = {(f.rule_id, f.subject_id) for f in kept}
        registered |= {p for p in seed.pending if p[0] not in reopened}
        trajectory = self._event(
            state, "reviewer", "returned the case to the Supervisor", seed.reviewer_note
        )
        trajectory.append(
            TrajectoryEvent(
                round=0,
                actor=MANAGER,
                action="re-run after rejection",
                detail=f"kept {len(kept)} findings from review {seed.previous_review_id}; "
                f"reopened {', '.join(reopened) or 'no rules'}",
            )
        )
        return {
            "catalog": enumerate_subjects(self.d.store.content(key)),
            "manifest": [],
            "obligations": [Obligation(rule_id=r, subject_id=s) for r, s in sorted(registered)],
            "open_rules": reopened,
            "findings": {f.finding_id: f for f in kept},
            "current": {pair_key(f.rule_id, f.subject_id): f.finding_id for f in kept},
            "attempts": {pair_key(f.rule_id, f.subject_id): 1 for f in kept},
            "queue": [],
            "tasks": [],
            "conflicts": [],
            "seen_conflicts": [],
            "round": 0,
            "trajectory": trajectory,
            "halted_reason": None,
            "decision": None,
            "reviewer_note": seed.reviewer_note,
        }

    def _close_not_applicable(self, rule, entry, task, spec, ctx, key) -> Finding | str:
        """Intake N/A finding for a rule, or the reason the rule must stay open."""
        if traits(rule.capability).always_screen:
            return "its capability must always screen content Intake cannot see"
        if not rule.rule_na_permitted:
            return "the rule does not permit NOT_APPLICABLE as a whole"
        evidence = tuple(
            EvidenceRef(artifact=c.artifact, locator=c.pointer) for c in entry.evidence
        )
        if not evidence or not all(reference_resolves(self.d.store, key, r) for r in evidence):
            return "the manifest's N/A evidence is missing or does not resolve"
        return Finding(
            finding_id=f"{task.task_id}:{rule.rule_id}:manifest",
            policy_id=ctx.policy_id,
            policy_version=ctx.policy_version,
            case_id=ctx.case_id,
            revision=ctx.revision,
            rule_id=rule.rule_id,
            subject_id="submission",
            status=Status.NOT_APPLICABLE,
            rationale=entry.justification,
            evidence=evidence,
            task_id=task.task_id,
            agent=spec.name,
        )

    # ======================================================================== plan

    def _work_items(self, state: ReviewState) -> list[WorkItem]:
        """Everything the next plan may address, each with a stable short ID."""
        attempts = state.get("attempts", {})
        current = self._current(state)
        items: list[WorkItem] = []

        def add(kind, rule_id, subject_id=None, tries=0, note=""):
            work_id = f"W{len(items) + 1}"
            items.append(WorkItem(work_id=work_id, kind=kind, rule_id=rule_id,
                                  subject_id=subject_id, attempts=tries, note=note))  # fmt: skip

        for r, s in self._outstanding(state):
            add("PAIR", r, s, attempts.get(pair_key(r, s), 0), self._last_problem(state, (r, s)))
        for r in self._open(state):
            add("OPEN", r, None, attempts.get(f"{r}|*", 0))
        for r, s in self._unknowns(state):
            note = "requested: " + ("; ".join(current[(r, s)].requested_evidence) or "nothing")
            add("UNKNOWN", r, s, attempts.get(pair_key(r, s), 0), note)
        for r in self._manifest_closed(state):
            add("CLOSED", r)
        return items

    async def plan(self, state: ReviewState) -> dict:
        round_ = state["round"] + 1
        state = {**state, "round": round_}
        items = self._work_items(state)
        if not any(i.kind != "CLOSED" for i in items):
            return {
                "round": round_,
                "queue": [],
                "trajectory": self._event(state, MANAGER, "nothing left to investigate"),
            }
        message = supervisor.render_input(
            pack=self.d.pack,
            round_=round_,
            manifest=state.get("manifest", []),
            items=items,
            max_attempts=self.d.max_attempts,
            reviewer_note=state.get("reviewer_note"),
        )
        proposal, error, repaired = await supervisor.plan(self.d.model, message)
        queue, problems, stats = self._build_queue(round_, proposal, items)
        stats = stats.model_copy(update={"repaired": repaired, "failed": proposal is None})
        detail = error or (proposal.rationale if proposal else "")
        if repaired and proposal is not None:
            detail = f"(output repaired) {detail}"
        trajectory = self._event(
            state, "supervisor", "planned" if proposal else "planning failed", detail
        )
        trajectory.append(
            TrajectoryEvent(
                round=round_,
                actor=MANAGER,
                action="checked plan coverage",
                detail=f"plan covered {stats.planned}/{stats.required} required items; "
                f"{stats.backfilled} backfilled; {stats.invalid_ids} invalid IDs",
            )
        )
        for p in problems:
            trajectory.append(
                TrajectoryEvent(round=round_, actor=MANAGER, action="adjusted plan", detail=p)
            )
        for task, obligations in queue:
            pairs = (
                ", ".join(f"{o.rule_id}/{o.subject_id}" for o in obligations)
                if obligations
                else "subjects to establish: " + ", ".join(task.rule_ids)
            )
            trajectory.append(
                TrajectoryEvent(
                    round=round_, actor=MANAGER, action=f"queued {task.task_id}", detail=pairs
                )
            )
        return {
            "round": round_,
            "queue": queue,
            "trajectory": trajectory,
            "planning": [*state.get("planning", []), stats],
        }

    def _build_queue(self, round_, proposal, items):
        """Tasks from the plan's work IDs, plus default tasks for required items it missed.

        Each plan task's items are grouped by the capability of their rule, so a task that
        mixes specialists is split rather than rejected."""
        pack = self.d.pack
        by_id = {i.work_id: i for i in items}
        taken: set[str] = set()
        queue: list[tuple[InvestigationTask, list[Obligation] | None]] = []
        problems: list[str] = []
        invalid = 0

        def add(group: list[WorkItem], question: str) -> None:
            by_cap: dict[str, list[WorkItem]] = defaultdict(list)
            for item in group:
                by_cap[pack.rules[item.rule_id].capability].append(item)
            for cap, cap_items in sorted(by_cap.items()):
                pairs = [(i.rule_id, i.subject_id) for i in cap_items if i.subject_id]
                opens = [i.rule_id for i in cap_items if not i.subject_id]
                if pairs:
                    task = self._task(
                        round_, len(queue) + 1, cap, [r for r, _ in pairs],
                        [s for _, s in pairs], question,
                    )  # fmt: skip
                    queue.append((task, [Obligation(rule_id=r, subject_id=s) for r, s in pairs]))
                if opens:
                    queue.append(
                        (self._task(round_, len(queue) + 1, cap, opens, [], question), None)
                    )
            taken.update(i.work_id for i in group)

        for planned in proposal.tasks if proposal else []:
            unknown = [w for w in planned.work_ids if w not in by_id]
            if unknown:
                invalid += len(unknown)
                problems.append(f"ignored unknown work IDs {unknown}")
            group = [by_id[w] for w in dict.fromkeys(planned.work_ids) if w in by_id]
            add([i for i in group if i.work_id not in taken], planned.question)

        required = [i for i in items if i.kind in REQUIRED_KINDS]
        missed = [i for i in required if i.work_id not in taken]
        if missed:
            problems.append(f"added default tasks for {len(missed)} required items the plan missed")
            add(missed, DEFAULT_QUESTION)
        stats = PlanStats(
            round=round_,
            required=len(required),
            planned=len(required) - len(missed),
            backfilled=len(missed),
            followups=sum(i.kind == "UNKNOWN" and i.work_id in taken for i in items),
            reopened=sum(i.kind == "CLOSED" and i.work_id in taken for i in items),
            invalid_ids=invalid,
            repaired=False,
            failed=False,
        )
        return queue, problems, stats

    def after_plan(self, state: ReviewState) -> str:
        return "dispatch" if state.get("queue") else "decide"

    # ======================================================================== dispatch

    def _levels(self, queue) -> list[list]:
        caps = {t.capability for t, _ in queue}
        memo: dict[str, int] = {}

        def level(c: str) -> int:
            if c not in memo:
                prereqs = traits(c).prerequisites & caps
                memo[c] = 1 + max((level(p) for p in prereqs), default=-1)
            return memo[c]

        grouped: dict[int, list] = defaultdict(list)
        for item in queue:
            grouped[level(item[0].capability)].append(item)
        return [grouped[k] for k in sorted(grouped)]

    async def _run(
        self, spec, task, ctx, catalog, obligations, prior, notes, *, build_manifest=False
    ) -> SpecialistRun:
        return await run_specialist(
            spec,
            task,
            ctx,
            self.d.pack,
            catalog=catalog,
            model=self.d.model,
            issuer=self.d.issuer,
            mcp_url=self.d.mcp_url,
            obligations=obligations,
            prior_findings=prior,
            notes=notes,
            build_manifest=build_manifest,
            budget=self.d.budget,
        )

    def _record(self, round_, task, spec, obligations, run, accepted, rejected) -> TaskRecord:
        return TaskRecord(
            round=round_,
            task=task,
            specialist=spec.name,
            obligations=tuple(obligations or ()),
            accepted=tuple(f.finding_id for f in accepted),
            rejected=tuple(rejected),
            error=run.error,
            model_calls=run.model_calls,
            tool_calls=run.tool_calls,
            tokens=run.tokens,
        )

    async def dispatch(self, state: ReviewState) -> dict:
        ctx, key, pack, round_ = state["context"], self._key(state), self.d.pack, state["round"]
        catalog = state["catalog"]
        catalog_ids = {s.subject_id for s in catalog}
        s = {
            "obligations": list(state["obligations"]),
            "open_rules": list(state["open_rules"]),
            "findings": dict(state["findings"]),
            "current": dict(state["current"]),
            "attempts": dict(state["attempts"]),
            "tasks": list(state["tasks"]),
            "conflicts": list(state["conflicts"]),
            "trajectory": list(state["trajectory"]),
        }
        semaphore = asyncio.Semaphore(self.d.concurrency)

        async def execute(task: InvestigationTask, obligations: list[Obligation] | None):
            spec = specialist_for(task.capability)
            prereqs = traits(task.capability).prerequisites
            pairs = [(o.rule_id, o.subject_id) for o in obligations] if obligations else None
            current = self._current({**state, **s})
            prior = [
                f
                for p, f in current.items()
                if pack.rules[p[0]].capability in prereqs or (pairs and p in pairs)
            ]
            notes = self._briefing(spec, pairs, key)
            seed = state.get("seed")
            if seed and set(task.rule_ids) & set(seed.reopen_rules):
                question = (
                    f"{task.question}\n\nA human reviewer returned this case: {seed.reviewer_note}"
                )
                task = task.model_copy(update={"question": question})
            async with semaphore:
                run = await self._run(spec, task, ctx, catalog, obligations, prior, notes)
            return task, spec, obligations, run

        for level in self._levels(state["queue"]):
            results = await asyncio.gather(*(execute(t, o) for t, o in level))
            for task, spec, obligations, run in results:
                self._merge(s, round_, task, spec, obligations, run, ctx, catalog_ids)

        merged = {**state, **s}
        new = self._detect_conflicts(merged)
        return {
            **s,
            "queue": [],
            "conflicts": [*s["conflicts"], *new],
            "seen_conflicts": [*state["seen_conflicts"], *(c.conflict_id for c in new)],
        }

    def _merge(
        self, s: dict, round_, task, spec, obligations, run: SpecialistRun, ctx, catalog_ids
    ) -> None:
        pairs = {(o.rule_id, o.subject_id) for o in obligations} if obligations else None
        for p in pairs or ():
            s["attempts"][pair_key(*p)] = s["attempts"].get(pair_key(*p), 0) + 1
        if pairs is None:
            for r in task.rule_ids:
                s["attempts"][f"{r}|*"] = s["attempts"].get(f"{r}|*", 0) + 1
        accepted, rejected = validate_findings(
            run.findings,
            task=task,
            agent=spec.name,
            context=ctx,
            store=self.d.store,
            catalog_ids=catalog_ids,
            expected_pairs=pairs,
            inspected=complete_scopes(run.observations),
        )
        registered = {(o.rule_id, o.subject_id) for o in s["obligations"]}
        for f in accepted:
            p = (f.rule_id, f.subject_id)
            if pairs is None:
                self._register_open_rule_finding(s, f, registered)
            prev_id = s["current"].get(pair_key(*p))
            prev = s["findings"].get(prev_id) if prev_id else None
            s["findings"][f.finding_id] = f
            s["current"][pair_key(*p)] = f.finding_id
            if prev and prev.status is not Status.UNKNOWN and prev.status is not f.status:
                s["conflicts"].append(
                    Conflict(
                        conflict_id=f"revised:{f.finding_id}",
                        kind="REVISED_FINDING",
                        rule_id=f.rule_id,
                        subject_id=f.subject_id,
                        finding_id=f.finding_id,
                        related_finding_ids=(prev.finding_id,),
                        facts=(
                            f"an earlier finding was {prev.status.value}; "
                            f"the follow-up found {f.status.value}",
                        ),
                    )
                )
        all_rejected = [*run.rejected, *rejected]
        s["tasks"].append(
            self._record(round_, task, spec, obligations, run, accepted, all_rejected)
        )
        statuses = ", ".join(f"{f.rule_id}/{f.subject_id}={f.status.value}" for f in accepted)
        detail = run.error or statuses or "no findings"
        if all_rejected:
            detail += f"; {len(all_rejected)} rejected"
        s["trajectory"].append(
            TrajectoryEvent(
                round=round_, actor=spec.name, action=f"completed {task.task_id}", detail=detail
            )
        )

    def _register_open_rule_finding(self, s: dict, f: Finding, registered: set[Pair]) -> None:
        """An open (or reopened) rule's specialist established a subject: register it."""
        rule = f.rule_id
        if rule in s["open_rules"]:
            s["open_rules"].remove(rule)
        manifest_na = s["current"].get(pair_key(rule, "submission"), "")
        if manifest_na.endswith(":manifest") and f.subject_id != "submission":
            # a reopened rule: the specialist's findings replace Intake's N/A
            del s["current"][pair_key(rule, "submission")]
            s["obligations"] = [
                o for o in s["obligations"] if (o.rule_id, o.subject_id) != (rule, "submission")
            ]
            registered.discard((rule, "submission"))
        if (rule, f.subject_id) not in registered:
            s["obligations"].append(Obligation(rule_id=rule, subject_id=f.subject_id))
            registered.add((rule, f.subject_id))
            s["attempts"][pair_key(rule, f.subject_id)] = max(
                1, s["attempts"].get(pair_key(rule, f.subject_id), 0)
            )

    def _detect_conflicts(self, state: ReviewState) -> list[Conflict]:
        key = self._key(state)
        content = self.d.store.content(key)
        readable = {
            r.get("artifact_id")
            for r in content.get("cited_reports") or []
            if self.d.store.report_body_readable(key, r)
        }
        current = list(self._current(state).values())
        found = computed_fact_conflicts(
            current,
            pack=self.d.pack,
            content=content,
            readable_reports=readable,
        ) + disqualified_evidence_conflicts(current, pack=self.d.pack, catalog=state["catalog"])
        seen = set(state.get("seen_conflicts", [])) | {
            c.conflict_id for c in state.get("conflicts", [])
        }
        return [c for c in found if c.conflict_id not in seen]

    # ======================================================================== adjudicate

    async def adjudicate(self, state: ReviewState) -> dict:
        if not state.get("conflicts"):
            return {}
        findings, current = dict(state["findings"]), dict(state["current"])
        trajectory = list(state["trajectory"])
        for c in state["conflicts"]:
            if current.get(pair_key(c.rule_id, c.subject_id)) != c.finding_id:
                continue  # superseded by a later finding before adjudication
            resolved = await adjudicate_conflict(
                self.d.model, c, findings, self.d.pack.rules[c.rule_id], state["context"]
            )
            findings[resolved.finding_id] = resolved
            current[pair_key(c.rule_id, c.subject_id)] = resolved.finding_id
            trajectory.append(
                TrajectoryEvent(
                    round=state["round"],
                    actor="adjudicator",
                    action=f"resolved {c.kind.lower()} conflict",
                    detail=f"{c.rule_id}/{c.subject_id} -> {resolved.status.value}",
                )
            )
        return {"findings": findings, "current": current, "conflicts": [], "trajectory": trajectory}

    def after_adjudicate(self, state: ReviewState) -> str:
        if state["round"] >= self.d.max_rounds:
            return "decide"
        if self._outstanding(state) or self._open(state) or self._unknowns(state):
            return "plan"
        return "decide"

    # ======================================================================== recall

    async def recall(self, state: ReviewState) -> dict:
        ctx = state["context"]
        content = self.d.store.content(self._key(state))
        description = describe_case(content, self._current(state).values())
        result: dict = {
            "case_description": description,
            "case_embedding": None,
            "precedents": [],
        }
        if self.d.precedents is None or self.d.embedder is None:
            result["trajectory"] = self._event(state, MANAGER, "precedent search off")
            return result
        try:
            vector = await self.d.embedder.aembed_query(description)
            matches = self.d.precedents.search_precedents(
                vector,
                policy_id=ctx.policy_id,
                policy_version=ctx.policy_version,
                embedding_model=config.EMBEDDING_MODEL,
                top_k=config.PRECEDENT_TOP_K,
                min_similarity=config.PRECEDENT_MIN_SIMILARITY,
            )
        except Exception as e:  # a failed search must not stop the review: decide without
            result["trajectory"] = self._event(
                state, MANAGER, "precedent search failed", f"{type(e).__name__}: {e}"[:300]
            )
            return result
        result["case_embedding"] = vector
        result["precedents"] = matches
        found = "; ".join(
            f"{m.case_id} ({m.source.value.lower()}, {m.similarity:.2f}, "
            f"tier {m.highest_tier or 'none'})"
            for m in matches
        )
        result["trajectory"] = self._event(
            state,
            MANAGER,
            f"found {len(matches)} similar past decisions",
            found or f"none at or above similarity {config.PRECEDENT_MIN_SIMILARITY}",
        )
        return result

    # ======================================================================== decide

    def decide(self, state: ReviewState) -> dict:
        current = self._current(state)
        unresolved = sorted(p for p in self._registered(state) if p not in current)
        open_rules = state.get("open_rules", [])
        halted = None
        if unresolved or open_rules:
            parts = [f"{len(unresolved)} obligations without a finding"] if unresolved else []
            parts += [f"open rules {', '.join(open_rules)}"] if open_rules else []
            halted = "investigation budget exhausted with " + " and ".join(parts)
        decision = engine_decide(
            self.d.pack,
            state["context"],
            state["obligations"],
            list(current.values()),
            halted_reason=halted,
            unsupported_reason=state.get("unsupported_reason"),
            precedents=state.get("precedents", []),
        )
        trajectory = self._event(
            state,
            "policy engine",
            "proposed decision",
            f"{decision.assessment.value}, tier {decision.highest_tier or 'none'}, "
            f"action {decision.primary_action}",
        )
        return {"decision": decision, "halted_reason": halted, "trajectory": trajectory}


def build_graph(deps: ReviewDeps):
    m = ReviewManager(deps)
    g = StateGraph(ReviewState)
    g.add_node("scope", m.scope)
    g.add_node("intake", m.intake)
    g.add_node("plan", m.plan)
    g.add_node("dispatch", m.dispatch)
    g.add_node("adjudicate", m.adjudicate)
    g.add_node("recall", m.recall)
    g.add_node("decide", m.decide)
    g.add_edge(START, "scope")
    g.add_conditional_edges("scope", m.after_scope, ["intake", "decide"])
    g.add_edge("intake", "plan")
    # every path to decide goes through recall, so no case is decided without a search
    g.add_conditional_edges("plan", m.after_plan, {"dispatch": "dispatch", "decide": "recall"})
    g.add_edge("dispatch", "adjudicate")
    g.add_conditional_edges("adjudicate", m.after_adjudicate, {"plan": "plan", "decide": "recall"})
    g.add_edge("recall", "decide")
    g.add_edge("decide", END)
    return g.compile()


async def review_case(
    deps: ReviewDeps,
    context: CaseContext,
    on_event: Callable[[TrajectoryEvent], None] | None = None,
    seed: RerunSeed | None = None,
) -> ReviewState:
    """Run one complete review. Never raises for agent failures: they surface as UNKNOWN
    findings or an INCOMPLETE decision. `on_event` receives each trajectory event as soon
    as the graph step that produced it finishes (for live progress). `seed` makes this a
    re-run after a reviewer rejection."""
    state: ReviewState = {}
    seen = 0
    async for state in build_graph(deps).astream(
        {"context": context, "seed": seed},
        config={"recursion_limit": 100},
        stream_mode="values",
    ):
        events = state.get("trajectory", [])
        if on_event:
            for event in events[seen:]:
                on_event(event)
        seen = len(events)
    return state
