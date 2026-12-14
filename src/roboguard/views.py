"""Reviewer UI pages: case queue, review a case, review history, and the result view.

Untrusted text (submissions, evidence values, model rationales) is rendered only as plain
text, code, JSON or tables, never Markdown.
"""

from __future__ import annotations

import asyncio
import hmac
import json
from typing import Any

import streamlit as st

from roboguard import config
from roboguard.database import COMPLETED, FAILED, RUNNING, ReviewDetail
from roboguard.review_queue import STATUS_ORDER, build_queue, status_counts
from roboguard.service import (
    UPLOAD_PREFIX,
    DecisionMismatch,
    ReviewActionError,
    Runtime,
    UnsupportedSubmission,
)
from roboguard.state import TrajectoryEvent

ASSESSMENT_LABELS = {
    "COMPLIANT": ("Compliant", "green"),
    "VIOLATIONS_FOUND": ("Violations found", "red"),
    "UNRESOLVED": ("Unresolved", "orange"),
    "INCOMPLETE": ("Incomplete", "gray"),
    "UNSUPPORTED": ("Unsupported: outside the policy's scope", "violet"),
}
MAX_EVIDENCE_CHARS = 800
WORKFLOW_LABELS = {
    "AWAITING_APPROVAL": "Awaiting approval",
    "APPLIED": "Applied",
    "APPROVED": "Approved",
    "REJECTED": "Rejected",
}


def _case_name(rt: Runtime, key: tuple[str, int]) -> str:
    """A short human name for a case: its robot model and deployment site."""
    content = rt.service.case_content(key)
    plan = content.get("deployment_plan") or {}
    robot = content.get("robot") or {}
    return f"{robot.get('model', '?')} · {plan.get('site', '?')}"


def _case_label(rt: Runtime, key: tuple[str, int]) -> str:
    return f"{key[0]} (rev {key[1]}) · {_case_name(rt, key)}"


# ==================================================================================== review page


def review_page(rt: Runtime) -> None:
    st.title("Review a deployment submission")
    st.caption(
        f"Policy {rt.pack.policy_id} {rt.pack.version} ({rt.pack.status}) · "
        f"model {rt.model_name} · reference date {config.REFERENCE_DATE or 'today'}"
    )
    unlocked = _access_granted()
    sources = ["Dataset case", "Upload JSON", "Paste JSON"] if unlocked else ["Dataset case"]
    source = st.radio("Submission", sources, horizontal=True)
    key = _choose_case(rt, source)
    if key is None:
        return

    with st.expander("Submission content", expanded=False):
        st.json(rt.service.case_content(key), expanded=False)

    busy = rt.review_lock.locked()
    if busy:
        st.info(
            "Another review is running. Reviews run one at a time to respect the model's "
            "rate limit."
        )
    if st.button("Run review", type="primary", disabled=busy or not unlocked):
        _run(rt, key)

    if review_id := st.session_state.get("review_id"):
        st.divider()
        result_view(rt, review_id)


def _access_granted() -> bool:
    """True if no access code is configured or this session has entered it."""
    if config.ACCESS_CODE is None or st.session_state.get("access_granted"):
        return True
    placeholder = st.empty()
    with placeholder.form("access"):
        st.write(
            "Running reviews and uploading submissions require an access code. "
            "Review history is open to everyone."
        )
        code = st.text_input("Access code", type="password")
        submitted = st.form_submit_button("Unlock")
    if submitted and hmac.compare_digest(code.encode(), config.ACCESS_CODE.encode()):
        st.session_state["access_granted"] = True
        placeholder.empty()
        return True
    if submitted:
        st.error("Incorrect access code.")
    return False


