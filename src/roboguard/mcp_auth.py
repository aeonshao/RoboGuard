"""Who may call which MCP tool, and how each call is authenticated.

Architecture: "MCP tools and permissions". The Workflow manager issues one short-lived
signed token per task, binding role, task, case and revision. Both MCP servers verify the
token and re-check every call against the single permission table below.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

import jwt
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.utilities.authorization import AuthCheck, AuthContext

# =============================================================================== permission table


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


# ==================================================================================== credentials

ISSUER = "roboguard-workflow"
ALGORITHM = "HS256"
MIN_SECRET_BYTES = 32
DEFAULT_TTL = timedelta(minutes=15)


def _require_strong(secret: str) -> str:
    if len(secret.encode()) < MIN_SECRET_BYTES:
        raise ValueError(f"MCP secret must be at least {MIN_SECRET_BYTES} bytes")
    return secret


class TokenIssuer:
    """Held only by the Workflow manager; never passed to an agent or prompt."""

    def __init__(self, secret: str, ttl: timedelta = DEFAULT_TTL) -> None:
        self._secret = _require_strong(secret)
        self._ttl = ttl

    def issue(
        self,
        role: Role,
        case_id: str,
        revision: int,
        task_id: str,
        tools: Iterable[str] | None = None,
    ) -> str:
        """Token for one task. `tools` narrows the role's allowlist; it can never widen it."""
        allowed = ROLE_TOOLS[role]
        granted = allowed if tools is None else frozenset(tools)
        if not granted <= allowed:
            raise PermissionError(f"{role} may not be granted {sorted(granted - allowed)}")
        now = datetime.now(UTC)
        claims = {
            "iss": ISSUER,
            "aud": ROLE_SERVER[role].value,
            "sub": f"{role.value}/{task_id}",
            "jti": uuid.uuid4().hex,
            "iat": now,
            "exp": now + self._ttl,
            "role": role.value,
            "task_id": task_id,
            "case_id": case_id,
            "revision": revision,
            "scope": " ".join(sorted(granted)),
        }
        return jwt.encode(claims, self._secret, algorithm=ALGORITHM)


def verifier(server: Server, secret: str) -> JWTVerifier:
    return JWTVerifier(
        public_key=_require_strong(secret),
        algorithm=ALGORITHM,
        issuer=ISSUER,
        audience=server.value,
    )


def authorize(server: Server) -> AuthCheck:
    """Allow a component only if the token's role belongs to this server and both the
    permission table and the token's scope grant it."""

    def check(ctx: AuthContext) -> bool:
        token = ctx.token
        if token is None:
            return False
        try:
            role = Role(token.claims.get("role"))
        except ValueError:
            return False
        name = ctx.component.name
        return (
            ROLE_SERVER[role] is server
            and name in ROLE_TOOLS[role]
            and name in token.scopes
            and isinstance(token.claims.get("case_id"), str)
            and isinstance(token.claims.get("revision"), int)
        )

    return check


def caller() -> tuple[Role, tuple[str, int]]:
    """(role, case key) of the current request. Only valid inside an authorized tool."""
    token = get_access_token()
    if token is None:  # unreachable behind `authorize`; guards misconfiguration
        raise PermissionError("unauthenticated tool call")
    claims = token.claims
    return Role(claims["role"]), (claims["case_id"], claims["revision"])
