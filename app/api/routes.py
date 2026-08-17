"""Rutas de la API REST."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas import (ClaimCreate, ClaimDetail, ClaimSummary, TraceEventOut,
                             ApprovalOut, ApprovalDecision, HealthOut)
from app.core.config import settings
from app.core.service import ClaimService
from app.core.tools import ToolRegistry
from app.core.tracing import NullTracer, Tracer
from app.db.models import Claim, TraceEvent, Customer, Order, CustomerMemory
from app.db.session import get_session
from app.llm.service import LLMService
from app.rag.knowledge_base import get_knowledge_base

log = logging.getLogger(__name__)
router = APIRouter()


def _summary(c: Claim) -> ClaimSummary:
    return ClaimSummary(
        id=c.id, customer_id=c.customer_id, status=c.status,
        categoria=(c.classification or {}).get("categoria"),
        decision=(c.decision or {}).get("tipo"),
        monto=(c.decision or {}).get("monto"),
        created_at=c.created_at)


# ------------------------------------------------------------------- sistema
@router.get("/health", response_model=HealthOut, tags=["Sistema"],
            summary="Estado del sistema y sus dependencias")
def health(db: Session = Depends(get_session)):
    try:
        db.execute(select(Customer).limit(1))
        dbs = "ok"
    except Exception as e:
        dbs = f"error: {e}"[:120]
    return HealthOut(status="ok", version=settings.app_version,
                     llm_provider=LLMService().active_provider, database=dbs,
                     politicas_indexadas=len(get_knowledge_base().documents))


# ------------------------------------------------------------------ reclamos
@router.post("/reclamos", response_model=ClaimDetail, status_code=status.HTTP_201_CREATED,
             tags=["Reclamos"], summary="Registrar un reclamo y ejecutar el flujo multi-agente")
def crear_reclamo(payload: ClaimCreate, db: Session = Depends(get_session)):
    """Ejecuta el grafo completo. Si el caso supera los umbrales de gobierno,
    queda en estado `pendiente_aprobacion` y aparece en la cola de aprobaciones."""
    if db.get(Customer, payload.customer_id) is None:
        raise HTTPException(404, f"El cliente {payload.customer_id} no existe en el CRM")
    service = ClaimService(db)
    claim = service.create_and_run(
        customer_id=payload.customer_id, message=payload.message,
        channel=payload.channel, requester_role=payload.requester_role)
    return ClaimDetail.model_validate(claim, from_attributes=True)


@router.get("/reclamos", response_model=list[ClaimSummary], tags=["Reclamos"],
            summary="Listar reclamos recientes")
def listar_reclamos(limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_session)):
    return [_summary(c) for c in ClaimService(db).list_claims(limit)]


@router.get("/reclamos/{claim_id}", response_model=ClaimDetail, tags=["Reclamos"],
            summary="Detalle completo de un reclamo")
def obtener_reclamo(claim_id: str, db: Session = Depends(get_session)):
    claim = ClaimService(db).get_claim(claim_id)
    if claim is None:
        raise HTTPException(404, f"El reclamo {claim_id} no existe")
    return ClaimDetail.model_validate(claim, from_attributes=True)


@router.get("/reclamos/{claim_id}/traza", response_model=list[TraceEventOut], tags=["Reclamos"],
            summary="Traza de auditoria del reclamo (evaluacion de trayectoria)")
def obtener_traza(claim_id: str, db: Session = Depends(get_session)):
    if db.get(Claim, claim_id) is None:
        raise HTTPException(404, f"El reclamo {claim_id} no existe")
    eventos = db.scalars(select(TraceEvent).where(TraceEvent.claim_id == claim_id)
                         .order_by(TraceEvent.id)).all()
    return [TraceEventOut.model_validate(e, from_attributes=True) for e in eventos]


# --------------------------------------------------------------- aprobaciones
@router.get("/aprobaciones", response_model=list[ApprovalOut], tags=["Aprobaciones (HITL)"],
            summary="Cola de aprobaciones humanas")
def listar_aprobaciones(estado: str | None = Query("pendiente",
                                                   pattern="^(pendiente|aprobado|rechazado|todas)$"),
                        db: Session = Depends(get_session)):
    filtro = None if estado == "todas" else estado
    return [ApprovalOut.model_validate(a, from_attributes=True)
            for a in ClaimService(db).list_approvals(filtro)]


@router.post("/aprobaciones/{approval_id}", response_model=ClaimDetail,
             tags=["Aprobaciones (HITL)"],
             summary="Resolver una aprobacion y reanudar la ejecucion del caso")
def resolver_aprobacion(approval_id: int, decision: ApprovalDecision,
                        db: Session = Depends(get_session)):
    """Aplica el veredicto humano y reanuda el grafo en el punto exacto de la pausa."""
    try:
        claim = ClaimService(db).resolve_approval(
            approval_id, decision.aprobado, decision.aprobador, decision.comentario)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return ClaimDetail.model_validate(claim, from_attributes=True)


# ------------------------------------------------- conocimiento y herramientas
@router.get("/conocimiento/politicas", tags=["Conocimiento (RAG)"],
            summary="Politicas corporativas indexadas")
def listar_politicas():
    return get_knowledge_base().list_documents()


@router.get("/conocimiento/buscar", tags=["Conocimiento (RAG)"],
            summary="Busqueda semantica sobre el conocimiento corporativo")
def buscar_conocimiento(q: str = Query(..., min_length=3), k: int = Query(3, ge=1, le=10)):
    return get_knowledge_base().retrieve(q, k)


@router.get("/herramientas", tags=["Herramientas"],
            summary="Catalogo de herramientas y permisos por rol")
def listar_herramientas(rol: str = Query("cliente"), db: Session = Depends(get_session)):
    registry = ToolRegistry(db, NullTracer())
    return registry.catalog(rol)


@router.get("/herramientas/buscar", tags=["Herramientas"],
            summary="Tool search: recuperacion dinamica de herramientas por intencion")
def buscar_herramientas(intencion: str = Query(..., min_length=3),
                        rol: str = Query("cliente"),
                        k: int = Query(3, ge=1, le=7),
                        db: Session = Depends(get_session)):
    """Devuelve solo las herramientas afines a la intencion y permitidas al rol.

    Es el mecanismo que evita inyectar el catalogo completo en el contexto del
    modelo: con cientos de herramientas, hacerlo saturaria la ventana y elevaria
    el riesgo de invocaciones erroneas.
    """
    registry = ToolRegistry(db, NullTracer())
    seleccion = registry.search(intencion, rol, k=k)
    return {"intencion": intencion, "rol": rol,
            "catalogo_total": len(registry.schemas),
            "cargadas_en_contexto": len(seleccion),
            "herramientas": seleccion}


# ------------------------------------------------------------------- CRM/demo
@router.get("/crm/clientes", tags=["CRM"], summary="Clientes registrados")
def listar_clientes(db: Session = Depends(get_session)):
    clientes = db.scalars(select(Customer)).all()
    out = []
    for c in clientes:
        mem = db.get(CustomerMemory, c.id)
        out.append({"id": c.id, "nombre": c.nombre, "segmento": c.segmento, "email": c.email,
                    "reclamos_previos": mem.reclamos_previos if mem else 0})
    return out


@router.get("/crm/pedidos", tags=["CRM"], summary="Pedidos registrados")
def listar_pedidos(db: Session = Depends(get_session)):
    return [{"id": o.id, "customer_id": o.customer_id, "producto": o.producto,
             "monto": o.monto, "dias_desde_compra": o.dias_desde_compra, "estado": o.estado}
            for o in db.scalars(select(Order)).all()]


@router.get("/memoria/{customer_id}", tags=["Memoria"],
            summary="Memoria de largo plazo de un cliente")
def obtener_memoria(customer_id: str, db: Session = Depends(get_session)):
    m = db.get(CustomerMemory, customer_id)
    if m is None:
        return {"customer_id": customer_id, "reclamos_previos": 0, "historial": []}
    return {"customer_id": customer_id, "reclamos_previos": m.reclamos_previos,
            "historial": m.historial}
