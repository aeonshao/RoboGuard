"""Per-task MCP credentials and their server-side verification.

Architecture placement: identity and scope enforcement for "MCP tools and permissions".
The Workflow manager issues one short-lived HS256 token per investigation task. The
token binds role, task, case and revision; tools read the case from the token, never
from arguments, so a model cannot address another case. Servers verify signature,
issuer, audience and expiry (JWTVerifier), then `authorize` re-checks the tool
against the permission table.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import jwt
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.utilities.authorization import AuthCheck, AuthContext

from roboguard.mcp.permissions import ROLE_SERVER, ROLE_TOOLS, Role, Server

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