def _choose_case(rt: Runtime, source: str) -> tuple[str, int] | None:
    if source == "Dataset case":
        keys = [k for k in rt.service.cases() if not k[0].startswith(UPLOAD_PREFIX)]
        return st.selectbox("Case", keys, format_func=lambda k: _case_label(rt, k))
    if source == "Upload JSON":
        uploaded = st.file_uploader("Submission JSON", type=["json"])
        raw = uploaded.getvalue().decode("utf-8", errors="replace") if uploaded else None
    else:
        raw = st.text_area(
            "Submission JSON", height=240, placeholder='{"robot": {...}, "deployment_plan": {...}}'
        )
    if not raw:
        uploads = [k for k in rt.service.cases() if k[0].startswith(UPLOAD_PREFIX)]
        if uploads:
            return st.selectbox(
                "Or a previous upload", uploads, format_func=lambda k: _case_label(rt, k)
            )
        return None
    try:
        key = rt.service.submit(json.loads(raw))
    except json.JSONDecodeError as e:
        st.error(f"Not valid JSON: {e}")
        return None
    except UnsupportedSubmission as e:
        st.error(
            "Unsupported submission: RoboGuard reviews indoor AMR deployment submissions only."
        )
        st.text(str(e))
        return None
    st.success(f"Submission accepted as {key[0]}")
    return key


def _run(rt: Runtime, key: tuple[str, int]) -> None:
    if not rt.review_lock.acquire(blocking=False):
        st.warning("Another review started just now; try again when it finishes.")
        return
    try:
        with st.status("Running review…", expanded=True) as status:

            def show(event: TrajectoryEvent) -> None:
                detail = f" | {event.detail[:200]}" if event.detail else ""
                status.text(f"[round {event.round}] {event.actor}: {event.action}{detail}")

            review_id = asyncio.run(rt.service.review(key, on_event=show))
            detail = rt.service.detail(review_id)
            ok = detail is not None and detail.summary.status == COMPLETED
            status.update(
                label="Review complete" if ok else "Review failed",
                state="complete" if ok else "error",
            )
    finally:
        rt.review_lock.release()
    st.session_state["review_id"] = review_id


# ===================================================================================== queue page


def queue_page(rt: Runtime) -> None:
    st.title("Case queue")
    st.caption(
        "Every case with the status of its latest review. Cases awaiting your approval are "
        "listed first. Select a case to see its decision and evidence, approve or reject it, "
        "or run its first review."
    )
    rows = build_queue(
        rt.service.cases(), rt.service.latest_reviews(), lambda key: _case_name(rt, key)
    )
    counts = status_counts(rows)
    for col, (status, n) in zip(st.columns(len(counts) or 1), counts.items(), strict=False):
        col.metric(status, n)

    # Offer every status so the filter keeps its choices as cases change status.
    shown = st.multiselect("Show statuses", list(STATUS_ORDER), default=list(STATUS_ORDER))
    search = st.text_input("Filter by case ID or name", placeholder="case-071").strip().lower()
    visible = [
        r
        for r in rows
        if r.status in shown and (not search or search in f"{r.case_id} {r.name}".lower())
    ]
    if not visible:
        st.info("No cases match these filters.")
        return
    table = [
        {
            "case": r.case_id,
            "rev": r.key[1],
            "name": r.name,
            "status": r.status,
            "assessment": r.review.assessment if r.review else None,
            "tier": r.review.highest_tier if r.review else None,
            "proposed action": r.review.primary_action if r.review else None,
            "last reviewed": r.last_reviewed.strftime("%Y-%m-%d %H:%M") if r.review else None,
        }
        for r in visible
    ]
    # No widget key: Streamlit then resets the selection whenever the table changes, so a
    # row number can never point at a different case after filtering or a status change.
    selection = st.dataframe(table, hide_index=True, on_select="rerun", selection_mode="single-row")
    picked = selection.selection.rows
    if not picked:
        return
    row = visible[picked[0]]
    st.divider()
    if row.review is None:
        _queue_run(rt, row.key, "not reviewed yet")
        return
    result_view(rt, row.review.id)
    if row.review.status in (FAILED, RUNNING):  # a crash or an interrupted review
        _queue_run(rt, row.key, "run it again")


def _queue_run(rt: Runtime, key: tuple[str, int], note: str) -> None:
    """Show a case's submission and let an unlocked reviewer run a review of it."""
    # Case text is untrusted, so the name is shown as plain text, never in a Markdown heading.
    st.subheader(f"{key[0]} (revision {key[1]}): {note}")
    st.text(_case_name(rt, key))
    with st.expander("Submission content", expanded=False):
        st.json(rt.service.case_content(key), expanded=False)
    if not _access_granted():
        return
    busy = rt.review_lock.locked()
    if busy:
        st.info("Another review is running. Reviews run one at a time.")
    if st.button("Run review", type="primary", disabled=busy, key=f"queue-run-{key}"):
        # _run records the new review's ID; clear any older one so that if this run never
        # starts (another review took the lock), no unrelated review is shown here.
        st.session_state.pop("review_id", None)
        _run(rt, key)
        if review_id := st.session_state.get("review_id"):
            st.divider()
            result_view(rt, review_id)  # the queue shows the new status on the next refresh


