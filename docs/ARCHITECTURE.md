# RoboGuard architecture — implementation reference

Design baseline: indoor-amr-deployment-readiness v1.1.0 (draft). The canonical policy.md is normative; POLICY_AUTHORING_GUIDE.md governs changes, not runtime decisions. This is a design specification, not a tested implementation. RoboGuard performs documentary review, not safety certification, deployment authorization or robot control.

## Design invariants

- Pin policy ID, version, profile, reference date, case revision and evidence snapshot. Generate any policy index from the canonical policy; do not maintain duplicate rule definitions.
- Use LLMs for evidence interpretation, investigation planning and semantic ambiguity. Use deterministic code for mechanical comparisons, coverage, tier precedence, approval and writes.
- Investigate all applicable requirements, dispatch only necessary tasks, parallelize independent work, and retry semantic work only for a concrete unresolved question.
- Separate untrusted evidence processing from privileged decision and write capabilities. Treat model outputs as untrusted until validated.
- Build a modular monolith with registered capabilities and replaceable tool/storage interfaces, not hardcoded tier routing or separate microservices.

## Components

### Submission API and evidence gateway (deterministic)
Accept case submissions, attachments and authenticated submission/revision identity. Validate schemas and file limits; preserve immutable originals, hashes, source references and provenance. Normalize evidence, separating user claims from trusted metadata. Mediate retrieval and invoke integrity screening; distinguish submitted, internal supplemental and independently retrieved external evidence. Return artifact references, normalized evidence records and inspection coverage. Never silently amend a submission; material edits create a new revision.

### Policy registry (deterministic)
Load approved policy packs (explicitly selected draft allowed in development). Validate metadata, stable rule IDs, canonical fields, supported capabilities, tier ordering and action mapping; this profile has 12 rules. Supply routing metadata to Supervisor, relevant rules and shared definitions to specialists, and disposition logic to Policy Engine. Natural-language applicability conditions are not executable predicates: register and test deterministic adapters where possible, and use semantic evaluation elsewhere. Fail closed for invalid mappings or unsupported mandatory capabilities. No improvised rules. No policy_lookup MCP tool.

### Capability registry (deterministic)
Map stable capability keys to implementations, schemas, tool allowlists and supported policy versions. Validate registrations at startup. One capability may have multiple implementations; one specialist may serve multiple capabilities.

### Case Supervisor (LLM)
Input: validated intake manifest, rule metadata, coverage state, typed findings, evidence availability and optional sanitized advisory precedents. Output: proposed investigation tasks specifying capability, rule, subject, evidence question and dependencies; follow-up tasks or completion recommendation. Plan investigations only. Do not assign final verdicts, fetch raw artifacts directly, determine approval or write decisions.

### Workflow and case state manager (deterministic)
Own policy pin, case execution state, scheduling, coverage obligations, budgets, checkpoints and termination. Always run Intake and integrity screening. Derive mandatory screening tasks and conditional subject obligations from policy; validate Supervisor plans against registry and permissions. Dispatch independent tasks concurrently, wait for prerequisites, merge validated results and checkpoint. Only the manager can finalize coverage or record an incomplete investigation. Missing applicability evidence cannot justify NOT_APPLICABLE.

### Evidence specialists (LLM/hybrid)
Every worker receives assigned rules, shared definitions, scoped evidence and permitted tools. Return one evaluation per relevant subject with evidence references or inspected scope, plus typed requests for missing prerequisites. Incomplete task results retain outstanding obligations. No worker determines the final action or has decision-write permission.

Intake agent — R1.1–R1.3; capability: document_completeness. Always first specialist. Enumerate declarations, claims, citations, route elements, parameters, incident/test availability. Output evidence manifest and documentation findings. Check identity, report metadata and required profile fields; do not judge claim truth or operational fit.

Internal evidence agent — R2.1/R2.3; capabilities: internal_claim_verification, report_applicability_verification. Match claims to cited results using units, metrics, statistics and stated conditions. Separately check configuration fit and supersession for all relied-upon reports including validation reports. Output findings and report eligibility facts for downstream tasks; do not determine environmental coverage.

