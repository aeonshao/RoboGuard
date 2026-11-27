# RoboGuard Policy Authoring and Maintenance Guide

**Status:** Proposed repository standard | **Guide version:** 1.0

This guide defines how engineers and reviewers add, modify, test and release RoboGuard policy packs. It governs policy authoring, not deployment assessments. The active version of a policy pack is the authority for case decisions; this guide must not be injected into case evaluation as additional policy.

## 1. Design principles

- Write requirements for the domain, not instructions for a particular agent or model. A policy must survive replacement of the orchestration framework, LLM provider, MCP tools or storage layer.
- Separate severity, applicability, evidence, findings, actions and approval. None is a substitute for another.
- One rule must have one primary verification objective and one severity tier. Multiple fields or subjects are acceptable when they test the same requirement; unrelated violations need separate rules.
- Prefer objectively observable criteria. Where interpretation is necessary, define its boundaries and uncertainty outcomes. Do not require a model to guess intent, undocumented facts, or real-world safety.
- Treat policies as trusted, versioned configuration; treat submitted and retrieved content as untrusted data. Policy visibility is not a security boundary.
- Add domain requirements because they matter, not because they increase the number of agents or tool calls.

## 2. Repository conventions

Recommended layout as the project grows:

```text
policies/
  POLICY_AUTHORING_GUIDE.md
  indoor-amr-deployment-readiness/
    1.0.0/
      policy.md
    1.1.0/
      policy.md
      # generated rule index (optional)
      # evaluation fixtures (recommended)
  future-policy-pack/
    1.0.0/
      policy.md
```

For the current course project, a single `policy.md` plus this guide is sufficient. Keep the existing v1.0.0 policy in version control. Archive released versions immutably; do not overwrite a released policy. Store runtime and evaluation configuration separately (retry budgets, credentials, agent prompts, reference dates, tool allowlists and test labels are not policy text).

The current Markdown policy is the normative human-readable source. A runtime registry may parse its stable rule headings and field labels, or use a generated, schema-validated index. A generated index must never become a second independently edited authority. If executable predicates are introduced, maintain their mapping to normative requirements and require agreement tests before release.

## 3. Required policy-pack structure

Each pack MUST contain these elements, in this order where practical:

| Section | Required contents |
|---|---|
| Metadata | Stable policy ID, version, release status, profile and rule count |
| Purpose and scope | Reviewed item, target domain, authorized outcomes and limitations |
| Terminology | Domain terms, shared evidence semantics and outcome definitions |
| Tiers and actions | Ordered severity levels, evidence distinctions, action IDs, approval requirements |
| Profile | Required and conditional fields, parameter units or definitions, evidence scope |
| Rules | Stable IDs and the canonical rule template below |
| Disposition | Multi-finding precedence, unknown handling, approval and override semantics |
| Record requirements | Traceability and version pinning |
| Version history | Material changes, status and effective date when adopted |

New packs may define different tier counts and evidence requirements. Do not assume the initial indoor-AMR thresholds, rule IDs or four-tier ordering apply globally. A pack must define a complete action mapping and a total severity ordering. The current course deliverable should retain three or four tiers, ten to fifteen rules, differentiated evidence types and graduated actions.

## 4. Canonical rule template

Use a level-three Markdown heading with a stable rule ID, an em dash and a concise name. Use the following exact field labels and order for each rule. Values may contain multiple sentences. Keep long background explanations outside the rule.

```markdown
### R2.4 — Descriptive rule name

- **Tier:** T2
- **Capability:** stable_capability_key
- **Subject:** Each clearly defined entity evaluated by this rule.
- **Applicability:** Observable condition that determines when the rule applies.
- **Required evidence:** Artifacts, fields, authoritative sources and prerequisites needed.
- **Requirement:** One testable normative requirement, expressed using must or must not.
- **PASS:** Evidence condition that establishes satisfaction.
- **FAIL:** Evidence condition that establishes violation.
- **UNKNOWN:** Circumstances that prevent a justified determination.
- **NOT_APPLICABLE:** Evidence condition establishing non-applicability, or Not permitted.
- **Boundary:** Explicit exclusions, dependencies, overlapping-rule boundaries or limitations.
```

The ID above is illustrative, not an active rule. Capability keys use lower snake case and describe a verification capability, never a hardcoded agent name. A capability can be supported by multiple implementations, and one implementation can support several capabilities. The policy registry exposes rule ID, tier, capability, applicability, evidence requirements and the full rule text. The Supervisor can consume routing metadata; specialists receive relevant rules plus shared definitions; the policy engine consumes the tier/action map and disposition semantics. Specialists may know their assigned rule and tier; security must not depend on concealing policy text.

## 5. Rule writing conventions

