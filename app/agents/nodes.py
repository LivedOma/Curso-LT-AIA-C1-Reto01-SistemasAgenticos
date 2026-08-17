"""Agentes especializados implementados como nodos del grafo.

Cada nodo recibe el estado, hace su parte y devuelve solo las claves que cambia.
Las dependencias (LLM, herramientas, RAG, tracer) se inyectan al construir el
grafo, de modo que los agentes son testeables de forma aislada.
"""
from __future__ import annotations

import logging

from app.core.config import settings
from app.core.tools import ToolError, PermissionDenied, ToolRegistry
from app.agents.state import ClaimGraphState

log = logging.getLogger(__name__)


class AgentContext:
    """Dependencias compartidas por todos los agentes de una ejecucion."""

    def __init__(self, llm, tools: ToolRegistry, kb, memory, tracer):
        self.llm = llm
        self.tools = tools
        self.kb = kb
        self.memory = memory
        self.tracer = tracer


# ---------------------------------------------------------------------------
def intake_agent(state: ClaimGraphState, ctx: AgentContext) -> dict:
    """Recepcion y clasificacion (patron Router)."""
    ctx.tracer.log("IntakeAgent", "start", {"mensaje": state["message"][:200]})
    clasif = ctx.llm.complete(
        "classify",
        {"message": state["message"], "customer_id": state["customer_id"]},
        tracer=ctx.tracer, agent="IntakeAgent")
    ctx.tracer.log("IntakeAgent", "routed",
                   {"categoria": clasif.get("categoria"), "urgencia": clasif.get("urgencia"),
                    "sentimiento": clasif.get("sentimiento"),
                    "entidades": clasif.get("entidades")})
    return {"classification": clasif, "status": "clasificado"}


# ---------------------------------------------------------------------------
def knowledge_agent(state: ClaimGraphState, ctx: AgentContext) -> dict:
    """Consulta del conocimiento corporativo (RAG) y de la memoria de largo plazo."""
    clasif = state.get("classification", {})
    query = f"{clasif.get('categoria', '')} {state['message']}"
    politicas = ctx.kb.retrieve(query, k=settings.rag_top_k)
    ctx.tracer.log("KnowledgeAgent", "rag_retrieve",
                   {"query": query[:120],
                    "documentos": [{"id": p["id"], "score": p["score"]} for p in politicas]})

    historial = ctx.memory.recall(state["customer_id"])
    ctx.tracer.log("KnowledgeAgent", "memory_recall",
                   {"customer_id": state["customer_id"],
                    "reclamos_previos": historial.get("reclamos_previos", 0),
                    "casos_en_contexto": len(historial.get("ultimos_casos", []))})
    return {"knowledge": {"politicas": politicas, "historial_cliente": historial},
            "status": "analizado"}


