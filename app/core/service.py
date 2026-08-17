"""Servicio de orquestacion: punto de entrada unico del sistema multi-agente.

Responsabilidades:
  * Crear el caso y ejecutar el grafo hasta su fin o hasta la pausa de aprobacion.
  * Persistir el estado del caso y su traza en PostgreSQL.
  * Gestionar la cola de aprobaciones (HITL) y reanudar la ejecucion duradera.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.graph import build_graph
from app.agents.nodes import AgentContext
from app.core.memory import LongTermMemory
from app.core.tools import ToolRegistry
from app.core.tracing import Tracer
from app.db.models import Claim, Approval
from app.llm.service import LLMService
from app.rag.knowledge_base import get_knowledge_base

log = logging.getLogger(__name__)

# Checkpointer compartido: mantiene vivos los casos pausados entre peticiones.
from langgraph.checkpoint.memory import MemorySaver
_CHECKPOINTER = MemorySaver()


class ClaimService:

    def __init__(self, db: Session):
        self.db = db
        self.kb = get_knowledge_base()
        self.llm = LLMService()

    # ------------------------------------------------------------------ crear
    def create_and_run(self, customer_id: str, message: str, channel: str = "web",
                       requester_role: str = "cliente") -> Claim:
        claim_id = f"CLM-{uuid.uuid4().hex[:8].upper()}"
        claim = Claim(id=claim_id, customer_id=customer_id, message=message,
                      channel=channel, requester_role=requester_role, status="recibido")
        self.db.add(claim)
        self.db.flush()

        tracer = Tracer(self.db, claim_id)
        ctx = self._context(tracer)
        graph = build_graph(ctx, checkpointer=_CHECKPOINTER)

        budget = self.llm.nuevo_presupuesto()
        tracer.log("Supervisor", "plan", {
            "topologia": "hub-and-spoke (grafo LangGraph)",
            "nodos": ["intake", "knowledge", "resolution", "validator", "gate",
                      "action", "comms", "judge"],
            "proveedor_llm": self.llm.active_provider,
            "modelo": self.llm.model_name,
            "presupuesto_tokens": budget.limite_tokens,
        })

        initial = {"claim_id": claim_id, "customer_id": customer_id, "message": message,
                   "channel": channel, "requester_role": requester_role,
                   "status": "recibido", "retries": 0, "errors": [],
                   "reasoning_steps": [], "actions_executed": []}
        config = {"configurable": {"thread_id": claim_id}}

        try:
            final = graph.invoke(initial, config=config)
        except Exception as e:  # tolerancia a fallos: el caso nunca queda huerfano
            log.exception("Fallo la ejecucion del grafo")
            tracer.log("Supervisor", "unhandled_error", {"error": str(e)[:300]}, level="ERROR")
            claim.status = "error"
            claim.errors = [str(e)[:300]]
            self.db.commit()
            return claim

        self._persist(claim, final)

        # Si quedo pausado en la compuerta, encolar la aprobacion humana.
        if final.get("requiere_aprobacion") and not final.get("human_approval"):
            self._enqueue_approval(claim, final)

        tracer.log("Supervisor", "cost_summary",
                   {"consumo": budget.resumen(), "circuito": self.llm.breaker.resumen()})
        tracer.log("Supervisor", "run_finished",
                   {"status": claim.status, "metricas": tracer.summary()})
        self.db.commit()
        return claim

    # --------------------------------------------------------------- aprobar
    def resolve_approval(self, approval_id: int, aprobado: bool, aprobador: str,
                         comentario: str = "") -> Claim:
        """Aplica la decision humana y REANUDA el grafo donde quedo pausado."""
        approval = self.db.get(Approval, approval_id)
        if approval is None:
            raise ValueError(f"Aprobacion {approval_id} no existe")
        if approval.estado != "pendiente":
            raise ValueError(f"La aprobacion {approval_id} ya fue resuelta ({approval.estado})")

        approval.estado = "aprobado" if aprobado else "rechazado"
        approval.aprobador = aprobador
        approval.comentario = comentario
        approval.resolved_at = datetime.now(timezone.utc)
        self.db.flush()

        claim = self.db.get(Claim, approval.claim_id)
        tracer = Tracer(self.db, claim.id)
        budget = self.llm.nuevo_presupuesto()
        tracer.log("Supervisor", "hitl_response",
                   {"aprobado": aprobado, "aprobador": aprobador, "comentario": comentario})

        ctx = self._context(tracer)
        graph = build_graph(ctx, checkpointer=_CHECKPOINTER)
        config = {"configurable": {"thread_id": claim.id}}

        veredicto = {"aprobado": aprobado, "aprobador": aprobador,
                     "comentario": comentario,
                     "fecha": datetime.now(timezone.utc).isoformat()}
        try:
            # Inyecta el veredicto en el estado pausado y continua la ejecucion.
            graph.update_state(config, {"human_approval": veredicto})
            final = graph.invoke(None, config=config)
        except Exception as e:
            log.exception("Fallo la reanudacion del grafo")
            tracer.log("Supervisor", "resume_error", {"error": str(e)[:300]}, level="ERROR")
            claim.status = "error"
            self.db.commit()
            return claim

        self._persist(claim, final)
        tracer.log("Supervisor", "cost_summary",
                   {"consumo": budget.resumen(), "circuito": self.llm.breaker.resumen()})
        tracer.log("Supervisor", "run_resumed_finished",
                   {"status": claim.status, "metricas": tracer.summary()})
        self.db.commit()
        return claim

    # --------------------------------------------------------------- helpers
    def _context(self, tracer: Tracer) -> AgentContext:
        return AgentContext(llm=self.llm, tools=ToolRegistry(self.db, tracer),
                            kb=self.kb, memory=LongTermMemory(self.db), tracer=tracer)

    def _persist(self, claim: Claim, state: dict) -> None:
        claim.status = state.get("status", claim.status)
        claim.classification = state.get("classification", {}) or {}
        claim.knowledge = state.get("knowledge", {}) or {}
        claim.reasoning_steps = state.get("reasoning_steps", []) or []
        claim.decision = state.get("decision", {}) or {}
        claim.validation = state.get("validation", {}) or {}
        claim.actions_executed = state.get("actions_executed", []) or []
        claim.evaluation = state.get("evaluation", {}) or {}
        claim.customer_response = state.get("customer_response", "") or ""
        claim.errors = state.get("errors", []) or []
        claim.retries = state.get("retries", 0) or 0
        self.db.flush()

    def _enqueue_approval(self, claim: Claim, state: dict) -> Approval:
        approval = Approval(
            claim_id=claim.id,
            motivo=state.get("motivo_aprobacion", "")[:200],
            monto=float(state.get("decision", {}).get("monto") or 0),
            decision_propuesta=state.get("decision", {}) or {},
            estado="pendiente")
        self.db.add(approval)
        self.db.flush()
        log.info("Caso %s encolado para aprobacion humana: %s", claim.id, approval.motivo)
        return approval

    # --------------------------------------------------------------- consultas
    def get_claim(self, claim_id: str) -> Claim | None:
        return self.db.get(Claim, claim_id)

    def list_claims(self, limit: int = 50) -> list[Claim]:
        return list(self.db.scalars(
            select(Claim).order_by(Claim.created_at.desc()).limit(limit)))

    def list_approvals(self, estado: str | None = "pendiente") -> list[Approval]:
        stmt = select(Approval).order_by(Approval.created_at.desc())
        if estado:
            stmt = stmt.where(Approval.estado == estado)
        return list(self.db.scalars(stmt))