# =================================================================================== history page


def history_page(rt: Runtime) -> None:
    st.title("Review history")
    case_filter = st.text_input("Filter by case ID", placeholder="case-071").strip() or None
    reviews = rt.service.history(limit=200, case_id=case_filter)
    if not reviews:
        st.info("No reviews yet. Run one from the Review page.")
        return
    rows = [
        {
            "started": r.started_at.strftime("%Y-%m-%d %H:%M"),
            "case": r.case_id,
            "rev": r.revision,
            "status": r.status,
            "assessment": r.assessment,
            "tier": r.highest_tier,
            "proposed action": r.primary_action,
            "human review": r.requires_human_review,
            "workflow": WORKFLOW_LABELS.get(r.workflow, ""),
            "model": r.model,
        }
        for r in reviews
    ]
    selection = st.dataframe(rows, hide_index=True, on_select="rerun", selection_mode="single-row")
    picked = selection.selection.rows
    if picked:
        st.divider()
        result_view(rt, reviews[picked[0]].id)


# ==================================================================================== result view


def result_view(rt: Runtime, review_id: str) -> None:
    detail = rt.service.detail(review_id)
    if detail is None:
        st.error("Review not found.")
        return
    s = detail.summary
    st.subheader(f"Review of {s.case_id} (revision {s.revision})")
    if s.status == FAILED:
        st.error(
            "The review could not complete because of a system error. No decision was recorded."
        )
        st.code(detail.error or "", language=None)
        return
    if s.status == RUNNING:
        st.info("This review has not finished (it may have been interrupted).")
        return

    _headline(detail)
    if rerun_id := _reviewer_panel(rt, detail):
        st.divider()
        result_view(rt, rerun_id)  # show the new decision instead of the rejected one
        return
    tabs = st.tabs(
        [
            "Rules",
            "Findings and evidence",
            "Past decisions used",
            "Trajectory",
            "Provenance and audit",
        ]
    )
    with tabs[0]:
        _rules(rt, detail)
    with tabs[1]:
        _findings(rt, detail)
    with tabs[2]:
        _precedents(detail)
    with tabs[3]:
        st.dataframe(detail.trajectory, hide_index=True)
    with tabs[4]:
        _provenance(rt, detail)


def _headline(detail: ReviewDetail) -> None:
    d = detail.decision or {}
    label, color = ASSESSMENT_LABELS.get(d.get("assessment"), (d.get("assessment"), "gray"))
    st.badge(label, color=color)
    cols = st.columns(3)
    cols[0].metric("Highest confirmed tier", d.get("highest_tier") or "None")
    cols[1].metric("Proposed action", d.get("primary_action"))
    cols[2].metric("Status", WORKFLOW_LABELS.get(detail.summary.workflow, "—"))
    st.caption(
        "Status changes for T3/T4, unresolved and incomplete decisions apply only after a "
        "reviewer approves. Actions change the review status only; RoboGuard performs "
        "documentary review and does not certify safety or authorize deployment."
    )
    if reasons := d.get("review_reasons"):
        st.text("Why review is required:\n" + "\n".join(f"- {r}" for r in reasons))
    if questions := d.get("unresolved_questions"):
        st.write("**Unresolved questions**")
        st.dataframe(
            [
                {
                    "rule": q["rule_id"],
                    "subject": q["subject_id"],
                    "evidence needed": "; ".join(q["requested_evidence"]) or "(manual assessment)",
                }
                for q in questions
            ],
            hide_index=True,
        )


