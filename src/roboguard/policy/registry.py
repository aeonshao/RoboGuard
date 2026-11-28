"""Policy registry: loads, validates and serves versioned policy packs.

Architecture placement: "Policy registry (deterministic)" in docs/ARCHITECTURE.md.
Consumers:
    * Case Supervisor      -> routing metadata (rule ID, tier, capability, applicability)
    * Evidence specialists -> full text of assigned rules plus shared sections
    * Policy Engine        -> tier ordering, tier actions, approval flags, N/A permissions
    * Capability registry  -> the set of capability keys a pack requires

The policy Markdown file is the single source of truth. This module never holds rule
content; it parses whatever pack it is pointed at, using only the *format* defined in
policies/POLICY_AUTHORING_GUIDE.md:
    * YAML frontmatter with the required metadata keys
    * a "Tiers and actions" section with a Markdown table, rows ordered from least to
      most severe, with columns located by header name
    * rules as level-3 headings "<ID> — <name>" containing the canonical template's
      "- **Label:** value" fields
Any pack that departs from that format fails closed with PolicyError rather than
loading partially.

Layout on disk: <POLICY_DIR>/<policy_id>/<version>/policy.md
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from roboguard import config
from roboguard.contracts import Rule, Status, TierDefinition

# Release statuses (frontmatter `status`). Superseded packs stay loadable so that past
# decisions can be replayed against the exact policy they were made under.
LOADABLE_STATUSES = frozenset({"adopted", "superseded"})
DRAFT_STATUS = "draft"
INVALID_STATUS = "invalid"  # listing-only marker for a pack that cannot be parsed

REQUIRED_METADATA = ("policy_id", "version", "status", "rule_count", "profile")
TIER_SECTION_SUFFIX = "Tiers and actions"
# Level-2 headings (with subsections) given to every specialist; names from the guide.
SHARED_SECTION_KEYWORDS = ("terminology", "profile")

# Tier-table columns, located by (case-insensitive) header text.
_TIER_COLUMNS = {
    "tier_id": ("tier",),
    "action_id": ("default action id", "action id"),
    "approval_required": ("approval required", "approval"),
    "tier_class": ("class",),
    "principal_evidence": ("principal evidence", "evidence"),
    "action_label": ("default action", "action"),
}
_REQUIRED_TIER_COLUMNS = ("tier_id", "action_id", "approval_required")

_RULE_HEADING = re.compile(r"^(?P<id>\S+) — (?P<title>.+)$")
_FIELD = re.compile(r"^- \*\*(?P<key>[^*]+):\*\*\s*(?P<value>.*)$")

# Canonical rule-template labels -> where the value is stored.
_RULE_FIELDS: dict[str, str | Status] = {
    "Tier": "tier_id",
    "Capability": "capability",
    "Subject": "subject",
    "Applicability": "applicability",
    "Required evidence": "required_evidence",
    "Requirement": "requirement",
    "PASS": Status.PASS,
    "FAIL": Status.FAIL,
    "UNKNOWN": Status.UNKNOWN,
    "NOT_APPLICABLE": Status.NOT_APPLICABLE,
    "Boundary": "boundary",
}
_NOT_PERMITTED = "Not permitted"


class PolicyError(ValueError):
    """A policy pack is missing, malformed, or not permitted to load in this mode."""


@dataclass(frozen=True)
class PolicyPack:
    """One parsed, validated policy version.

    Architecture: the object the Workflow manager pins into CaseContext (via
    policy_id, version and sha256) at ingestion; every downstream component reads
    policy only through this object.
    """

    policy_id: str
    version: str
    status: str
    supersedes: str | None
    profile: str
    sha256: str
    tiers: dict[str, TierDefinition]
    rules: dict[str, Rule]
    sections: dict[str, str] = field(repr=False)
    outline: tuple[tuple[int, str], ...] = field(repr=False, default=())  # (level, heading)

    @property
    def capabilities(self) -> set[str]:
        return {r.capability for r in self.rules.values()}

    def tier(self, tier_id: str) -> TierDefinition:
        return self.tiers[tier_id]

    def rules_for_capability(self, capability: str) -> list[Rule]:
        return [r for r in self.rules.values() if r.capability == capability]

    def rules_for_tier(self, tier_id: str) -> list[Rule]:
        return [r for r in self.rules.values() if r.tier_id == tier_id]

    def section(self, prefix: str) -> str:
        """Body of the first section whose heading starts with `prefix`.

        Used to hand specialists shared definitions without copying policy text.
        """
        for heading, body in self.sections.items():
            if heading.startswith(prefix):
                return body
        raise KeyError(prefix)

    def shared_definitions(self) -> str:
        """The authoring guide's shared sections (terminology and profile, with their
        subsections) as Markdown. Given to every specialist alongside its own rules."""
        parts, include = [], False
        for level, heading in self.outline:
            if level == 2:
                include = any(k in heading.lower() for k in SHARED_SECTION_KEYWORDS)
            if include:
                parts.append(f"{'#' * level} {heading}\n\n{self.sections[heading]}")
        return "\n\n".join(parts)


# ============================================================================ parsing


def _split_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---\n"):
        raise PolicyError("policy.md must begin with YAML frontmatter")
    end = text.find("\n---\n", 4)
    if end == -1:
        raise PolicyError("unterminated YAML frontmatter")
    meta = yaml.safe_load(text[4:end]) or {}
    if not isinstance(meta, dict):
        raise PolicyError("frontmatter must be a mapping")
    return meta, text[end + 5 :]


def _split_sections(body: str) -> tuple[dict[str, str], tuple[tuple[int, str], ...]]:
    """Map every level-2 and level-3 heading to the text beneath it, plus the ordered
    (level, heading) outline."""
    sections: dict[str, str] = {}
    outline: list[tuple[int, str]] = []
    heading: str | None = None
    lines: list[str] = []
    for line in body.splitlines():
        if line.startswith(("## ", "### ")):
            if heading is not None:
                sections[heading] = "\n".join(lines).strip()
            level = len(line) - len(line.lstrip("#"))
            heading, lines = line.lstrip("#").strip(), []
            outline.append((level, heading))
        elif heading is not None:
            lines.append(line)
    if heading is not None:
        sections[heading] = "\n".join(lines).strip()
    return sections, tuple(outline)


def _table(text: str) -> tuple[list[str], list[list[str]]]:
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("|") and not set(line) <= set("|-: "):
            rows.append([c.strip() for c in line.strip("|").split("|")])
    if not rows:
        return [], []
    return rows[0], rows[1:]


def _locate_columns(header: list[str]) -> dict[str, int]:
    normalized = [h.lower() for h in header]
    found: dict[str, int] = {}
    # Match more specific names first ("default action id" before "default action").
    for name, aliases in _TIER_COLUMNS.items():
        for alias in aliases:
            idx = next(
                (i for i, h in enumerate(normalized) if h == alias and i not in found.values()),
                None,
            )
            if idx is not None:
                found[name] = idx
                break
    missing = [c for c in _REQUIRED_TIER_COLUMNS if c not in found]
    if missing:
        raise PolicyError(f"tier table missing columns {missing}; header was {header}")
    return found


def _parse_tiers(sections: dict[str, str]) -> dict[str, TierDefinition]:
    body = next((b for h, b in sections.items() if h.endswith(TIER_SECTION_SUFFIX)), None)
    if body is None:
        raise PolicyError(f"missing '{TIER_SECTION_SUFFIX}' section")
    header, rows = _table(body)
    if not rows:
        raise PolicyError("tier table is empty")
    cols = _locate_columns(header)

    tiers: dict[str, TierDefinition] = {}
    for rank, row in enumerate(rows, start=1):
        if len(row) != len(header):
            raise PolicyError(f"tier table row has {len(row)} cells, header has {len(header)}")
        values = {name: row[i] for name, i in cols.items()}
        if values["tier_id"] in tiers:
            raise PolicyError(f"duplicate tier {values['tier_id']!r}")
        approval = values["approval_required"]
        if approval not in ("Yes", "No"):
            raise PolicyError(f"{values['tier_id']}: approval must be Yes/No, got {approval!r}")
        tiers[values["tier_id"]] = TierDefinition(
            **{**values, "approval_required": approval == "Yes"}, rank=rank
        )
    return tiers


def _na_permissions(text: str) -> tuple[bool, bool]:
    """Interpret a rule's NOT_APPLICABLE field -> (rule-level, subject-level) permission.

    The authoring guide's template value is either an evidence condition or
    "Not permitted". A "Not permitted" value that continues with a qualification
    (anything beyond the bare phrase) is read as forbidding N/A for the rule as a
    whole while allowing it for individual subjects.
    """
    t = text.strip().rstrip(".")
    if t == _NOT_PERMITTED:
        return False, False
    if t.startswith(_NOT_PERMITTED):
        return False, True
    return True, True


def _parse_rule(rule_id: str, title: str, body: str) -> Rule:
    values: dict = {}
    for line in body.splitlines():
        m = _FIELD.match(line.strip())
        if not m:
            continue
        key = m["key"].strip()
        if key not in _RULE_FIELDS:
            raise PolicyError(f"{rule_id}: unrecognized field {key!r}")
        if _RULE_FIELDS[key] in values:
            raise PolicyError(f"{rule_id}: duplicate field {key!r}")
        values[_RULE_FIELDS[key]] = m["value"].strip()
    missing = [k for k, v in _RULE_FIELDS.items() if v not in values]
    if missing:
        raise PolicyError(f"{rule_id}: missing fields {missing}")
    rule_na, subject_na = _na_permissions(values[Status.NOT_APPLICABLE])
    return Rule(
        rule_id=rule_id,
        title=title,
        tier_id=values["tier_id"],
        capability=values["capability"],
        subject=values["subject"],
        applicability=values["applicability"],
        required_evidence=values["required_evidence"],
        requirement=values["requirement"],
        outcome_criteria={s: values[s] for s in Status},
        boundary=values["boundary"],
        rule_na_permitted=rule_na,
        subject_na_permitted=subject_na,
    )


def _is_rule_section(heading: str, body: str) -> bool:
    """A level-3 '<ID> — <name>' heading whose body uses the template's field labels."""
    return bool(_RULE_HEADING.match(heading)) and any(
        _FIELD.match(line.strip()) for line in body.splitlines()
    )


