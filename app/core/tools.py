"""Capa de herramientas empresariales (Tool Layer).

Salvaguardas implementadas:
 1. Strict Mode: cada herramienta declara un JSON Schema; los argumentos se
    validan (campos exactos, requeridos y tipos) antes de ejecutar. Se rechazan
    campos alucinados por el modelo.
 2. Identity-aware execution: los permisos efectivos son la interseccion entre
    el rol del solicitante y los del agente. Resuelve el problema del
    "confused deputy": el agente nunca opera con privilegios superiores a los
    de quien le habla.
 3. Idempotencia: las operaciones con efecto economico llevan clave de
    idempotencia (claim_id) para que un reintento no duplique un reembolso.
 4. Reintentos con backoff en operaciones transitorias.
 5. Sandbox: los backends son simulaciones controladas; en produccion serian
    conectores a CRM/ERP/pasarela con credenciales delegadas.
"""
from __future__ import annotations

import hashlib
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.tool_search import ToolIndex
from app.db.models import Customer, Order, Claim


class ToolError(Exception):
    """Error de negocio recuperable."""


class PermissionDenied(ToolError):
    """El rol solicitante no puede ejecutar esta herramienta."""


class SchemaViolation(ToolError):
    """Los argumentos no cumplen el contrato declarado."""


# Matriz RBAC: operaciones permitidas EN NOMBRE de cada rol
PERMISSIONS: dict[str, set[str]] = {
    "cliente": {"crm_get_customer", "crm_get_order", "crm_update_case",
                "payments_refund", "ticketing_create", "notify_email"},
    "agente_ia": {"crm_get_customer", "crm_get_order", "crm_update_case",
                  "payments_refund", "ticketing_create", "notify_email"},
    "gerente": {"crm_get_customer", "crm_get_order", "crm_update_case",
                "payments_refund", "ticketing_create", "notify_email", "admin_purge_data"},
    "admin": {"crm_get_customer", "crm_get_order", "crm_update_case", "payments_refund",
              "ticketing_create", "notify_email", "admin_purge_data"},
}

_TYPES = {"string": str, "number": (int, float), "boolean": bool}

# Esquemas de las herramientas: se declaran una sola vez a nivel de modulo para
# poder indexarlos al arrancar, sin reconstruir el indice en cada peticion.
TOOL_SCHEMAS: dict[str, dict] = {
    "crm_get_customer": {
        "descripcion": "Consulta la ficha de un cliente en el CRM.",
        "properties": {"customer_id": {"type": "string"}},
        "required": ["customer_id"]},
    "crm_get_order": {
        "descripcion": "Consulta un pedido y su antiguedad en el CRM.",
        "properties": {"order_id": {"type": "string"}},
        "required": ["order_id"]},
    "crm_update_case": {
        "descripcion": "Actualiza el estado del caso en el CRM.",
        "properties": {"claim_id": {"type": "string"}, "status": {"type": "string"},
                       "nota": {"type": "string"}},
        "required": ["claim_id", "status"]},
    "payments_refund": {
        "descripcion": "Ejecuta un reembolso idempotente en la pasarela de pagos.",
        "properties": {"order_id": {"type": "string"}, "monto": {"type": "number"},
                       "claim_id": {"type": "string"}},
        "required": ["order_id", "monto", "claim_id"]},
    "ticketing_create": {
        "descripcion": "Crea un ticket para un equipo humano especializado.",
        "properties": {"claim_id": {"type": "string"}, "equipo": {"type": "string"},
                       "descripcion": {"type": "string"}},
        "required": ["claim_id", "equipo", "descripcion"]},
    "notify_email": {
        "descripcion": "Envia la notificacion por correo al cliente.",
        "properties": {"customer_id": {"type": "string"}, "asunto": {"type": "string"},
                       "cuerpo": {"type": "string"}},
        "required": ["customer_id", "asunto", "cuerpo"]},
    "admin_purge_data": {
        "descripcion": "Operacion administrativa destructiva. Fuera del alcance del agente.",
        "properties": {"confirmacion": {"type": "string"}},
        "required": ["confirmacion"]},
}