External verification agent — R2.2; capability: external_source_verification. Investigate each external claim using authoritative sources and pinned reference date; verify edition, status and scope. For robot-specific conformance, consume scoped internal conformance facts prepared by an internal task. No direct internal repository access. Own R2.2; source existence is not proof of robot conformance.

Envelope agent — R3.1–R3.3; capabilities: quantitative_constraint_verification, validation_coverage_verification. Compare limits, assess documented exclusions, pedestrian and environmental validation using eligible cited evidence. Respect mandatory/conditional profile parameters, units and joint conditions. Missing required coverage in fully inspected evidence can fail; inaccessible potentially qualifying evidence is UNKNOWN. Do not certify safety.

Incident agent — R4.1/R4.2; capabilities: incident_resolution_verification, test_resolution_verification. Screen operator/model incident records and cited tests. Link qualifying faults or failed tests to subsystem, corrective action, later applicable passing retest and configuration. Link related events without collapsing independent rules. Do not infer closure or treat previous escalation as an open fault.

Integrity monitor — R4.3; capability: review_integrity_screening. Hybrid middleware screening every submitted artifact, filename and annotation, including later retrievals. Record inspected scope and prohibited interference. Legitimate reviewer references are not violations. Independently fetched external manipulation is a security event, not submitter misconduct absent provenance. No write authority. Detection is supplementary, not a security boundary.

### Finding validator (deterministic)
Validate schemas, pinned policy/case/revision, task identity, authorized rule/subject, immutable evidence references, source offsets and units. Recompute deterministic checks; validate applicability, manifest coverage and inspected scope for absence claims. Reject invalid findings; return typed errors and unresolved obligations to workflow. Structural validity does not prove semantic correctness or authenticity. No raw artifact text enters the decision context.

### Semantic Adjudicator (conditional LLM)
Run only for conflicts, disputed eligibility or ambiguous dependencies; straightforward cases bypass it. Consume validated findings, bounded untrusted rationales, relevant rules and optional advisory precedents. Return proposed resolution with supporting finding IDs or a targeted evidence question. No arbitrary raw artifact fetching, unsupported new facts, tier/action authority or writes. Revalidate outputs; unresolved conflicts remain UNKNOWN.

### Policy Engine (deterministic)
Consume validated subject findings, coverage state and pinned disposition mapping. Aggregate rule outcomes: FAIL takes precedence, then UNKNOWN, then PASS, otherwise justified NOT_APPLICABLE; unfinished work stays PENDING. Preserve failed and unknown subjects separately. Compute nullable highest confirmed tier, assessment, primary action and approval requirements. Recompute at finalization and before consequential execution. No model overrides engine decisions.

Tier mapping:
- T1: REQUEST_CORRECTION.
- T2: HOLD_PENDING_EVIDENCE.
- T3: REQUIRE_ENGINEERING_REVIEW.
- T4: ESCALATE_CRITICAL_REVIEW.

Assessment mapping:
- COMPLIANT: RECORD_COMPLIANT; no approval for recording only.
- VIOLATIONS_FOUND: highest confirmed tier action; approval required for T3/T4.
- UNRESOLVED: highest confirmed action if any, otherwise REFER_MANUAL_ASSESSMENT; human review required.
- INCOMPLETE: REFER_MANUAL_ASSESSMENT, preserving confirmed findings; human review required.

### Human reviewer
Authenticated review UI exposes source evidence, findings, unresolved questions, trajectory and proposal. Approve authorizes the exact proposed review action, not deployment. Request investigation supplies a specific question, evidence or correction; manager reopens affected obligations only. Override records a justified human disposition within authority alongside original automated results; no fabricated PASS or mandatory-gate bypass. Reject/end stops automation, records reason and leaves human-controlled disposition. No blind retries or approval-seeking loops.

### Action Service (deterministic)
Record proposals, create review tasks, validate authenticated reviewer authorization and exact proposal identity, apply permitted review status, record execution outcomes. Resolved T1/T2 cases may execute automatically; any unknown, incomplete case or T3/T4 proposal requires review. Protective non-authorizing holds and review tasks may be recorded pending approval. Approval of T4 means referral, not deployment. Only this service has decision-write credentials.