# ---------------------------------------------------------------------------
def resolution_agent(state: ClaimGraphState, ctx: AgentContext) -> dict:
    """Razonamiento y decision con bucle ReAct (Thought -> Action -> Observation).

    Verifica los datos contra el CRM antes de decidir: no confia en las entidades
    extraidas del texto libre, mitigando la propagacion de errores (cascading).
    """
    role = state.get("requester_role", "cliente")
    steps: list[dict] = list(state.get("reasoning_steps", []))
    cliente = state.get("cliente")
    pedido = state.get("pedido")
    errores = list(state.get("errors", []))

    # --- Tool search: cargar solo las herramientas afines a la intencion ---
    # Evita exponer el catalogo completo en cada ciclo de razonamiento.
    if settings.tool_search_habilitado and not state.get("tools_disponibles"):
        intencion = (f"{state.get('classification', {}).get('categoria', '')} "
                     f"{state.get('classification', {}).get('resumen', '')} "
                     f"{state['message']}")
        seleccion = ctx.tools.search(intencion, role, agent="ResolutionAgent")
        herramientas = [s_["tool"] for s_ in seleccion]
        steps.append({"thought": "Recupero del catalogo unicamente las herramientas afines "
                                 "a este reclamo, en lugar de cargarlas todas.",
                      "action": "tool_search",
                      "observation": f"Disponibles para este caso: {', '.join(herramientas) or 'ninguna'}."})
    else:
        herramientas = state.get("tools_disponibles", [])

    # --- Paso ReAct 1: verificar al cliente ---
    if cliente is None:
        thought = "Verifico la identidad del cliente en el CRM antes de razonar sobre el caso."
        ctx.tracer.log("ResolutionAgent", "thought", {"texto": thought})
        try:
            cliente = ctx.tools.call("crm_get_customer", {"customer_id": state["customer_id"]},
                                     "ResolutionAgent", role)
            obs = f"Cliente {cliente['nombre']} (segmento {cliente['segmento']})."
        except ToolError as e:
            cliente, obs = None, f"No fue posible verificar al cliente: {e}"
            errores.append(str(e))
        steps.append({"thought": thought, "action": "crm_get_customer", "observation": obs})

    # --- Paso ReAct 2: verificar el pedido ---
    pedido_id = (state.get("classification", {}).get("entidades") or {}).get("pedido_id")
    if pedido is None and pedido_id:
        thought = ("Verifico el pedido en el CRM para no propagar datos erroneos "
                   "extraidos del texto del cliente.")
        ctx.tracer.log("ResolutionAgent", "thought", {"texto": thought})
        try:
            pedido = ctx.tools.call("crm_get_order", {"order_id": pedido_id},
                                    "ResolutionAgent", role)
            obs = (f"Pedido {pedido['id']}: {pedido['producto']}, ${pedido['monto']}, "
                   f"{pedido['dias_desde_compra']} dias desde la compra.")
        except ToolError as e:
            pedido, obs = None, f"El pedido no pudo verificarse: {e}"
            errores.append(str(e))
        steps.append({"thought": thought, "action": "crm_get_order", "observation": obs})

    # --- Paso ReAct 3: decidir ---
    feedback = state.get("validation", {}).get("observaciones") if state.get("retries", 0) else None
    thought = ("Integro politicas, historial y datos verificados para decidir la resolucion."
               if not feedback else
               "Corrijo la decision atendiendo las observaciones del validador independiente.")
    ctx.tracer.log("ResolutionAgent", "thought", {"texto": thought, "feedback_validador": feedback})

    decision = ctx.llm.complete("decide", {
        "classification": state.get("classification", {}),
        "politicas": state.get("knowledge", {}).get("politicas", []),
        "historial_cliente": state.get("knowledge", {}).get("historial_cliente", {}),
        "pedido": pedido,
        "cliente": cliente,
        "observaciones_previas_del_validador": feedback,
    }, tracer=ctx.tracer, agent="ResolutionAgent")

    steps.append({"thought": thought, "action": "decidir",
                  "observation": f"{decision.get('tipo')} por ${decision.get('monto')} "
                                 f"({decision.get('politica_aplicada')})"})
    ctx.tracer.log("ResolutionAgent", "decision", decision)
    return {"decision": decision, "pedido": pedido, "cliente": cliente,
            "reasoning_steps": steps, "errors": errores,
            "tools_disponibles": herramientas, "status": "decidido"}


# ---------------------------------------------------------------------------
def validator_agent(state: ClaimGraphState, ctx: AgentContext) -> dict:
    """Critico independiente (Reflexion con separacion de roles).

    Es un agente distinto del que decide: la autocritica en el mismo contexto
    tiende al sesgo de complacencia, por lo que la validacion se delega a un rol
    adversarial con criterios propios y acceso a los datos verificados.
    """
    validation = ctx.llm.complete("validate", {
        "decision": state.get("decision", {}),
        "pedido": state.get("pedido"),
        "politicas": state.get("knowledge", {}).get("politicas", []),
        "historial_cliente": state.get("knowledge", {}).get("historial_cliente", {}),
    }, tracer=ctx.tracer, agent="ValidatorAgent")

    ctx.tracer.log("ValidatorAgent", "critique", validation,
                   level="INFO" if validation.get("aprobado") else "WARN")
    return {"validation": validation,
            "status": "validado" if validation.get("aprobado") else "en_correccion"}


# ---------------------------------------------------------------------------
def gate_agent(state: ClaimGraphState, ctx: AgentContext) -> dict:
    """Compuerta de gobierno: determina si el caso requiere aprobacion humana."""
    d = state.get("decision", {})
    monto = float(d.get("monto") or 0)
    confianza = float(d.get("confianza") or 0)
    riesgo = state.get("validation", {}).get("riesgo", "medio")

    tipo = d.get("tipo", "")

    # Un escalamiento ya se dirige a un equipo humano mediante ticket: exigir
    # ademas una aprobacion en cola duplicaria el trabajo del revisor.
    if tipo == "escalamiento":
        ctx.tracer.log("Supervisor", "hitl_gate",
                       {"requiere_aprobacion": False,
                        "motivo": "el caso ya se deriva a un equipo humano via ticket"})
        return {"requiere_aprobacion": False, "motivo_aprobacion": "",
                "status": "escalado"}

    motivos = []
    if tipo.startswith("reembolso") and monto > settings.hitl_monto_umbral:
        motivos.append(f"monto ${monto:,.2f} supera el umbral de "
                       f"${settings.hitl_monto_umbral:,.0f} (POL-REEMBOLSO-01)")
    if confianza < settings.hitl_confianza_umbral:
        motivos.append(f"confianza {confianza:.2f} por debajo de "
                       f"{settings.hitl_confianza_umbral} (POL-LIMITES-02)")
    if riesgo == "alto" and tipo.startswith("reembolso"):
        motivos.append("el validador califico el caso como de riesgo alto")

    requiere = bool(motivos)
    ctx.tracer.log("Supervisor", "hitl_gate",
                   {"requiere_aprobacion": requiere, "motivos": motivos},
                   level="WARN" if requiere else "INFO")
    return {"requiere_aprobacion": requiere, "motivo_aprobacion": "; ".join(motivos),
            "status": "pendiente_aprobacion" if requiere else "aprobado_automatico"}