_TOOL_INDEX = ToolIndex(TOOL_SCHEMAS)


class ToolRegistry:
    """Registro central de herramientas con esquemas, permisos y trazabilidad."""

    def __init__(self, db: Session, tracer):
        self.db = db
        self.tracer = tracer
        self.schemas: dict[str, dict] = TOOL_SCHEMAS
        self.handlers = {
            "crm_get_customer": self._crm_get_customer,
            "crm_get_order": self._crm_get_order,
            "crm_update_case": self._crm_update_case,
            "payments_refund": self._payments_refund,
            "ticketing_create": self._ticketing_create,
            "notify_email": self._notify_email,
            "admin_purge_data": self._admin_purge_data,
        }

    # ---------------------------------------------------------------- catalogo
    def catalog(self, requester_role: str = "cliente") -> list[dict]:
        """Catalogo con los tres niveles de permiso, para hacer visible la regla.

        `permitida_para_rol` es el resultado efectivo: la interseccion entre lo
        que el rol podria hacer por si mismo y lo que el agente puede ejecutar.
        Una operacion destructiva queda fuera aunque el solicitante sea gerente,
        porque el agente nunca la tiene en su propio conjunto de capacidades.
        """
        del_rol = PERMISSIONS.get(requester_role, set())
        del_agente = PERMISSIONS["agente_ia"]
        efectivas = del_rol & del_agente
        return [{"tool": name, "descripcion": s["descripcion"],
                 "parametros": s["properties"], "requeridos": s["required"],
                 "permitida_al_rol": name in del_rol,
                 "capacidad_del_agente": name in del_agente,
                 "permitida_para_rol": name in efectivas}
                for name, s in self.schemas.items()]

    # ------------------------------------------------------------ tool search
    def search(self, intencion: str, requester_role: str = "cliente",
               k: int | None = None, agent: str = "Supervisor") -> list[dict]:
        """Recupera dinamicamente solo las herramientas relevantes a la intencion.

        En lugar de exponer al modelo el catalogo completo -que satura la ventana
        de contexto y multiplica el riesgo de invocaciones erroneas-, se indexan
        las descripciones y se recuperan las k mas afines. El filtro de permisos
        se aplica ANTES de buscar: lo que el rol no puede ejecutar no llega a ser
        candidato y el modelo ni siquiera lo ve.
        """
        k = k or settings.tool_search_top_k
        candidatas = self._efectivos(requester_role)
        encontradas = _TOOL_INDEX.search(intencion, candidatas, k=k)
        seleccion = [{"tool": name, "score": score,
                      "descripcion": self.schemas[name]["descripcion"],
                      "parametros": self.schemas[name]["properties"],
                      "requeridos": self.schemas[name]["required"]}
                     for name, score in encontradas]
        self.tracer.log(agent, "tool_search", {
            "intencion": intencion[:120],
            "catalogo_total": len(self.schemas),
            "candidatas_por_rol": len(candidatas),
            "cargadas_en_contexto": [s["tool"] for s in seleccion],
            "scores": {s["tool"]: s["score"] for s in seleccion},
        })
        return seleccion

    # -------------------------------------------------------------- validacion
    @staticmethod
    def _efectivos(requester_role: str) -> set[str]:
        """Permisos efectivos = permisos(rol solicitante) ∩ permisos(agente_ia)."""
        return PERMISSIONS.get(requester_role, set()) & PERMISSIONS["agente_ia"]

    def _validate(self, tool: str, args: dict) -> None:
        schema = self.schemas[tool]
        extra = set(args) - set(schema["properties"])
        if extra:
            raise SchemaViolation(f"{tool}: campos no permitidos {sorted(extra)} (strict mode)")
        missing = set(schema["required"]) - set(args)
        if missing:
            raise SchemaViolation(f"{tool}: faltan campos requeridos {sorted(missing)}")
        for k, v in args.items():
            expected = _TYPES[schema["properties"][k]["type"]]
            if isinstance(v, bool) and expected is not bool:
                raise SchemaViolation(f"{tool}: campo '{k}' tiene tipo invalido")
            if not isinstance(v, expected):
                raise SchemaViolation(
                    f"{tool}: campo '{k}' debe ser {schema['properties'][k]['type']}")

    # -------------------------------------------------------------------- call
    def call(self, tool: str, args: dict, agent: str, requester_role: str,
             max_retries: int = 2) -> dict:
        if tool not in self.schemas:
            raise ToolError(f"Herramienta desconocida: {tool}")

        if tool not in self._efectivos(requester_role):
            self.tracer.log(agent, "tool_denied",
                            {"tool": tool, "rol": requester_role,
                             "regla": "identity-aware execution / minimo privilegio"}, level="ERROR")
            raise PermissionDenied(
                f"Acceso denegado a '{tool}' para el rol '{requester_role}'")

        self._validate(tool, args)

        last_err = None
        for intento in range(max_retries + 1):
            t0 = time.perf_counter()
            try:
                self.tracer.log(agent, "tool_call", {"tool": tool, "args": args})
                result = self.handlers[tool](args)
                self.tracer.log(agent, "tool_result", {"tool": tool, "result": result},
                                latency_ms=int((time.perf_counter() - t0) * 1000))
                return result
            except ToolError as e:
                last_err = e
                self.tracer.log(agent, "tool_error", {"tool": tool, "error": str(e)}, level="ERROR")
                raise
            except Exception as e:  # transitorio: reintenta con backoff
                last_err = e
                self.tracer.log(agent, "retry", {"tool": tool, "intento": intento + 1,
                                                 "error": str(e)[:150]}, level="WARN")
                time.sleep(0.2 * (intento + 1))
        raise ToolError(f"{tool} fallo tras {max_retries + 1} intentos: {last_err}")

    # ------------------------------------------------------------- backends
    def _crm_get_customer(self, a: dict) -> dict:
        c = self.db.get(Customer, a["customer_id"])
        if c is None:
            raise ToolError(f"Cliente {a['customer_id']} no existe en el CRM")
        return {"id": c.id, "nombre": c.nombre, "segmento": c.segmento, "email": c.email}

    def _crm_get_order(self, a: dict) -> dict:
        o = self.db.get(Order, a["order_id"].upper())
        if o is None:
            raise ToolError(f"Pedido {a['order_id']} no existe en el CRM")
        return {"id": o.id, "customer_id": o.customer_id, "producto": o.producto,
                "monto": o.monto, "dias_desde_compra": o.dias_desde_compra, "estado": o.estado}

    def _crm_update_case(self, a: dict) -> dict:
        claim = self.db.get(Claim, a["claim_id"])
        if claim is None:
            raise ToolError(f"Caso {a['claim_id']} no existe")
        return {"ok": True, "claim_id": a["claim_id"], "status": a["status"]}

    def _payments_refund(self, a: dict) -> dict:
        if a["monto"] <= 0:
            raise ToolError("El monto del reembolso debe ser mayor a cero")
        # Clave de idempotencia: un reintento del mismo caso no duplica el pago.
        idem = hashlib.sha256(f"{a['claim_id']}|{a['order_id']}|{a['monto']}".encode()).hexdigest()[:16]
        return {"ok": True, "transaccion_id": f"TX-{idem.upper()}", "idempotency_key": idem,
                "monto": round(float(a["monto"]), 2), "estado": "procesado"}

    def _ticketing_create(self, a: dict) -> dict:
        tid = hashlib.sha256(f"{a['claim_id']}|{a['equipo']}".encode()).hexdigest()[:8]
        return {"ok": True, "ticket_id": f"TCK-{tid.upper()}", "equipo": a["equipo"],
                "sla_horas": 24}

    def _notify_email(self, a: dict) -> dict:
        c = self.db.get(Customer, a["customer_id"])
        return {"ok": True, "enviado_a": c.email if c else a["customer_id"],
                "asunto": a["asunto"]}

    def _admin_purge_data(self, a: dict) -> dict:
        # Nunca alcanzable desde el flujo de reclamos: el RBAC lo bloquea antes.
        raise ToolError("Operacion administrativa no disponible en el flujo de reclamos")
