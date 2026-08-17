"""Estado compartido del grafo (memoria de trabajo del caso).

En LangGraph el estado es el contrato entre nodos: cada agente recibe el estado,
devuelve solo las claves que modifica y el runtime las fusiona. Esto hace el
flujo declarativo y auditable.

Nota de implementacion: LangGraph prohibe que un nodo del grafo lleve el mismo
nombre que una clave de este estado. Por eso los nodos se registran con el
prefijo `n_` en graph.py (`n_knowledge`, `n_resolution`, ...), lo que ademas
distingue visiblemente los pasos ejecutables de los datos que transportan.
"""
from __future__ import annotations

from typing import Any, TypedDict


class ClaimGraphState(TypedDict, total=False):
    # --- Entrada ---
    claim_id: str
    customer_id: str
    requester_role: str
    channel: str
    message: str

    # --- Resultados por agente ---
    classification: dict[str, Any]      # IntakeAgent
    knowledge: dict[str, Any]           # KnowledgeAgent (RAG + memoria)
    pedido: dict[str, Any] | None       # datos verificados del CRM
    cliente: dict[str, Any] | None
    reasoning_steps: list[dict]         # bucle ReAct
    tools_disponibles: list[str]        # herramientas recuperadas por tool search
    decision: dict[str, Any]            # ResolutionAgent
    validation: dict[str, Any]          # ValidatorAgent
    actions_executed: list[dict]        # ActionAgent
    customer_response: str              # CommsAgent
    evaluation: dict[str, Any]          # Judge

    # --- Control de flujo ---
    status: str
    retries: int
    errors: list[str]
    requiere_aprobacion: bool
    motivo_aprobacion: str
    human_approval: dict[str, Any] | None