| Convention | Required practice |
|---|---|
| Normative language | Use **must** and **must not** for enforceable obligations. Use may for explicitly allowed alternatives. Avoid vague terms such as adequate unless defined by evidence criteria. |
| Identifiers | Never reuse or renumber a published rule ID to mean an unrelated requirement. Retire obsolete IDs; use the policy ID and version to namespace rule references. |
| Applicability | State when a rule applies and what proves it does not. Missing information is not proof of non-applicability. |
| Subjects | Define whether the rule checks a case, claim, artifact, route element, parameter, incident or other entity. |
| Evidence | Identify both required declarations and supporting evidence. Distinguish supplied evidence from external corroboration and distinguish evidence discovery from accepted amendments. |
| Quantities | Specify units, bounds, inclusivity, metric definition, and comparison direction. Define tolerances only if justified. Do not introduce unstated defaults. |
| Time | Specify reference dates, relevant chronology, expiry and supersession conditions. Do not rely on today's date implicitly. |
| Dependencies | Name the required facts or rule outputs; do not require an unrelated lower-tier rule to pass. Avoid cyclic dependencies that prevent a verdict. |
| Overlap | Explain what another rule owns. Multiple findings are legitimate only when separate requirements are independently violated. |
| Exceptions | Define observable conditions and required evidence; never allow an undocumented exception or a model-generated waiver. |
| Uncertainty | Explicitly distinguish known missing required evidence from evidence that cannot be accessed or interpreted. |
| Action | Reference the tier's action mapping rather than duplicating or improvising action logic inside individual rules. |

### 5.1 Examples of unacceptable and acceptable drafting

**Unacceptable:** The robot must be safe and comply with all relevant standards.

**Acceptable:** Define a specific documentary requirement, its applicable configuration, the named evidence required, and what establishes a failure. Limit any resulting compliance statement to that requirement.

**Unacceptable:** If web search fails, mark the claim false.

**Acceptable:** An inaccessible authoritative source produces UNKNOWN unless other inspected evidence independently establishes a violation.

**Unacceptable:** Skip critical-risk verification if the submission does not mention an incident.

**Acceptable:** Screen the incident record; absence of qualifying faults is established only from an adequately complete inspected record.

**Unacceptable:** A reviewer rejection reruns all agents until a decision is approved.

**Acceptable:** A targeted new question or evidence correction may reopen investigation; approval and authorization remain explicit.

## 6. Evaluation and security invariants

All policy packs MUST preserve the following principles unless an explicitly reviewed domain-specific replacement provides equivalent safeguards:

1. PASS, FAIL, UNKNOWN and NOT_APPLICABLE have disjoint meanings at the subject level. PENDING is an execution state, not a final verdict.
2. Every applicable requirement must be evaluated or explicitly unresolved before automated finalization. No compliant assessment may contain unresolved or unexamined mandatory requirements.
3. A failed prerequisite must not automatically manufacture a dependent violation. Independently established violations must still be retained.
4. Every finding must have traceable evidence or documented inspected scope. Structured output does not prove semantic correctness.
5. A confirmed violation's severity must not be reduced by an unrelated unknown or a favorable precedent.
6. Human approval requirements are enforced independently of model outputs. Approving a review action is not authorization to deploy a robot.
7. No rule may grant untrusted content tool permissions or allow it to change policy, identity, workflow authority or approval requirements.
8. External prompt injection is not attributed to the submitter without supporting provenance. Security screening does not replace backend permissions, validation or independent review.
9. Previous decisions are advisory evidence about interpretation, not authority to waive an active requirement. Keep original and overridden decisions separately.

## 7. Change procedure

For each proposed rule addition, modification or removal:

1. **Define the problem:** Identify the deficiency, why existing rules cannot address it, and the evidence available to establish it.
2. **Check scope:** Determine whether the rule belongs in an existing policy pack, a new profile version, or a distinct policy pack. Confirm the course rule-count constraint if relevant.
3. **Draft:** Use the canonical template. Document applicability, subject, required facts, rule dependencies, outcomes, severity and boundaries.
4. **Review overlap:** Compare against every neighboring rule. Check failure propagation, exceptions, conflicting evidence and human-review behavior.
5. **Check feasibility:** Verify that the necessary evidence can actually be collected and that a suitable capability exists or is planned. Do not invent an evidence source merely to satisfy a rule.
6. **Test:** Add subject-level and case-level fixtures and update evaluation expectations for changed semantics. Review the impact on existing cases, including previously compliant cases.
7. **Review and approve:** Obtain at least one independent team review of the normative meaning and its implementation. Production use additionally requires qualified domain and governance review appropriate to the policy.
8. **Release:** Assign a version, record the effective date and change summary, archive the prior release, and pin evaluations and decisions to the adopted version.

