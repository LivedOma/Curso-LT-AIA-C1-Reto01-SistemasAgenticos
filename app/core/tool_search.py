"""Tool Search: recuperacion dinamica de herramientas.

Problema que resuelve: inyectar el esquema de todas las herramientas en cada
llamada satura la ventana de contexto, encarece cada ciclo y aumenta el riesgo
de que el modelo invoque una herramienta equivocada o invente parametros. Con
siete herramientas el costo es tolerable; con cientos, inviable.

Enfoque: las descripciones y sinonimos de cada herramienta se indexan en el
mismo motor vectorial que el conocimiento corporativo. Ante una intencion
("necesito devolver el dinero de este pedido"), el registro recupera solo las
pocas herramientas relevantes y son esas las que se exponen al modelo.

El filtro de permisos se aplica ANTES de la busqueda: una herramienta que el rol
solicitante no puede ejecutar nunca llega siquiera a ser candidata, de modo que
el modelo no la ve y no puede intentar invocarla.
"""
from __future__ import annotations

import math
from collections import Counter

from app.rag.knowledge_base import normalize


# Terminos de intencion asociados a cada herramienta. Enriquecen la busqueda
# con el vocabulario que realmente usa un reclamo, no solo el nombre tecnico.
INTENCIONES: dict[str, str] = {
    "crm_get_customer": ("consultar cliente ficha datos personales identidad segmento "
                         "premium estandar verificar quien es el usuario correo"),
    "crm_get_order": ("consultar pedido orden compra producto monto precio fecha dias "
                      "antiguedad entrega estado verificar articulo factura"),
    "crm_update_case": ("actualizar caso reclamo estado cerrar resolver registrar nota "
                        "expediente seguimiento historial"),
    "payments_refund": ("reembolso devolucion dinero pago cargo duplicado abono "
                        "restitucion transferencia devolver importe monto reintegro"),
    "ticketing_create": ("ticket escalamiento especialista soporte derivar caso equipo "
                         "humano incidencia asignar revision manual"),
    "notify_email": ("notificar correo email mensaje avisar comunicar responder cliente "
                     "informar resolucion"),
    "admin_purge_data": ("administracion purgar borrar eliminar base de datos destructivo "
                         "sistema interno mantenimiento"),
}


class ToolIndex:
    """Indice TF-IDF sobre las descripciones e intenciones de las herramientas."""

    def __init__(self, schemas: dict[str, dict]):
        self.docs: dict[str, list[str]] = {}
        for name, schema in schemas.items():
            texto = f"{name.replace('_', ' ')} {schema.get('descripcion', '')} {INTENCIONES.get(name, '')}"
            self.docs[name] = normalize(texto)

        n = len(self.docs) or 1
        df = Counter()
        for toks in self.docs.values():
            df.update(set(toks))
        self.idf = {t: math.log((n + 1) / (d + 1)) + 1.0 for t, d in df.items()}
        self.vectors = {name: self._vectorize(toks) for name, toks in self.docs.items()}

    def _vectorize(self, tokens: list[str]) -> dict[str, float]:
        tf = Counter(tokens)
        vec = {t: (1 + math.log(f)) * self.idf.get(t, 1.0) for t, f in tf.items()}
        norma = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norma for t, v in vec.items()}

    def search(self, query: str, candidatas: set[str], k: int = 3) -> list[tuple[str, float]]:
        qv = self._vectorize(normalize(query))
        scored = []
        for name in candidatas:
            vec = self.vectors.get(name, {})
            score = sum(w * vec.get(t, 0.0) for t, w in qv.items())
            if score > 0:
                scored.append((name, round(float(score), 4)))
        scored.sort(key=lambda x: -x[1])
        return scored[:k]
