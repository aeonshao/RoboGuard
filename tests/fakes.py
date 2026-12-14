"""Fakes for orchestration tests: a role-aware chat model and an offline embeddings model.

The chat model reads each prompt's role header and answers like that role, so the full
review graph runs deterministically with everything except the LLM real.
"""

import re
import zlib

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

_PAIR = re.compile(r"^- (\S+) / (\S+)$", re.M)
_INDEX = re.compile(r"^- (\S+) — ", re.M)
_CATALOG = re.compile(r"^(\S+) \| (\S+) \| (/\S*)$", re.M)
_ASSIGNED = re.compile(r"## Assigned rules\n\n(.+)")
_WORK = re.compile(r"^- (W\d+) (PAIR|OPEN|UNKNOWN|CLOSED) (\S+)", re.M)
_RESPONSE_TOOL = re.compile(r"calling the (\w+) tool")


class FakeReviewModel(BaseChatModel):
    """statuses: rule_id -> Status (default PASS). manifest: rule_id -> (applicability,
    subjects); default APPLICABLE for 'submission'. silent: specialist titles that never
    submit. plan_select: Supervisor tasks, each picking work IDs from its prompt by kind
    (default: required kinds) and optionally rule, plus any `extra_ids`. plan_raw: make the
    Supervisor reply with this raw text instead (to test JSON repair). resolution:
    Adjudicator answer."""

    statuses: dict[str, str] = Field(default_factory=dict)
    manifest: dict[str, tuple[str, list[str]]] = Field(default_factory=dict)
    silent: set[str] = Field(default_factory=set)
    plan_select: list[dict] = Field(default_factory=list)
    plan_raw: str | None = None
    resolution: dict | None = None
    scope: dict | None = None  # Scope Check answer (default: in scope)
    calls: list[str] = Field(default_factory=list)
    prompts: list[tuple[str, str]] = Field(default_factory=list)  # (role, task message)

    @property
    def _llm_type(self) -> str:
        return "fake-review"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        system = next(m.content for m in messages if isinstance(m, SystemMessage))
        human = next(m.content for m in messages if isinstance(m, HumanMessage))
        role = re.search(r"# Role: (.+)", system).group(1)
        self.calls.append(role)
        self.prompts.append((role, human))
        return ChatResult(generations=[ChatGeneration(message=self._answer(role, system, human))])

    @staticmethod
    def _call(name: str, args: dict) -> AIMessage:
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "x"}])

    def _answer(self, role: str, system: str, human: str) -> AIMessage:
        if role == "Case Supervisor":
            if self.plan_raw is not None:
                return AIMessage(content=self.plan_raw)
            work = _WORK.findall(human)
            tasks = [
                {
                    "work_ids": [
                        wid
                        for wid, kind, rule in work
                        if kind in sel.get("kinds", ("PAIR", "OPEN"))
                        and sel.get("rule_id") in (None, rule)
                    ]
                    + sel.get("extra_ids", []),
                    "question": sel.get("question", "Investigate."),
                }
                for sel in self.plan_select
            ]
            return self._call("Plan", {"tasks": tasks, "rationale": "fake plan"})
        if role == "Action Agent":
            action = re.search(r"^Action ID: (\S+)$", human, re.M).group(1)
            return self._call("RecordAction", {"action_id": action, "notice": "fake notice"})
        if role == "Scope Check":
            verdict = self.scope or {"verdict": "IN_SCOPE", "reason": "fake"}
            return self._call("ScopeVerdict", verdict)
        if role == "Semantic Adjudicator":
            ids = re.findall(r"^- id (\S+):", human, re.M)
            res = self.resolution or {"status": "UNKNOWN", "rationale": "r",
                                      "evidence_question": "q"}  # fmt: skip
            return self._call("Resolution", {"supporting_finding_ids": ids[:1], **res})
        if role in self.silent:
            return AIMessage(content="I will now describe my analysis in prose.")
        pointers = {sid: ptr for sid, _, ptr in _CATALOG.findall(human)}
        pairs = _PAIR.findall(human.split("## Subject catalog")[0])
        if not pairs:  # open task or intake: one subject per assigned rule
            subjects = {r: self.manifest.get(r, ("", ["submission"]))[1] or ["submission"]
                        for r in _ASSIGNED.search(human).group(1).split(", ")}  # fmt: skip
            pairs = [(r, s) for r, subs in subjects.items() for s in subs]
        evaluations = [
            {
                "rule_id": r,
                "subject_id": s,
                "status": self.statuses.get(r, "PASS"),
                "rationale": "fake",
                "evidence": [{"artifact": "submission", "pointer": pointers[s]}],
                "requested_evidence": ["more"] if self.statuses.get(r) == "UNKNOWN" else [],
            }
            for r, s in pairs
        ]
        tool = _RESPONSE_TOOL.search(system).group(1)
        if tool == "ManifestOutput":
            index = _INDEX.findall(system.split("## Rule index")[1])
            return self._call(tool, {"manifest": [self._manifest_entry(r) for r in index]})
        return self._call(tool, {"evaluations": evaluations})

    def _manifest_entry(self, rule_id: str) -> dict:
        applicability, subjects = self.manifest.get(rule_id, ("APPLICABLE", ["submission"]))
        return {
            "rule_id": rule_id,
            "applicability": applicability,
            "subject_ids": subjects if applicability == "APPLICABLE" else [],
            "justification": "fake",
            "evidence": [{"artifact": "submission", "pointer": "/content"}],
        }


class WordCountEmbeddings(Embeddings):
    """Offline stand-in for an embeddings model: counts words into fixed buckets.

    Texts that share words get similar vectors, which is all the precedent tests need.
    `fail` makes every call raise, to test a search that breaks.
    """

    def __init__(self, dimensions: int = 256, fail: bool = False) -> None:
        self.dimensions = dimensions
        self.fail = fail

    def embed_query(self, text: str) -> list[float]:
        if self.fail:
            raise ConnectionError("embeddings service unreachable")
        vector = [0.0] * self.dimensions
        for word in re.findall(r"[a-z0-9.]+", text.lower()):
            vector[zlib.crc32(word.encode()) % self.dimensions] += 1.0
        return vector

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_query(t) for t in texts]
