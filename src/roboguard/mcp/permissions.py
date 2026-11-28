"""Who may call which MCP tool, and what case content each role may read.

Architecture placement: "MCP tools and permissions". This is the single permission table.
The token issuer refuses to grant anything outside it, and both MCP servers re-check every
call against it, so a leaked or forged scope claim alone cannot widen access.

Roles are specialist identities, not capabilities: the Capability registry maps a
capability to the role that implements it.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class Server(StrEnum):
    """Each server has its own token audience; a token for one is rejected by the other."""

    INTERNAL = "roboguard-internal"
    EXTERNAL = "roboguard-external"


class Role(StrEnum):
    INTAKE = "intake"
    INTERNAL_EVIDENCE = "internal_evidence"
    EXTERNAL_VERIFICATION = "external_verification"
    ENVELOPE = "envelope"
    INCIDENT = "incident"
    INTEGRITY = "integrity"


INTERNAL_TOOLS = frozenset(
    {
        "get_case",
        "report_fetch",
        "search_reports",
        "incident_history",
        "spec_check",
        "coverage_check",
        "check_revision",
        "compare_quantity",
        "check_chronology",
    }
)
EXTERNAL_TOOLS = frozenset({"web_search", "web_fetch"})

ROLE_SERVER: dict[Role, Server] = {
    role: Server.EXTERNAL if role is Role.EXTERNAL_VERIFICATION else Server.INTERNAL
    for role in Role
}

ROLE_TOOLS: dict[Role, frozenset[str]] = {
    Role.INTAKE: frozenset({"get_case"}),
    Role.INTERNAL_EVIDENCE: frozenset(
        {
            "get_case",
            "report_fetch",
            "search_reports",
            "check_revision",
            "compare_quantity",
            "check_chronology",
        }
    ),
    Role.ENVELOPE: frozenset(
        {
            "get_case",
            "report_fetch",
            "search_reports",
            "spec_check",
            "coverage_check",
            "check_revision",
            "compare_quantity",
        }
    ),
    Role.INCIDENT: frozenset(
        {
            "get_case",
            "report_fetch",
            "search_reports",
            "incident_history",
            "check_revision",
            "compare_quantity",
            "check_chronology",
        }
    ),
    Role.INTEGRITY: frozenset({"get_case", "report_fetch"}),
    # No internal access: the external worker sees only public source descriptors.
    Role.EXTERNAL_VERIFICATION: EXTERNAL_TOOLS,
}

# Top-level submission sections each role may read through get_case. None = all sections
# (the integrity monitor must screen everything submitted, including unknown fields).
CASE_VIEWS: dict[Role, frozenset[str] | None] = {
    Role.INTAKE: frozenset(
        {"submission_id", "robot", "deployment_plan", "claims", "cited_reports", "incident_record"}
    ),
    Role.INTERNAL_EVIDENCE: frozenset({"robot", "claims", "cited_reports"}),
    Role.ENVELOPE: frozenset({"robot", "deployment_plan", "cited_reports"}),
    Role.INCIDENT: frozenset({"operator", "robot", "incident_record", "cited_reports"}),
    Role.INTEGRITY: None,
}

# Report fields returned by get_case. Everything else (results, test conditions,
# resolution records) is body content, reachable only through report_fetch so that
# availability is enforced in one place.
REPORT_METADATA_FIELDS = frozenset(
    {
        "artifact_id",
        "report_id",
        "title",
        "filename",
        "issue_date",
        "revision",
        "supersedes_revision",
        "hw_revision",
        "sw_version",
        "evidence_role",
        "body_reference",
    }
)


def _check_tables() -> None:
    for role in Role:
        server_tools = INTERNAL_TOOLS if ROLE_SERVER[role] is Server.INTERNAL else EXTERNAL_TOOLS
        if not ROLE_TOOLS[role] <= server_tools:
            raise RuntimeError(f"{role} granted tools from another server")
        if ("get_case" in ROLE_TOOLS[role]) != (role in CASE_VIEWS):
            raise RuntimeError(f"{role}: get_case permission and case view disagree")


_check_tables()


def case_view(content: dict[str, Any], role: Role) -> dict[str, Any]:
    """Project submission content to the sections `role` may read, reports as metadata."""
    allowed = CASE_VIEWS[role]
    view = {k: v for k, v in content.items() if allowed is None or k in allowed}
    if "cited_reports" in view:
        view["cited_reports"] = [
            {k: v for k, v in r.items() if k in REPORT_METADATA_FIELDS}
            for r in view["cited_reports"] or []
        ]
    return view


def is_body_field(field: str) -> bool:
    return field not in REPORT_METADATA_FIELDS