def parse_policy(text: str) -> PolicyPack:
    """Parse and validate policy Markdown. Raises PolicyError on any defect."""
    meta, body = _split_frontmatter(text)
    for key in REQUIRED_METADATA:
        if key not in meta:
            raise PolicyError(f"frontmatter missing {key!r}")

    sections, outline = _split_sections(body)
    tiers = _parse_tiers(sections)

    rules: dict[str, Rule] = {}
    for heading, section_body in sections.items():
        if not _is_rule_section(heading, section_body):
            continue
        m = _RULE_HEADING.match(heading)
        assert m
        rule = _parse_rule(m["id"], m["title"], section_body)
        if rule.rule_id in rules:
            raise PolicyError(f"duplicate rule ID {rule.rule_id}")
        if rule.tier_id not in tiers:
            raise PolicyError(f"{rule.rule_id}: tier {rule.tier_id!r} not in tier table")
        rules[rule.rule_id] = rule

    if len(rules) != meta["rule_count"]:
        raise PolicyError(f"rule_count is {meta['rule_count']} but {len(rules)} rules parsed")

    return PolicyPack(
        policy_id=str(meta["policy_id"]),
        version=str(meta["version"]),
        status=str(meta["status"]),
        supersedes=str(meta["supersedes"]) if meta.get("supersedes") else None,
        profile=str(meta["profile"]),
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        tiers=tiers,
        rules=rules,
        sections=sections,
        outline=outline,
    )