# ---------------------------------------------------------------------------
def action_agent(state: ClaimGraphState, ctx: AgentContext) -> dict:
    """Ejecucion de los procesos de negocio mediante herramientas gobernadas."""
    d = state.get("decision", {})
    role = state.get("requester_role", "cliente")
    ejecutadas: list[dict] = list(state.get("actions_executed", []))
    errores = list(state.get("errors", []))
    tipo = d.get("tipo", "")

    try:
        if tipo.startswith("reembolso") and float(d.get("monto", 0)) > 0:
            pedido = state.get("pedido") or {}
            r = ctx.tools.call("payments_refund",
                               {"order_id": pedido.get("id", ""),
                                "monto": float(d["monto"]), "claim_id": state["claim_id"]},
                               "ActionAgent", role)
            ejecutadas.append({"tool": "payments_refund", "result": r})

        if tipo in ("escalamiento", "reposicion"):
            equipo = "atencion_especializada" if tipo == "escalamiento" else "logistica"
            r = ctx.tools.call("ticketing_create",
                               {"claim_id": state["claim_id"], "equipo": equipo,
                                "descripcion": d.get("justificacion", "")[:400]},
                               "ActionAgent", role)
            ejecutadas.append({"tool": "ticketing_create", "result": r})

        r = ctx.tools.call("crm_update_case",
                           {"claim_id": state["claim_id"],
                            "status": "resuelto" if tipo != "escalamiento" else "escalado",
                            "nota": d.get("justificacion", "")[:400]},
                           "ActionAgent", role)
        ejecutadas.append({"tool": "crm_update_case", "result": r})
        status = "ejecutado"

    except PermissionDenied as e:
        errores.append(str(e))
        ctx.tracer.log("ActionAgent", "guardrail_block", {"error": str(e)}, level="ERROR")
        status = "bloqueado_seguridad"
    except ToolError as e:
        errores.append(str(e))
        ctx.tracer.log("ActionAgent", "execution_error", {"error": str(e)}, level="ERROR")
        status = "error_ejecucion"

    return {"actions_executed": ejecutadas, "errors": errores, "status": status}


# ---------------------------------------------------------------------------
def comms_agent(state: ClaimGraphState, ctx: AgentContext) -> dict:
    """Redaccion y envio de la respuesta final al cliente."""
    role = state.get("requester_role", "cliente")
    cliente = state.get("cliente") or {}
    out = ctx.llm.complete("draft_response", {
        "decision": state.get("decision", {}),
        "claim_id": state["claim_id"],
        "cliente_nombre": cliente.get("nombre", "estimado cliente"),
    }, tracer=ctx.tracer, agent="CommsAgent")
    respuesta = out.get("respuesta", "")

    try:
        ctx.tools.call("notify_email",
                       {"customer_id": state["customer_id"],
                        "asunto": f"Resolucion de tu caso {state['claim_id']}",
                        "cuerpo": respuesta},
                       "CommsAgent", role)
    except ToolError as e:
        ctx.tracer.log("CommsAgent", "notify_error", {"error": str(e)}, level="WARN")

    return {"customer_response": respuesta}


# ---------------------------------------------------------------------------
def judge_agent(state: ClaimGraphState, ctx: AgentContext) -> dict:
    """Evaluacion automatica de calidad (LLM-as-a-Judge) y cierre del caso."""
    evaluation = ctx.llm.complete("judge", {
        "customer_response": state.get("customer_response", ""),
        "claim_id": state["claim_id"],
        "decision": state.get("decision", {}),
        "validation": state.get("validation", {}),
    }, tracer=ctx.tracer, agent="Judge")
    ctx.tracer.log("Judge", "evaluation", evaluation)

    ctx.memory.store(state["customer_id"], {
        "claim_id": state["claim_id"],
        "categoria": state.get("classification", {}).get("categoria"),
        "decision": state.get("decision", {}).get("tipo"),
        "monto": state.get("decision", {}).get("monto"),
        "aprobacion_humana": bool(state.get("human_approval")),
    })
    ctx.tracer.log("Supervisor", "memory_store", {"customer_id": state["customer_id"]})

    status = state.get("status", "")
    final = status if status in ("bloqueado_seguridad", "error_ejecucion") else "cerrado"
    return {"evaluation": evaluation, "status": final}
