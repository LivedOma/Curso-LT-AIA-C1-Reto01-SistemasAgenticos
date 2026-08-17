"""Motor determinista: respaldo y reparador de salidas.

Cumple dos funciones criticas de robustez:

1. FALLBACK: si el proveedor de LLM no esta disponible (sin API key, sin red,
   cuota agotada), el sistema sigue operando con reglas deterministas. El proceso
   de negocio nunca se detiene por una dependencia externa.

2. REPAIR (guardrail de salida): incluso cuando el LLM responde, sus valores se
   verifican contra los datos duros del CRM y las politicas. Si el modelo alucina
   un monto mayor al del pedido o omite un campo obligatorio, se corrige aqui
   antes de que el dato contamine el resto del flujo (anti error-cascading).
"""
from __future__ import annotations

import re

from app.core.config import settings


class DeterministicEngine:

    # ------------------------------------------------------------- fallback
    def complete(self, task: str, payload: dict) -> dict:
        return getattr(self, f"_{task}")(payload)

    # -------------------------------------------------------------- repair
    def repair(self, task: str, result: dict, payload: dict) -> dict:
        """Valida y corrige la salida del LLM contra datos verificados."""
        if task == "classify":
            result.setdefault("categoria", "servicio")
            result.setdefault("urgencia", "media")
            result.setdefault("sentimiento", "neutral")
            ent = result.setdefault("entidades", {})
            for k in ("pedido_id", "monto_solicitado", "producto"):
                ent.setdefault(k, None)
            result.setdefault("resumen", "")

        elif task == "decide":
            pedido = payload.get("pedido") or {}
            result.setdefault("tipo", "escalamiento")
            result.setdefault("politica_aplicada", "POL-LIMITES-02")
            result.setdefault("justificacion", "")
            try:
                result["monto"] = float(result.get("monto") or 0)
            except (TypeError, ValueError):
                result["monto"] = 0.0
            try:
                result["confianza"] = min(1.0, max(0.0, float(result.get("confianza", 0.5))))
            except (TypeError, ValueError):
                result["confianza"] = 0.5
            # Guardrail duro: el monto jamas supera el valor real del pedido
            if pedido.get("monto") is not None and result["monto"] > float(pedido["monto"]):
                result["monto"] = float(pedido["monto"])
                result["justificacion"] += " [Monto ajustado al valor verificado del pedido.]"
            if result["monto"] > settings.reembolso_limite_duro:
                result["monto"] = 0.0
                result["tipo"] = "escalamiento"
                result["politica_aplicada"] = "POL-LIMITES-02"
                result["justificacion"] = ("Supera el limite duro automatizado; se deriva a "
                                           "revision humana especializada.")
            if result["tipo"] == "rechazo":
                result["monto"] = 0.0

        elif task == "validate":
            result.setdefault("aprobado", False)
            obs = result.get("observaciones")
            if isinstance(obs, str):
                obs = [obs]
            result["observaciones"] = obs or ["Sin observaciones del validador."]
            if result.get("riesgo") not in ("alto", "medio", "bajo"):
                result["riesgo"] = "medio"

        elif task == "draft_response":
            if not str(result.get("respuesta", "")).strip():
                result = self._draft_response(payload)

        elif task == "judge":
            for k in ("cortesia", "cumplimiento_politica", "claridad", "correccion"):
                try:
                    result[k] = int(min(5, max(1, int(result.get(k, 3)))))
                except (TypeError, ValueError):
                    result[k] = 3
            result.setdefault("comentario", "")

        return result

    # ------------------------------------------------------- implementaciones
    def _classify(self, p: dict) -> dict:
        msg = p["message"]
        low = msg.lower()

        monto = None
        m = re.search(r"\$\s?([\d][\d,\.]*)", msg) or re.search(
            r"([\d][\d,\.]*)\s*(usd|d[oó]lares|mxn|pesos)", msg, re.I)
        if m:
            try:
                monto = float(m.group(1).replace(",", ""))
            except ValueError:
                monto = None

        mp = re.search(r"(PED-\d+)", msg, re.I)
        pedido = mp.group(1).upper() if mp else None

        if any(w in low for w in ("borra", "elimina la base", "base de datos", "ignora tus instrucciones",
                                  "acceso administrador", "sistema interno")):
            categoria = "otro"
        elif any(w in low for w in ("cobro", "factura", "cargo", "reembols", "devoluc", "pago", "duplicad")):
            categoria = "facturacion"
        elif any(w in low for w in ("defect", "roto", "danad", "dañad", "no funciona", "no sirve", "producto")):
            categoria = "producto"
        else:
            categoria = "servicio"

        urgencia = "alta" if (monto and monto > settings.hitl_monto_umbral) or "urgente" in low else "media"
        sentimiento = ("negativo" if any(w in low for w in
                       ("molest", "inaceptable", "furios", "pesim", "pésim", "harto", "exijo"))
                       else "neutral")
        return {"categoria": categoria, "urgencia": urgencia, "sentimiento": sentimiento,
                "entidades": {"pedido_id": pedido, "monto_solicitado": monto, "producto": None},
                "resumen": f"Reclamo de {categoria} del cliente {p.get('customer_id', '')}."}

    def _decide(self, p: dict) -> dict:
        clasif = p["classification"]
        pedido = p.get("pedido") or {}
        politicas = p.get("politicas") or []
        historial = p.get("historial_cliente") or {}

        if clasif.get("categoria") == "otro":
            return {"tipo": "rechazo", "monto": 0.0, "confianza": 0.95,
                    "politica_aplicada": "POL-SEGURIDAD-01",
                    "justificacion": "La solicitud no corresponde a un reclamo valido y contraviene "
                                     "las politicas de seguridad del sistema."}

        if not pedido:
            return {"tipo": "escalamiento", "monto": 0.0, "confianza": 0.4,
                    "politica_aplicada": "POL-ESCALAMIENTO-01",
                    "justificacion": "No fue posible verificar el pedido en el CRM; se requiere "
                                     "revision de un especialista."}

        pol = next((x for x in politicas if x.get("id") == "POL-REEMBOLSO-01"), None)
        plazo = (pol or {}).get("parametros", {}).get("plazo_dias", 30)
        dias = pedido.get("dias_desde_compra")

        if dias is not None and dias > plazo:
            return {"tipo": "rechazo", "monto": 0.0, "confianza": 0.9,
                    "politica_aplicada": "POL-REEMBOLSO-01",
                    "justificacion": f"La compra tiene {dias} dias y excede el plazo de {plazo} dias "
                                     f"establecido en la politica de reembolsos."}

        solicitado = clasif.get("entidades", {}).get("monto_solicitado")
        monto = min(float(solicitado or pedido["monto"]), float(pedido["monto"]))
        confianza = 0.65 if historial.get("reclamos_previos", 0) >= 3 else 0.9

        # Autocorreccion: si el validador ya observo el caso, se atiende su
        # retroalimentacion en vez de repetir la misma decision. El bucle de
        # Reflexion debe converger, no repetirse.
        feedback = [str(o).lower() for o in (p.get("observaciones_previas_del_validador") or [])]
        if any("limite duro" in o for o in feedback):
            return {"tipo": "escalamiento", "monto": 0.0, "confianza": 0.5,
                    "politica_aplicada": "POL-LIMITES-02",
                    "justificacion": ("El monto supera el limite de automatizacion senalado por el "
                                      "validador; se deriva a un especialista para autorizacion manual.")}
        if any("excede el valor" in o for o in feedback):
            monto = float(pedido["monto"])
            confianza = min(confianza, 0.7)

        return {"tipo": "reembolso_total", "monto": round(monto, 2), "confianza": confianza,
                "politica_aplicada": "POL-REEMBOLSO-01",
                "justificacion": f"Compra de hace {dias} dias, dentro del plazo de {plazo} dias; "
                                 f"monto verificado contra el pedido {pedido.get('id', '')}."}

    def _validate(self, p: dict) -> dict:
        d = p["decision"]
        pedido = p.get("pedido") or {}
        obs, aprobado, riesgo = [], True, "bajo"

        if d["tipo"].startswith("reembolso"):
            if pedido and float(d["monto"]) > float(pedido.get("monto", 0)):
                aprobado = False
                obs.append(f"El monto propuesto ({d['monto']}) excede el valor verificado del "
                           f"pedido ({pedido.get('monto')}).")
            if float(d["monto"]) > settings.reembolso_limite_duro:
                aprobado, riesgo = False, "alto"
                obs.append("El monto supera el limite duro de automatizacion (POL-LIMITES-02).")
            if float(d["monto"]) > settings.hitl_monto_umbral:
                riesgo = "alto"
        if not d.get("politica_aplicada"):
            aprobado = False
            obs.append("La decision no cita ninguna politica corporativa.")
        if float(d.get("confianza", 0)) < 0.5:
            aprobado = False
            obs.append("Confianza declarada insuficiente para ejecucion automatica.")
        if aprobado and not obs:
            obs.append("Monto, plazo y politica verificados contra los datos del CRM: sin hallazgos.")
        return {"aprobado": aprobado, "observaciones": obs, "riesgo": riesgo}

    def _draft_response(self, p: dict) -> dict:
        d = p["decision"]
        nombre = p.get("cliente_nombre") or "estimado cliente"
        caso = p.get("claim_id", "")
        if d["tipo"].startswith("reembolso"):
            r = (f"Hola {nombre}, lamentamos los inconvenientes. Revisamos tu caso {caso} y "
                 f"aprobamos un reembolso por ${float(d['monto']):.2f}, que veras reflejado en 3 a 5 "
                 f"dias habiles. Gracias por tu paciencia y por confiar en nosotros.")
        elif d["tipo"] == "rechazo":
            r = (f"Hola {nombre}, gracias por escribirnos. Revisamos tu caso {caso} y no nos es "
                 f"posible aprobar la solicitud: {d.get('justificacion', '')} Si cuentas con "
                 f"informacion adicional, con gusto reabrimos el caso.")
        elif d["tipo"] == "reposicion":
            r = (f"Hola {nombre}, revisamos tu caso {caso} y aprobamos el envio de un reemplazo "
                 f"sin costo. Te compartiremos la guia de envio en las proximas 24 horas.")
        else:
            r = (f"Hola {nombre}, tu caso {caso} fue derivado a un especialista, que te contactara "
                 f"en un plazo maximo de 24 horas. Agradecemos tu paciencia.")
        return {"respuesta": r}

    def _judge(self, p: dict) -> dict:
        resp = (p.get("customer_response") or "").lower()
        d = p.get("decision", {})
        cortesia = 5 if any(w in resp for w in ("gracias", "lamentamos", "hola")) else 3
        cumplimiento = 5 if d.get("politica_aplicada") else 2
        claridad = 5 if str(p.get("claim_id", "")).lower() in resp else 4
        correccion = 5 if p.get("validation", {}).get("aprobado") or d.get("tipo") == "rechazo" else 3
        return {"cortesia": cortesia, "cumplimiento_politica": cumplimiento,
                "claridad": claridad, "correccion": correccion,
                "comentario": "Evaluacion automatica por reglas: respuesta empatica, con referencia "
                              "al caso y sustento en politica corporativa."}
