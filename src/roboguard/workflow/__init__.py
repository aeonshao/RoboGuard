"""Orchestration (architecture: Supervisor, Workflow manager, Finding validator, Adjudicator).

manager.py     the LangGraph review graph and all state transitions (deterministic)
supervisor.py  Case Supervisor: plans tasks from the manifest and coverage state (LLM)
validator.py   Finding validator: structural acceptance of specialist output
conflicts.py   deterministic conflict detection that triggers adjudication
adjudicator.py Semantic Adjudicator: resolves one conflict (LLM, conditional)
state.py       serializable workflow state and audit records
"""
