"""Memoria de largo plazo del sistema (persistente en PostgreSQL).

Arquitectura de memoria por niveles, inspirada en el enfoque de memoria virtual:
  * Memoria de trabajo (contexto): el estado del grafo durante la ejecucion.
  * Memoria de largo plazo (almacen): historial acumulado por cliente.

Del almacen solo se "pagina" al contexto un resumen compacto (los ultimos N
casos y contadores agregados), evitando saturar la ventana del modelo con
informacion historica completa.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.db.models import CustomerMemory


class LongTermMemory:
    VENTANA_CONTEXTO = 3   # casos que se cargan al contexto del modelo

    def __init__(self, db: Session):
        self.db = db

    def recall(self, customer_id: str) -> dict:
        """Recupera un resumen compacto del historial del cliente."""
        m = self.db.get(CustomerMemory, customer_id)
        if m is None:
            return {"reclamos_previos": 0, "ultimos_casos": [], "reincidente": False}
        historial = m.historial or []
        return {
            "reclamos_previos": m.reclamos_previos,
            "ultimos_casos": historial[-self.VENTANA_CONTEXTO:],
            "reincidente": m.reclamos_previos >= 3,
        }

    def store(self, customer_id: str, resumen: dict) -> None:
        """Persiste el resultado del caso al cierre."""
        m = self.db.get(CustomerMemory, customer_id)
        if m is None:
            m = CustomerMemory(customer_id=customer_id, reclamos_previos=0, historial=[])
            self.db.add(m)
            self.db.flush()
        m.reclamos_previos = (m.reclamos_previos or 0) + 1
        # JSONB requiere reasignar la lista para que SQLAlchemy detecte el cambio
        m.historial = list(m.historial or []) + [
            {**resumen, "fecha": datetime.now(timezone.utc).isoformat()}]
        self.db.flush()

    def full_history(self, customer_id: str) -> list[dict]:
        m = self.db.get(CustomerMemory, customer_id)
        return list(m.historial or []) if m else []