# ============================================================================ registry


@dataclass(frozen=True)
class PolicyListing:
    """Directory entry for a pack on disk; `status` is INVALID_STATUS if unparseable."""

    policy_id: str
    version: str
    status: str
    path: Path


class PolicyRegistry:
    """Discovers and loads policy packs from POLICY_DIR, caching parsed packs.

    Architecture: instantiated once at startup by the application; the Workflow
    manager calls load() at ingestion to pin a pack for the run.
    """

    def __init__(self, root: Path = config.POLICY_DIR) -> None:
        self.root = Path(root)
        self._cache: dict[tuple[str, str], PolicyPack] = {}

    def available(self) -> list[PolicyListing]:
        listings = []
        for path in sorted(self.root.glob("*/*/policy.md")):
            try:
                meta, _ = _split_frontmatter(path.read_text(encoding="utf-8"))
                status = str(meta.get("status"))
            except PolicyError:
                status = INVALID_STATUS
            listings.append(
                PolicyListing(
                    policy_id=path.parent.parent.name,
                    version=path.parent.name,
                    status=status,
                    path=path,
                )
            )
        return listings

    def load(self, policy_id: str, version: str, *, allow_draft: bool = False) -> PolicyPack:
        """Load a pack. Drafts require allow_draft=True (development only)."""
        key = (policy_id, version)
        if key not in self._cache:
            path = self.root / policy_id / version / "policy.md"
            if not path.is_file():
                raise PolicyError(f"no policy at {path}")
            pack = parse_policy(path.read_text(encoding="utf-8"))
            if (pack.policy_id, pack.version) != key:
                raise PolicyError(
                    f"{path} declares {pack.policy_id} {pack.version}, "
                    f"but its directory implies {policy_id} {version}"
                )
            self._cache[key] = pack
        pack = self._cache[key]
        if pack.status == DRAFT_STATUS and not allow_draft:
            raise PolicyError(f"{policy_id} {version} is a draft; pass allow_draft=True in dev")
        if pack.status not in LOADABLE_STATUSES | {DRAFT_STATUS}:
            raise PolicyError(f"{policy_id} {version} has non-loadable status {pack.status!r}")
        return pack
