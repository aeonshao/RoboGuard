---
policy_id: fixture-pack
version: '0.1.0'
status: adopted
rule_count: 3
profile: fixture-profile
---

# Fixture policy (test data only)

Synthetic pack used to prove the registry parses any guide-conformant pack: three
tiers with non-T-style IDs, columns in a different order, and both N/A variants.

## Terminology

Shared definitions live here.

## Tiers and actions

| Approval required | Tier | Default action ID |
|---|---|---|
| No | LOW | NOTE_IT |
| No | MID | ASK_FOR_MORE |
| Yes | HIGH | STOP_AND_REVIEW |

## Rules

### A-1 — Always applies

- **Tier:** LOW
- **Capability:** cap_alpha
- **Subject:** the submission
- **Applicability:** Every submission.
- **Required evidence:** The submission.
- **Requirement:** The submission must exist.
- **PASS:** It exists.
- **FAIL:** It does not.
- **UNKNOWN:** It cannot be inspected.
- **NOT_APPLICABLE:** Not permitted.
- **Boundary:** None.

### B-1 — Partly conditional

- **Tier:** MID
- **Capability:** cap_beta
- **Subject:** each widget
- **Applicability:** Every submission; individual widgets may be out of scope.
- **Required evidence:** Widget list.
- **Requirement:** Widgets must be listed.
- **PASS:** Listed.
- **FAIL:** Not listed.
- **UNKNOWN:** List unreadable.
- **NOT_APPLICABLE:** Not permitted for the rule as a whole; a single widget may be.
- **Boundary:** None.

### C-1 — Conditional

- **Tier:** HIGH
- **Capability:** cap_alpha
- **Subject:** each gadget
- **Applicability:** A gadget is present.
- **Required evidence:** Gadget record.
- **Requirement:** Gadgets must be safe.
- **PASS:** Safe.
- **FAIL:** Unsafe.
- **UNKNOWN:** Undetermined.
- **NOT_APPLICABLE:** Inspection establishes that no gadget is present.
- **Boundary:** None.
