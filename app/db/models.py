"""Modelos de datos (SQLAlchemy 2.0) — persistencia en PostgreSQL.

Tablas:
  claims        : caso de reclamo y su estado completo
  approvals     : cola de aprobaciones human-in-the-loop
  trace_events  : trazabilidad evento por evento (auditoria)
  customer_memory: memoria de largo plazo por cliente
  customers/orders: CRM corporativo (semilla de demo)
"""
from datetime import datetime, timezone
from sqlalchemy import String, Float, Integer, DateTime, ForeignKey, Text, JSON
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Tipo JSON portable: JSONB nativo en PostgreSQL (indexable y eficiente) y JSON
# estandar en cualquier otro motor. Permite ejecutar la suite y el modo local
# sin PostgreSQL sin cambiar los modelos.
JSONType = JSON().with_variant(JSONB(), "postgresql")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Claim(Base):
    __tablename__ = "claims"

    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    customer_id: Mapped[str] = mapped_column(String(20), index=True)
    requester_role: Mapped[str] = mapped_column(String(20), default="cliente")
    channel: Mapped[str] = mapped_column(String(20), default="web")
    message: Mapped[str] = mapped_column(Text)

    status: Mapped[str] = mapped_column(String(30), default="recibido", index=True)
    classification: Mapped[dict] = mapped_column(JSONType, default=dict)
    knowledge: Mapped[dict] = mapped_column(JSONType, default=dict)
    reasoning_steps: Mapped[list] = mapped_column(JSONType, default=list)
    decision: Mapped[dict] = mapped_column(JSONType, default=dict)
    validation: Mapped[dict] = mapped_column(JSONType, default=dict)
    actions_executed: Mapped[list] = mapped_column(JSONType, default=list)
    evaluation: Mapped[dict] = mapped_column(JSONType, default=dict)
    customer_response: Mapped[str] = mapped_column(Text, default="")
    errors: Mapped[list] = mapped_column(JSONType, default=list)
    retries: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    approvals: Mapped[list["Approval"]] = relationship(back_populates="claim", cascade="all, delete-orphan")
    events: Mapped[list["TraceEvent"]] = relationship(back_populates="claim", cascade="all, delete-orphan")


class Approval(Base):
    """Cola de aprobaciones HITL. El caso queda pausado hasta resolverse."""
    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    claim_id: Mapped[str] = mapped_column(ForeignKey("claims.id"), index=True)
    motivo: Mapped[str] = mapped_column(String(200))
    monto: Mapped[float] = mapped_column(Float, default=0.0)
    decision_propuesta: Mapped[dict] = mapped_column(JSONType, default=dict)

    estado: Mapped[str] = mapped_column(String(20), default="pendiente", index=True)  # pendiente|aprobado|rechazado
    aprobador: Mapped[str] = mapped_column(String(80), default="")
    comentario: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    claim: Mapped["Claim"] = relationship(back_populates="approvals")


class TraceEvent(Base):
    """Un evento de la traza: pensamiento, tool call, decision, error, etc."""
    __tablename__ = "trace_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    claim_id: Mapped[str] = mapped_column(ForeignKey("claims.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    agent: Mapped[str] = mapped_column(String(40))
    event: Mapped[str] = mapped_column(String(40), index=True)
    level: Mapped[str] = mapped_column(String(10), default="INFO")
    payload: Mapped[dict] = mapped_column(JSONType, default=dict)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    claim: Mapped["Claim"] = relationship(back_populates="events")


class CustomerMemory(Base):
    """Memoria de largo plazo por cliente (persiste entre sesiones)."""
    __tablename__ = "customer_memory"

    customer_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    reclamos_previos: Mapped[int] = mapped_column(Integer, default=0)
    historial: Mapped[list] = mapped_column(JSONType, default=list)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Customer(Base):
    __tablename__ = "customers"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    nombre: Mapped[str] = mapped_column(String(120))
    segmento: Mapped[str] = mapped_column(String(20), default="estandar")
    email: Mapped[str] = mapped_column(String(120))


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    customer_id: Mapped[str] = mapped_column(String(20), index=True)
    producto: Mapped[str] = mapped_column(String(120))
    monto: Mapped[float] = mapped_column(Float)
    dias_desde_compra: Mapped[int] = mapped_column(Integer)
    estado: Mapped[str] = mapped_column(String(30), default="entregado")
