"""Trazabilidad: cada paso del sistema se persiste como evento auditable.

Los eventos se guardan en PostgreSQL (tabla trace_events), lo que habilita:
  * Auditoria: reconstruir por que el sistema tomo una decision.
  * Evaluacion de trayectoria: detectar reintentos, fallos intermedios y
    ineficiencias que la respuesta final no revela.
"""
from __future__ import annotations

import logging
import time

from sqlalchemy.orm import Session

from app.db.models import TraceEvent

log = logging.getLogger("trace")


class NullTracer:
    """Tracer inerte para operaciones que no pertenecen a ningun caso.

    Los eventos de traza referencian un caso mediante clave foranea. Consultas
    de catalogo o de busqueda de herramientas ocurren fuera del ciclo de vida de
    un reclamo, de modo que no tienen caso al cual asociarse: usar aqui un
    tracer real provocaria una violacion de integridad referencial.
    """

    def log(self, *args, **kwargs) -> None:
        return None

    def summary(self) -> dict:
        return {}


class Tracer:
    def __init__(self, db: Session, claim_id: str):
        self.db = db
        self.claim_id = claim_id
        self._seq = 0
        self._t0 = time.perf_counter()
        self.counters = {"eventos": 0, "tool_calls": 0, "llm_calls": 0,
                         "errores": 0, "reintentos": 0, "fallbacks": 0,
                         "llamadas_omitidas": 0, "tokens": 0}
        self.costo_usd = 0.0

    def log(self, agent: str, event: str, payload: dict | None = None,
            level: str = "INFO", latency_ms: int = 0) -> None:
        self._seq += 1
        self.counters["eventos"] += 1
        if event == "tool_call":
            self.counters["tool_calls"] += 1
        elif event == "llm_call":
            self.counters["llm_calls"] += 1
        elif event == "retry":
            self.counters["reintentos"] += 1
        elif event == "llm_fallback":
            self.counters["fallbacks"] += 1
        elif event == "llm_skipped":
            self.counters["llamadas_omitidas"] += 1
        elif event == "token_usage" and payload:
            self.counters["tokens"] = payload.get("acumulado", self.counters["tokens"])
            self.costo_usd = payload.get("costo_usd", self.costo_usd)
        if level == "ERROR":
            self.counters["errores"] += 1

        self.db.add(TraceEvent(claim_id=self.claim_id, seq=self._seq, agent=agent,
                               event=event, level=level, payload=payload or {},
                               latency_ms=latency_ms))
        self.db.flush()
        log.info("[%s] %s.%s %s", self.claim_id, agent, event, payload or "")

    def summary(self) -> dict:
        return {**self.counters, "costo_usd": round(self.costo_usd, 6),
                "duracion_ms": int((time.perf_counter() - self._t0) * 1000)}