def _reviewer_panel(rt: Runtime, detail: ReviewDetail) -> str | None:
    """Approve or reject the decision; returns the re-run's review ID after a rejection.
    Reviewer text is shown back as plain text only."""
    workflow = detail.summary.workflow
    if detail.rerun_of:
        r = detail.rerun_of
        st.info(
            f"Re-run of review {r['review_id']} after {r['reviewer']} rejected it, "
            f"reopening {', '.join(r['reopened_rule_ids'])}. Reviewer note:"
        )
        st.text(r["note"])
    if workflow == "APPROVED" and detail.applied_action:
        st.success(f"Approved by {detail.applied_action['applied_by']}; status change applied.")
    if workflow == "REJECTED" and detail.override:
        o = detail.override
        st.warning(f"Rejected by {o['reviewer']}. Corrected outcome: {o['corrected_assessment']}"
                   f" (tier {o['corrected_tier'] or 'none'}). Note:")  # fmt: skip
        st.text(o["note"])
        if o["rerun_review_id"]:
            st.caption(f"Re-run: review {o['rerun_review_id']} (newest entry in Review history).")
    if workflow not in ("AWAITING_APPROVAL", "APPLIED"):
        return None
    if config.ACCESS_CODE is not None and not st.session_state.get("access_granted"):
        st.caption("Enter the access code on the Review page to approve or reject decisions.")
        return None

    review_id, digest = detail.summary.id, detail.decision_digest
    decision = detail.decision or {}
    system_failing = [
        r for r, o in decision.get("rule_outcomes", {}).items() if o["status"] == "FAIL"
    ]
    with st.expander("Reviewer decision", expanded=workflow == "AWAITING_APPROVAL"):
        reviewer = st.text_input("Your name", key=f"reviewer-{review_id}")
        approved = rejected = False
        if workflow == "AWAITING_APPROVAL":
            with st.form(f"approve-{review_id}"):
                approval_note = st.text_input("Approval note (optional)")
                approved = st.form_submit_button("Approve", type="primary")
        with st.form(f"reject-{review_id}"):
            st.write("Reject: say what is wrong, the rules that actually fail, and which rules to "
                     "re-investigate. Other findings are kept.")  # fmt: skip
            note = st.text_area("What is wrong (required)")
            rules = list(rt.pack.rules)
            failing = st.multiselect("Rules that actually fail", rules, default=system_failing)
            reopen = st.multiselect(
                "Rules to re-investigate (default: rules where you disagree)", rules
            )
            rejected = st.form_submit_button("Reject and re-run")
    # Act outside the form and expander, so a re-run's result can render at top level.
    if approved:
        _approve(rt, review_id, digest, reviewer, approval_note)
    if rejected:
        reopen = reopen or sorted(set(failing) ^ set(system_failing))
        return _reject(rt, review_id, digest, reviewer, note, failing, reopen)
    return None


def _approve(rt: Runtime, review_id: str, digest: str, reviewer: str, note: str) -> None:
    if not reviewer.strip():
        st.error("Enter your name.")
        return
    try:
        rt.service.approve(review_id, digest, reviewer=reviewer.strip(), note=note)
    except (ReviewActionError, DecisionMismatch) as e:
        st.error(str(e))
        return
    st.success("Approved. The status change is applied.")


def _reject(rt, review_id, digest, reviewer, note, failing, reopen) -> str | None:
    if not reviewer.strip():
        st.error("Enter your name.")
        return None
    if not rt.review_lock.acquire(blocking=False):
        st.warning("Another review is running; try again when it finishes.")
        return None
    try:
        with st.status("Re-running the reopened rules…", expanded=True) as status:

            def show(event: TrajectoryEvent) -> None:
                detail = f" | {event.detail[:200]}" if event.detail else ""
                status.text(f"[round {event.round}] {event.actor}: {event.action}{detail}")

            try:
                new_id = asyncio.run(
                    rt.service.reject_and_rerun(
                        review_id,
                        digest,
                        reviewer=reviewer.strip(),
                        note=note,
                        failing_rules=failing,
                        reopen_rules=reopen,
                        on_event=show,
                    )
                )
            except (ReviewActionError, DecisionMismatch) as e:
                status.update(label="Rejection not recorded", state="error")
                st.error(str(e))
                return None
            status.update(label="Re-run complete", state="complete")
    finally:
        rt.review_lock.release()
    st.session_state["review_id"] = new_id
    st.success("Rejection recorded. The new decision is shown below.")
    return new_id