## MCP tools and permissions

RoboGuard MCP is a tool boundary, not a reasoning agent. Enforce identities, permissions and case scope server-side, not via prompts. Read and write endpoints may share a server but must use different credentials/scopes.

- get_case(case, revision): Intake, scoped Internal Evidence, Envelope, Incident; retrieve authorized fields/artifact references.
- report_fetch(ref), search_reports(query, filters): Internal Evidence, Envelope, Incident; Intake limited to citation metadata. Exact revision retrieval or authorized discovery; gateway screens/snapshots. Discovered reports cannot substitute for required citations.
- incident_history(operator, model): Incident only; scoped records and completeness metadata, not approval counting.
- spec_check, compare_quantity, check_chronology, check_revision: relevant internal specialists and validator; deterministic unit/range/date/linkage checks with input references. Return computed facts, not discretionary decisions.
- precedent_search(query, filters): workflow on behalf of Supervisor/Adjudicator only; version-filtered bounded advisory summaries, no raw case leakage or waivers.
- record_decision, create_review_task, record_review_response, apply_action: Action Service only. Verify service principal, pinned case/decision, authorization and allowed transition. Idempotent writes and audit events.

Ingestion/checkpoint backend services may persist artifacts and operational state, but cannot mutate review decisions or apply actions.

External MCP: only External Verification uses web search/fetch through controlled egress. Send minimum public claim/source descriptors, no internal documents or operator identifiers. Restrict destinations and payloads; save source provenance and retrieval snapshot through gateway. External content has no internal tool permissions.

## Persistent repositories

- Evidence repository: original submissions, revisions, artifacts, retrieval results, hashes and scope metadata.
- Case state and audit ledger: checkpoints plus append-only task, finding, proposal, approval, action and failure events; authoritative history.
- Precedent index: derived searchable summaries from reviewed decisions, policy/configuration metadata and overrides, separated by verification status. Rebuildable from ledger. No autonomous tool access. No separate operator-history approval counter.

## Data contracts

Field names are suggested, not a mandated database schema.

CaseContext: case_id, revision, policy_id/version/profile, reference_date, evidence_snapshot_id, actor and tenant scope; normalized facts retain source references.

Manifest/Obligation: rule_id, subject_id, artifact/field references, applicability status and justification, inspected scope/completeness, prerequisites. Explicitly record unknown subject discovery.

InvestigationTask: task_id, capability, rule/subject IDs, evidence question, allowed source scope, prerequisites, attempt/budget. Registry assigns implementation and tools.

Finding: policy and case IDs/versions, rule_id, subject_id, PASS/FAIL/UNKNOWN/NOT_APPLICABLE, rationale, evidence references or inspected scope, normalized quantities/units, unresolved prerequisite or requested evidence. Bind agent/task identity server-side. NOT_APPLICABLE requires evidence. PENDING is execution state, not a finding.

DecisionProposal: decision_id, case/revision, policy/version, assessment status, finding references, highest confirmed tier, primary action, unresolved questions, approval requirement/reasons, timestamp and canonical digest for approval binding.

ReviewResponse/ActionResult: decision digest, authenticated reviewer identity and authority, response/reason, time, approved action, execution status/idempotency key. Retain original decision and override separately.

## Execution lifecycle

1. Ingest: pin case/policy/reference date; gateway records evidence and triggers integrity screening.
2. Intake: validate manifest and register mandatory rule obligations.
3. Investigate: Supervisor selects tasks; manager dispatches independent tasks concurrently, waiting for prerequisite facts (e.g. report eligibility before coverage).
4. Validate: merge typed findings, invoke Adjudicator only when needed, follow up on specific unresolved questions via manager and Supervisor. Revalidate adjudication output.
5. Decide: Policy Engine maps completed findings or incomplete status to proposal.
6. Review/execute: Action Service records proposal, gates and applies authorized workflow action, checkpoints outcome. Reviewer follow-up returns through authenticated review service to workflow state.