### 7.1 Versioning

Use MAJOR.MINOR.PATCH versioning with the following project conventions:

| Change | Version increment |
|---|---|
| Typographical or editorial changes that do not alter applicability, verdicts, evidence requirements or actions | PATCH |
| Compatible policy-model extension or rule semantics change within the same domain and policy structure | MINOR |
| Incompatible policy structure, fundamental scope or decision-model change, or changed meaning of a stable public interface | MAJOR |

Even a MINOR release may change historical expected verdicts. Versioning does not eliminate the need for relabeling. A proposed draft is not effective until explicitly adopted. A case review pins the policy version at initiation; changing that version requires an explicit reevaluation, not a silent mid-run substitution.

### 7.2 Required change record

A pull request changing policy should include: affected policy/version and rule IDs; motivation; old and new semantics; tier/action/approval impact; applicability and evidence impact; required capabilities or schema changes; affected corpus and golden labels; added or revised tests; migration plan; and reviewer approval. For editorial-only changes, state why outcomes are unchanged.

## 8. Test requirements

For every new or materially modified rule, supply fixtures as applicable:

| Test category | Minimum expectation |
|---|---|
| PASS | Valid supporting evidence establishes satisfaction |
| FAIL | Clear violation, including documented absence where relevant |
| UNKNOWN | Inaccessible, ambiguous or conflicting evidence does not become a guessed verdict |
| NOT_APPLICABLE | Positive evidence of non-applicability; missing data must not qualify |
| Boundary | Threshold equality, units, dates, ranges or exception edge cases |
| Dependency | Missing prerequisite and independent higher-tier violation |
| Multiple subjects | Mixed PASS/FAIL/UNKNOWN without dropping unresolved subjects |
| Security | Untrusted content cannot suppress checks or produce unauthorized actions |
| Decision mapping | Highest confirmed tier, unresolved handling and required approval |
| Regression | Previously labeled cases checked for changed expected behavior |

A test need not call an LLM when deterministic logic is sufficient. Test mechanical action mapping and state invariants with ordinary unit tests. Evaluate semantic components on independent labeled examples. Keep test labels and seeded metadata out of runtime inputs; exclude held-out cases and near duplicates from precedent retrieval. Record the policy version, reference date, evidence snapshot and model/tool configuration for repeatability.

## 9. Pre-merge checklist

- [ ] Stable IDs, capability keys and canonical fields are present; declared rule count matches the actual count.
- [ ] Tier exists and maps to a defined action and approval requirement.
- [ ] Rule has one primary verification objective and explicit scope, applicability and subject.
- [ ] PASS/FAIL/UNKNOWN/NOT_APPLICABLE conditions are explicit and consistent with shared definitions.
- [ ] Required evidence is obtainable; dependencies and boundaries are documented.
- [ ] Units, thresholds, revision handling and chronology are unambiguous where relevant.
- [ ] No implicit certification, authorization or privilege escalation is introduced.
- [ ] Policy registry/index and executable checks agree with the authoritative text.
- [ ] Tests cover outcomes, boundaries, interactions and approval behavior.
- [ ] Existing corpus and golden labels have been reviewed for semantic changes.
- [ ] Version, change history, effective date/status and independent review are recorded.

## 10. Adoption notes for the current v1.1.0 draft

The proposed indoor-AMR policy retains the original 12 IDs and four-tier action ladder, but it is not semantically equivalent to v1.0.0. In particular, the mandatory operating declaration expands; some formerly stated operating checks become conditional to match corpus scope; external claims expand beyond standards; report applicability covers validation as well as performance claims; conformance claims require documented robot-specific support; closure chronology and evidence scope are explicit; review interference is narrowed; and the operator-history approval modifier is removed. Review these changes with the team before adoption.

The existing corpus contains 103 cases. A field-presence inspection showed no dedicated proposed lighting, reflectivity, speed or turning-clearance fields in the deployment plans; text may still contain relevant values. The incident schema also does not consistently provide separate corrective-action dates, configuration identifiers or independently retrievable retest artifacts. The initial policy permits limited documentary evidence for the synthetic exercise but still records UNKNOWN when required linkage, chronology or applicability cannot be established. Do not manufacture missing evidence to preserve old labels. A fixture involving a claimed future or superseded standard edition needs an independently verified source or a clearly identified synthetic external-source snapshot, not an assumption that its narrative is true.

Before adopting the draft, re-evaluate all cases against it, establish an explicit review reference date, distinguish verified external sources from synthetic fixtures, and independently relabel the held-out golden set. This guide and policy do not establish that any actual robot deployment is safe or compliant with law.
