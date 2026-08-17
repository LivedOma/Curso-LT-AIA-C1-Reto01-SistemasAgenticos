"""Contratos de entrada/salida de la API (Pydantic v2)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class ClaimCreate(BaseModel):
    customer_id: str = Field(..., examples=["CUST-001"], description="ID del cliente en el CRM")
    message: str = Field(..., min_length=5, max_length=4000,
                         examples=["Me llego un cargo duplicado de $180 en mi pedido PED-1001"])
    channel: Literal["web", "email", "chat", "telefono"] = "web"
    requester_role: Literal["cliente", "agente_ia", "gerente", "admin"] = "cliente"


class ClaimSummary(BaseModel):
    id: str
    customer_id: str
    status: str
    categoria: str | None = None
    decision: str | None = None
    monto: float | None = None
    created_at: datetime


class ClaimDetail(BaseModel):
    id: str
    customer_id: str
    channel: str
    requester_role: str
    message: str
    status: str
    classification: dict[str, Any]
    knowledge: dict[str, Any]
    reasoning_steps: list[dict[str, Any]]
    decision: dict[str, Any]
    validation: dict[str, Any]
    actions_executed: list[dict[str, Any]]
    evaluation: dict[str, Any]
    customer_response: str
    errors: list[Any]
    retries: int
    created_at: datetime
    updated_at: datetime


class TraceEventOut(BaseModel):
    seq: int
    agent: str
    event: str
    level: str
    payload: dict[str, Any]
    latency_ms: int
    ts: datetime


class ApprovalOut(BaseModel):
    id: int
    claim_id: str
    motivo: str
    monto: float
    decision_propuesta: dict[str, Any]
    estado: str
    aprobador: str
    comentario: str
    created_at: datetime
    resolved_at: datetime | None = None


class ApprovalDecision(BaseModel):
    aprobado: bool
    aprobador: str = Field(..., min_length=2, examples=["gerente.ramirez"])
    comentario: str = Field("", max_length=500)


class HealthOut(BaseModel):
    status: str
    version: str
    llm_provider: str
    database: str
    politicas_indexadas: int
