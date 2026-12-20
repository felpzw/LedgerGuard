from __future__ import annotations

from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.domain.enums import PaymentStatus
from app.graph.nodes import GraphDependencies, make_nodes
from app.graph.state import LedgerGuardState


def _route_after_guardrails(state: LedgerGuardState) -> str:
    if state.get("routing_decision") == "REJECT":
        return "finalize_audit"
    return "retrieve_active_policies"


def _route_after_rag(state: LedgerGuardState) -> str:
    if state.get("rag_error") is not None or not state.get("retrieved_policies"):
        return "dispatch_hitl_alert"
    return "evaluate_policy_and_risk"


def _route_after_gate(state: LedgerGuardState) -> str:
    if state.get("routing_decision") == "AUTO_APPROVE":
        return "execute_payment"
    return "dispatch_hitl_alert"


def _route_after_hitl(state: LedgerGuardState) -> str:
    if state.get("final_status") == PaymentStatus.APPROVED_BY_HUMAN:
        return "execute_payment"
    return "finalize_audit"


def build_ledgerguard_graph(
    deps: GraphDependencies,
    checkpointer: BaseCheckpointSaver[Any],
) -> CompiledStateGraph[Any, Any, Any, Any]:
    nodes: dict[str, Any] = make_nodes(deps)
    workflow: StateGraph[Any] = StateGraph(LedgerGuardState)

    for name, fn in nodes.items():
        workflow.add_node(name, fn)

    workflow.add_edge(START, "run_deterministic_guardrails")
    workflow.add_conditional_edges(
        "run_deterministic_guardrails",
        _route_after_guardrails,
        {
            "finalize_audit": "finalize_audit",
            "retrieve_active_policies": "retrieve_active_policies",
        },
    )
    workflow.add_conditional_edges(
        "retrieve_active_policies",
        _route_after_rag,
        {
            "dispatch_hitl_alert": "dispatch_hitl_alert",
            "evaluate_policy_and_risk": "evaluate_policy_and_risk",
        },
    )
    workflow.add_edge("evaluate_policy_and_risk", "verify_citations_and_gate")
    workflow.add_conditional_edges(
        "verify_citations_and_gate",
        _route_after_gate,
        {
            "execute_payment": "execute_payment",
            "dispatch_hitl_alert": "dispatch_hitl_alert",
        },
    )
    workflow.add_edge("dispatch_hitl_alert", "await_human_decision")
    workflow.add_conditional_edges(
        "await_human_decision",
        _route_after_hitl,
        {
            "execute_payment": "execute_payment",
            "finalize_audit": "finalize_audit",
        },
    )
    workflow.add_edge("execute_payment", "finalize_audit")
    workflow.add_edge("finalize_audit", END)

    return workflow.compile(checkpointer=checkpointer)
