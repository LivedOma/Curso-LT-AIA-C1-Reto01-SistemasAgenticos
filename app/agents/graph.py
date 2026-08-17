"""Construccion del grafo multi-agente con LangGraph.

Topologia: supervisor Hub-and-Spoke expresado como grafo dirigido.

    intake -> knowledge -> resolution -> validator --(no aprobado, hay reintentos)--> resolution
                                             |
                                    (aprobado / agotado)
                                             v
                                           gate --(requiere humano)--> PAUSA (interrupt)
                                             |                              |
                                      (no requiere)                  (reanuda tras decision)
                                             v                              v
                                           action ------------------------->
                                             v
                                           comms -> judge -> FIN

El nodo `gate` puede detener la ejecucion: el grafo se interrumpe antes de
`action`, el estado queda persistido en el checkpointer y el caso espera en la
cola de aprobaciones. Cuando un gerente resuelve, la ejecucion se reanuda
exactamente en ese punto (ejecucion duradera), sin repetir el trabajo previo.
"""
from __future__ import annotations

import functools

from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver

from app.agents.state import ClaimGraphState
from app.agents import nodes
from app.core.config import settings


# ---------------------------------------------------------------- enrutadores
def route_after_validator(state: ClaimGraphState) -> str:
    """Bucle de correccion acotado (evita reflexion infinita)."""
    if state.get("validation", {}).get("aprobado"):
        return "gate"
    if state.get("retries", 0) < settings.max_reintentos_validacion:
        return "reintentar"
    return "fallback_escalamiento"


def route_after_gate(state: ClaimGraphState) -> str:
    return "esperar_aprobacion" if state.get("requiere_aprobacion") else "action"


def route_after_approval(state: ClaimGraphState) -> str:
    """Tras la decision humana: ejecutar o cerrar como rechazado."""
    approval = state.get("human_approval") or {}
    return "action" if approval.get("aprobado") else "comms"


# ------------------------------------------------------------- nodos auxiliares
def bump_retry(state: ClaimGraphState) -> dict:
    return {"retries": state.get("retries", 0) + 1}


def fallback_escalamiento(state: ClaimGraphState) -> dict:
    """Salida segura cuando el validador nunca aprueba: se deriva a un humano."""
    d = dict(state.get("decision", {}))
    d.update({"tipo": "escalamiento", "monto": 0.0,
              "politica_aplicada": "POL-ESCALAMIENTO-01",
              "justificacion": ("El validador independiente no aprobo la decision automatica "
                                "tras los reintentos permitidos; el caso se deriva a un "
                                "especialista humano.")})
    return {"decision": d, "status": "escalado"}


def esperar_aprobacion(state: ClaimGraphState) -> dict:
    """Punto de pausa: el estado queda persistido esperando decision humana."""
    return {"status": "pendiente_aprobacion"}


def aplicar_aprobacion(state: ClaimGraphState) -> dict:
    """Incorpora el veredicto humano a la decision antes de ejecutar."""
    approval = state.get("human_approval") or {}
    if approval.get("aprobado"):
        return {"status": "aprobado_por_humano"}
    d = dict(state.get("decision", {}))
    d.update({"tipo": "rechazo", "monto": 0.0,
              "justificacion": ("Solicitud no aprobada por el revisor humano. "
                                + (approval.get("comentario") or ""))})
    return {"decision": d, "status": "rechazado_por_humano"}


# ---------------------------------------------------------------- construccion
def build_graph(ctx: nodes.AgentContext, checkpointer=None):
    """Compila el grafo inyectando el contexto de dependencias en cada nodo."""
    g = StateGraph(ClaimGraphState)
    bind = lambda fn: functools.partial(fn, ctx=ctx)  # noqa: E731

    # Los nodos llevan el prefijo `n_`: LangGraph prohibe que un nodo comparta
    # nombre con una clave del estado (p. ej. `knowledge` o `decision`), y el
    # prefijo deja explicito en el grafo que se trata de un paso ejecutable.
    g.add_node("n_intake", bind(nodes.intake_agent))
    g.add_node("n_knowledge", bind(nodes.knowledge_agent))
    g.add_node("n_resolution", bind(nodes.resolution_agent))
    g.add_node("n_validator", bind(nodes.validator_agent))
    g.add_node("n_bump_retry", bump_retry)
    g.add_node("n_fallback_escalamiento", fallback_escalamiento)
    g.add_node("n_gate", bind(nodes.gate_agent))
    g.add_node("n_esperar_aprobacion", esperar_aprobacion)
    g.add_node("n_aplicar_aprobacion", aplicar_aprobacion)
    g.add_node("n_action", bind(nodes.action_agent))
    g.add_node("n_comms", bind(nodes.comms_agent))
    g.add_node("n_judge", bind(nodes.judge_agent))

    g.add_edge(START, "n_intake")
    g.add_edge("n_intake", "n_knowledge")
    g.add_edge("n_knowledge", "n_resolution")
    g.add_edge("n_resolution", "n_validator")

    g.add_conditional_edges("n_validator", route_after_validator, {
        "gate": "n_gate",
        "reintentar": "n_bump_retry",
        "fallback_escalamiento": "n_fallback_escalamiento",
    })
    g.add_edge("n_bump_retry", "n_resolution")
    g.add_edge("n_fallback_escalamiento", "n_gate")

    g.add_conditional_edges("n_gate", route_after_gate, {
        "esperar_aprobacion": "n_esperar_aprobacion",
        "action": "n_action",
    })
    g.add_edge("n_esperar_aprobacion", "n_aplicar_aprobacion")
    g.add_conditional_edges("n_aplicar_aprobacion", route_after_approval, {
        "action": "n_action",
        "comms": "n_comms",
    })

    g.add_edge("n_action", "n_comms")
    g.add_edge("n_comms", "n_judge")
    g.add_edge("n_judge", END)

    return g.compile(
        checkpointer=checkpointer or MemorySaver(),
        # Ejecucion duradera: el grafo se detiene ANTES de aplicar la aprobacion
        # y espera a que un humano resuelva en la cola.
        interrupt_before=["n_aplicar_aprobacion"],
    )
