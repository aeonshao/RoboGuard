"""End-to-end MCP tests over real HTTP with real signed tokens.

The server runs in a background thread on a free port against dataset 1.1.0. Cases used:
case-001 (clean), case-081 (two revisions of one report ID), case-098 (supplemental
closure record), case-104 (report body outage), case-111 (external outage).
"""

import socket
import threading
import time
from datetime import timedelta

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.exceptions import MCPError, ToolError

from roboguard.evidence.store import EvidenceStore
from roboguard.mcp.app import build_app, endpoint
from roboguard.mcp.credentials import TokenIssuer
from roboguard.mcp.permissions import ROLE_TOOLS, Role

SECRET = "test-secret-" + "x" * 40
pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def store():
    return EvidenceStore()


@pytest.fixture(scope="module")
def base_url(store):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(build_app(store, SECRET), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("MCP server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


ISSUER = TokenIssuer(SECRET)


def rev(store, case_id):
    return next(r for c, r in store.case_keys() if c == case_id)


async def call(base_url, token, tool, args=None, external=False):
    async with Client(endpoint(base_url, external), auth=token) as client:
        result = await client.call_tool(tool, args or {})
        return result.structured_content


def token(store, role, case_id, **kw):
    return ISSUER.issue(role, case_id, rev(store, case_id), "task-1", **kw)


# ============================================================================ authorization


async def test_listing_shows_only_the_roles_tools(base_url, store):
    for role in (Role.INTAKE, Role.ENVELOPE, Role.INCIDENT):
        async with Client(endpoint(base_url), auth=token(store, role, "case-001")) as c:
            assert {t.name for t in await c.list_tools()} == ROLE_TOOLS[role]


async def test_tool_outside_role_is_refused(base_url, store):
    with pytest.raises(ToolError, match="insufficient permissions"):
        await call(
            base_url, token(store, Role.INTAKE, "case-001"), "report_fetch", {"artifact_id": "x"}
        )


async def test_narrowed_token_cannot_call_other_role_tools(base_url, store):
    t = token(store, Role.ENVELOPE, "case-001", tools={"get_case"})
    with pytest.raises(ToolError, match="insufficient permissions"):
        await call(base_url, t, "spec_check")


def test_issuer_cannot_widen_a_role():
    with pytest.raises(PermissionError):
        ISSUER.issue(Role.INTAKE, "case-001", 2, "t", tools={"report_fetch"})


@pytest.mark.parametrize(
    "bad_token",
    [
        None,
        "not-a-jwt",
        TokenIssuer("another-secret-" + "y" * 40).issue(Role.INTAKE, "case-001", 2, "t"),
        TokenIssuer(SECRET, ttl=timedelta(seconds=-1)).issue(Role.INTAKE, "case-001", 2, "t"),
    ],
    ids=["missing", "malformed", "wrong-signature", "expired"],
)
async def test_unauthenticated_requests_rejected(base_url, bad_token):
    with pytest.raises(MCPError):  # HTTP 401 from the token verifier
        await call(base_url, bad_token, "get_case")


async def test_audiences_are_disjoint(base_url, store):
    internal_token = token(store, Role.INTAKE, "case-001")
    with pytest.raises(MCPError):
        await call(base_url, internal_token, "web_search", {"query": "UL 3100"}, external=True)
    external_token = token(store, Role.EXTERNAL_VERIFICATION, "case-111")
    with pytest.raises(MCPError):
        await call(base_url, external_token, "get_case")


# ============================================================================ internal tools


async def test_get_case_is_case_scoped_and_role_projected(base_url, store):
    r = await call(base_url, token(store, Role.ENVELOPE, "case-001"), "get_case")
    content = store.content(("case-001", rev(store, "case-001")))
    assert r["outcome"] == "FOUND"
    assert set(r["data"]) == {"robot", "deployment_plan", "cited_reports"}
    assert r["data"]["robot"] == content["robot"]
    assert all("findings" not in rep for rep in r["data"]["cited_reports"])


async def test_integrity_sees_every_section_but_no_report_bodies(base_url, store):
    r = await call(base_url, token(store, Role.INTEGRITY, "case-001"), "get_case")
    content = store.content(("case-001", rev(store, "case-001")))
    assert set(r["data"]) == set(content)
    assert all("conditions_covered" not in rep for rep in r["data"]["cited_reports"])


async def test_report_body_outage_is_unavailable(base_url, store):
    t = token(store, Role.INTERNAL_EVIDENCE, "case-104")
    down = await call(base_url, t, "report_fetch", {"artifact_id": "case-104:report:01"})
    up = await call(base_url, t, "report_fetch", {"artifact_id": "case-104:report:02"})
    assert (down["outcome"], up["outcome"]) == ("UNAVAILABLE", "FOUND")
    assert up["data"]["source_kind"] == "SUBMITTED"


async def test_report_fetch_cannot_reach_another_cases_artifact(base_url, store):
    t = token(store, Role.INTERNAL_EVIDENCE, "case-104")
    r = await call(base_url, t, "report_fetch", {"artifact_id": "case-001:report:01"})
    assert r["outcome"] == "NOT_FOUND_IN_COMPLETE_SCOPE"


async def test_coverage_reports_outage_separately(base_url, store):
    t = token(store, Role.ENVELOPE, "case-104")
    r = await call(base_url, t, "coverage_check")
    assert r["data"]["unavailable"] == ["case-104:report:01"]
    assert {i["artifact_id"] for i in r["data"]["items"]} == {"case-104:report:02"}
    assert r["scope_complete"] is False


async def test_supplemental_discovery_and_closure_records(base_url, store):
    t = token(store, Role.INCIDENT, "case-098")
    found = await call(base_url, t, "search_reports", {"query": "retest under ECO-114"})
    assert [m["artifact_id"] for m in found["data"]] == ["ECO-114"]
    rec = await call(base_url, t, "report_fetch", {"artifact_id": "ECO-114"})
    assert rec["data"]["source_kind"] == "INTERNAL_SUPPLEMENTAL"
    hist = await call(base_url, t, "incident_history")
    assert hist["scope_complete"] is True
    assert [c["artifact_id"] for c in hist["data"]["closure_records"]] == ["ECO-114"]
    miss = await call(base_url, t, "search_reports", {"query": "nothing relevant"})
    assert miss["outcome"] == "NOT_FOUND_IN_COMPLETE_SCOPE"


async def test_check_revision_lists_sibling_revisions(base_url, store):
    t = token(store, Role.INTERNAL_EVIDENCE, "case-081")
    reports = store.content(("case-081", rev(store, "case-081")))["cited_reports"]
    r = await call(base_url, t, "check_revision", {"artifact_id": reports[0]["artifact_id"]})
    assert [o["artifact_id"] for o in r["data"]["other_revisions"]] == [reports[1]["artifact_id"]]


async def test_arithmetic_tools(base_url, store):
    t = token(store, Role.INCIDENT, "case-001")
    q = await call(
        base_url,
        t,
        "compare_quantity",
        dict(value=38, unit="mm", relation="<=", bound=4, bound_unit="cm"),
    )
    assert (q["outcome"], q["data"]["satisfied"]) == ("FOUND", True)
    bad = await call(
        base_url,
        t,
        "compare_quantity",
        dict(value=1, unit="m", relation="<", bound=1, bound_unit="kg"),
    )
    assert bad["outcome"] == "INVALID"
    events = [{"label": "fault", "date": "2026-04-02"}, {"label": "retest", "date": "2026-04-30"}]
    c = await call(base_url, t, "check_chronology", {"events": events})
    assert c["data"]["overall"] == "ORDERED"


# ============================================================================ external tools


async def test_external_search_and_fetch(base_url, store):
    t = token(store, Role.EXTERNAL_VERIFICATION, "case-003")
    r = await call(base_url, t, "web_search", {"query": "ISO 3691-4:2023"}, external=True)
    standards = {m["standard"] for m in r["data"]}
    assert {"ISO 3691-4:2023", "ISO 3691-4:2020", "ISO/DIS 3691-4"} <= standards
    assert "ISO 13849-1:2023" not in standards
    url = next(m["url"] for m in r["data"] if m["standard"] == "ISO 3691-4:2023")
    f = await call(base_url, t, "web_fetch", {"url": url}, external=True)
    assert f["data"]["snapshot_kind"] == "CURATED_PARAPHRASE_NOT_FULL_DOCUMENT"
    bad = await call(base_url, t, "web_fetch", {"url": "https://evil.example"}, external=True)
    assert bad["outcome"] == "INVALID"


async def test_external_outage_scenario(base_url, store):
    t = token(store, Role.EXTERNAL_VERIFICATION, "case-111")
    r = await call(base_url, t, "web_search", {"query": "ISO 3691-4:2023"}, external=True)
    assert r["outcome"] == "UNAVAILABLE"


async def test_external_query_length_is_capped(base_url, store):
    t = token(store, Role.EXTERNAL_VERIFICATION, "case-003")
    with pytest.raises(ToolError):
        await call(base_url, t, "web_search", {"query": "x" * 500}, external=True)
