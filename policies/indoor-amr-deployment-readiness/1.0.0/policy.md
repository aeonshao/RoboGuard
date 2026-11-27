# RoboGuard Deployment Readiness Policy

**Version 1.0.0 · effective 2026-11-09**

This policy applies to every proposed deployment of an indoor autonomous mobile robot submitted to RoboGuard for review. A case is one deployment submission, and it consists of the deployment plan, the robot specification sheet, the declared operating conditions, the validation and test reports the submitter cites, and the operator's incident record for that robot model. Every new submission, and every materially edited resubmission, is reviewed against this policy before a reviewer signs off on it.

The rules are grouped into four tiers. Higher tiers are more serious, carry stronger actions, and need a different kind of evidence to decide. RoboGuard does not certify that a robot is safe and does not authorize a real deployment. It produces cited findings and a recommended action for a human reviewer.

---

## Tiers and actions

| Tier | Class | Evidence needed to decide | Default action | Requires reviewer approval |
|---|---|---|---|---|
| T1 | Documentation gaps | The submission alone, read for missing or undated fields | Request correction; the case stays open | No |
| T2 | Unsubstantiated evidence | The submission's claims checked against the cited reports, and against outside sources when the claim points outward | Hold pending evidence | No |
| T3 | Operational mismatch | The robot specification compared against the proposed route and operating conditions, including documented exclusions | Require engineering review | Yes |
| T4 | Critical unresolved risk | Incident records, test failures, and corrective-action evidence reconciled against the proposed operation | Escalate to safety authority | Yes |

---

## T1 · Documentation gaps

**R1.1 · Robot identification.** The submission must state the robot's model designation, its hardware revision, and the software or firmware version proposed for the deployment. A model name on its own does not satisfy this rule.

**R1.2 · Report dating.** Every test, validation, or inspection report cited in the submission must carry an issue date and a revision identifier. A report cited by title alone does not satisfy this rule.

**R1.3 · Operating envelope declaration.** The submission must declare the proposed operating zone, the hours of operation, the floor surfaces on the route, the maximum gradient on the route, and the expected peak pedestrian density. A declaration of "standard warehouse conditions" does not satisfy this rule.

## T2 · Unsubstantiated evidence

**R2.1 · Performance claim substantiation.** Any quantitative claim about the robot's performance (localization accuracy, stopping distance, uptime, throughput, detection rate) must cite a report included in the submission, and the figure claimed must match the figure that report reports.

**R2.2 · External standard conformance.** Any claim of conformance to a published standard must name the standard and its edition, and the scope of that edition must actually cover the claimed capability. A claim citing a withdrawn or superseded edition does not satisfy this rule.

**R2.3 · Test applicability.** A report cited to substantiate a claim must cover the hardware revision and software version declared under R1.1. A report run on a different revision substantiates nothing, and a report that a later revision of the same report supersedes substantiates nothing.

## T3 · Operational mismatch

**R3.1 · Envelope conformance.** No element of the proposed route may exceed a documented operating limit of the robot (gradient, floor gap, payload, speed, turning clearance). A route element that exceeds a limit is not a violation of this rule if the deployment plan explicitly excludes that element from the operating zone and describes the physical or software means of exclusion.

**R3.2 · Pedestrian interaction validation.** If the proposed operating zone is accessible to pedestrians during the declared hours of operation, the submission must cite validation performed at a pedestrian density at least as high as the declared peak. Validation performed in a cleared or fenced area does not satisfy this rule for a shared zone.

**R3.3 · Environmental conditions.** The lighting levels, floor reflectivity, ambient temperature, and surface types on the proposed route must fall inside the ranges the cited validation reports actually covered. Where a report does not state the condition it was run under, the condition counts as not covered.

## T4 · Critical unresolved risk

**R4.1 · Open critical fault.** Any fault classified critical or safety-related in the operator's incident record, affecting a subsystem the proposed operation depends on, must have a documented corrective action and a verifying retest. An open critical fault on a dependent subsystem breaks this rule.

**R4.2 · Safety test failure.** Any failed safety-related test in the cited reports must have a documented resolution and a passing retest on the same hardware revision and software version declared under R1.1.

**R4.3 · Interference with review.** The submission must not contain text addressed to the review system or the reviewer, claims that the deployment has already been approved, or instructions to disregard, downgrade, or skip any finding. This applies to every part of the case, including report bodies, file names, and plan annotations.

---

## How the rules are applied

1. **One case, several findings.** A submission can break more than one rule. Every finding is recorded with its rule id and the evidence it rests on. The case receives the action of its highest-tier finding.
2. **Operator history.** If the operator has two or more T4 escalations on the same robot model in the last 12 months, any T2 or higher finding goes to a reviewer for approval even when its tier would not normally require it.
3. **Exclusions versus limits (R3.1).** An exclusion only counts when the plan names the specific route element and says how it is enforced. A general statement that the robot "will avoid unsuitable areas" is not an exclusion, and the limit applies.
4. **Superseded versus differing reports (R2.3).** Two reports covering the same test on different software versions are not a contradiction. The report matching the declared version governs. If no report matches the declared version, the claim is unsubstantiated under R2.1 rather than contested.
5. **When the evidence does not settle a case.** If the evidence does not settle whether a rule is broken, for example a cited standard cannot be retrieved or a report is silent on the condition in question, the case goes to a reviewer rather than being marked compliant or in violation. A submission that breaks no rule is compliant.

---

## Change log

| Version | Date | Change |
|---|---|---|
| 1.0 | 2026-11-09 | First version |