def _rules(rt: Runtime, detail: ReviewDetail) -> None:
    outcomes = (detail.decision or {}).get("rule_outcomes", {})
    st.dataframe(
        [
            {
                "rule": rid,
                "title": rt.pack.rules[rid].title if rid in rt.pack.rules else "",
                "tier": o["tier_id"],
                "status": o["status"],
                "failed subjects": ", ".join(o["failed_subjects"]),
                "unresolved subjects": ", ".join(o["unknown_subjects"] + o["pending_subjects"]),
                "notes": "; ".join(o["notes"]),
            }
            for rid, o in outcomes.items()
        ],
        hide_index=True,
    )


def _evidence_value(rt: Runtime, key: tuple[str, int], ref: dict[str, Any]) -> str:
    if key not in rt.store.case_keys():
        return "(case content unavailable)"
    found, value = rt.store.resolve(key, ref["artifact"], ref["locator"])
    if not found:
        return "(reference does not resolve)"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= MAX_EVIDENCE_CHARS else text[:MAX_EVIDENCE_CHARS] + " …"


def _findings(rt: Runtime, detail: ReviewDetail) -> None:
    key = (detail.summary.case_id, detail.summary.revision)
    outcomes = (detail.decision or {}).get("rule_outcomes", {})
    by_rule: dict[str, list[dict]] = {}
    for f in detail.findings:
        by_rule.setdefault(f["rule_id"], []).append(f)
    for rid, outcome in outcomes.items():
        title = rt.pack.rules[rid].title if rid in rt.pack.rules else ""
        with st.expander(f"{rid} · {title} · {outcome['status']}"):
            for f in by_rule.get(rid, []):
                st.write(f"**{f['subject_id']}**: {f['status']} (by {f['agent']})")
                st.text(f["rationale"])
                for ref in f["evidence"]:
                    st.caption(f"Evidence: {ref['artifact']} {ref['locator']}")
                    st.code(_evidence_value(rt, key, ref), language=None, wrap_lines=True)
                if f["inspected_scope"]:
                    st.caption("Inspected scope: " + "; ".join(f["inspected_scope"]))
                if f["requested_evidence"]:
                    st.caption("Evidence requested: " + "; ".join(f["requested_evidence"]))
            if not by_rule.get(rid):
                st.text("No finding recorded for this rule.")


def _precedents(detail: ReviewDetail) -> None:
    used = (detail.decision or {}).get("precedents_used", [])
    if not used:
        st.text("No similar past decision was found for this case.")
        return
    st.dataframe(
        [
            {
                "case": p["case_id"],
                "decided by": p["source"].lower(),
                "similarity": p["similarity"],
                "assessment": p["assessment"],
                "tier": p["highest_tier"] or "none",
                "rules": ", ".join(p["rule_ids"]),
                "reason": p["reason"],
            }
            for p in used
        ],
        hide_index=True,
    )


def _provenance(rt: Runtime, detail: ReviewDetail) -> None:
    ctx = (detail.decision or {}).get("context", {})
    st.json(
        {
            "review_id": detail.summary.id,
            "policy": detail.policy,
            "policy_sha256": ctx.get("policy_sha256"),
            "reference_date": detail.reference_date,
            "evidence_snapshot_id": ctx.get("evidence_snapshot_id"),
            "model": detail.summary.model,
            "usage": detail.usage,
            "decision_digest": detail.decision_digest,
            "halted_reason": detail.halted_reason,
            "human_review_task": detail.review_task,
        }
    )
    st.write("**Audit events**")
    st.dataframe(rt.service.repo.events(detail.summary.id), hide_index=True)
    if detail.planning:
        st.write(
            "**Supervisor plan coverage** (required work the plan covered vs the manager filled in)"
        )
        st.dataframe(detail.planning, hide_index=True)
    st.write("**Specialist tasks**")
    st.dataframe(
        [
            {
                "round": t["round"],
                "task": t["task"]["task_id"],
                "specialist": t["specialist"],
                "accepted": len(t["accepted"]),
                "rejected": len(t["rejected"]),
                "error": t["error"],
                "model calls": t["model_calls"],
                "tool calls": t["tool_calls"],
            }
            for t in detail.tasks
        ],
        hide_index=True,
    )