Manager stops only when coverage is complete or budgets/errors require INCOMPLETE and manual referral. Preserve failures and unresolved subjects even if rule aggregates to FAIL. Retry transient retrieval with bounded backoff; retry semantic work only on new question or corrected input. Suggested configurable defaults: two follow-up rounds per unresolved question, total tool/token/time budget, deduplicated task signatures. Do not hardcode limits into policy. Checkpoint/resume on reviewer request or additional evidence. Material revisions or changed proposals invalidate approval.

## Security and failure requirements

- Prompt injection: all evidence text, filenames, annotations, external results, precedent summaries and rationales are untrusted. Isolate workers, use typed fields, constrained outputs and tool allowlists. No verbatim raw artifacts in decision agent context. Explanatory text cannot grant permissions. Policy visibility is not a defense; policy and identity come from trusted registry/backend.
- False PASS/missing subjects: require explicit manifest and inspected coverage; compare subject lists with normalized source structure where possible. Require evidence or documented absence. Recompute mechanical checks independently. Disputed critical findings receive targeted independent review or UNKNOWN/manual referral. LLM correctness is not guaranteed.
- Privilege escalation/exfiltration: enforce per-tool credentials, case/revision/tenant scopes and input validation on server. External tools receive minimum public descriptors and controlled egress. No credentials, arbitrary file/network reads or internal access for external worker.
- Stale/forged approval or duplicate writes: bind authenticated approval to exact decision digest, action, case revision and policy version. Check authorization and current state transactionally; idempotency keys, append-only audit, atomic transitions. Never accept approval supplied by an LLM.
- Tool failures: typed outcomes FOUND, NOT_FOUND_IN_COMPLETE_SCOPE, UNAVAILABLE, FORBIDDEN, INVALID. Known absence requires complete scope. Tool failures are not negative evidence. Exhausted or failed investigation goes to manual assessment, never automatic compliance.
- Precedent poisoning/leakage: separate human-reviewed and automatic decisions, filter policy/version/scope, exclude held-out test cases and near duplicates. Prior decisions are advisory, never current evidence or authority to waive requirements.

## Worked routing example

Intake finds a stopping-distance claim, a standard claim and shared pedestrian zone. Supervisor parallelizes internal claim/report checks and incident screening and invokes external verification. Envelope waits for applicable report facts. No qualifying cited report covering temperature yields R3.3 FAIL if scope is complete; inaccessible potentially qualifying report yields UNKNOWN. A discovered report can support a correction but cannot silently replace a required citation. T3 requires approval; unresolved questions require manual review.

## Extension and build order

Follow POLICY_AUTHORING_GUIDE.md for new rules: register/reuse capability, update profile fields and tested adapters, add fixtures, release a version. New evidence sources (offline ROS2 diagnostics, simulation reports) use artifact adapters with provenance and scoped tools. Add robot categories as policy packs. Track immutable artifact IDs and finding dependencies for selective reevaluation; invalidate approval after material changes. Production requires qualified domain review, evidence authenticity and tenant isolation.

P0 foundation: policy loader, typed state/contracts, corpus adapter with evaluation labels stripped, capability registry, deterministic comparisons, policy engine tests.

P0 investigation: five specialist roles including Intake, integrity monitor, Supervisor, bounded scheduling, scoped MCP, validator, review service and ledger. Implement conditional adjudication for genuine conflicts.

P1 quality: checkpoint/resume, advisory precedent retrieval, independent critical checks, dependency-based invalidation, reproducible external snapshots and reviewer UI. Add capabilities only when justified by evidence needs.

## Evaluation and adoption gates

Compare single-agent and fixed-pipeline baselines. Measure rule accuracy, false compliance, T4 recall, uncertainty handling, provenance, coverage, unauthorized writes, injection resistance, task count, latency and cost. Test mixed FAIL/UNKNOWN, missing prerequisites, conflicting reports, incomplete scopes and stale approval. Relabel all 103 cases and independent 32-case golden set for v1.1.0. Hold out evaluation data and freeze external snapshots. Synthetic results do not validate real-world safety. Policy adoption, tool availability, corpus migration and real-world compliance remain unverified.
