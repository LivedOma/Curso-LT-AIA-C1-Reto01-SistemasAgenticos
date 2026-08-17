"""Gobierno de consumo: presupuesto de tokens y cortacircuitos.

Dos controles que operan sobre cada caso:

1. TokenBudget — contabiliza el consumo de tokens y su costo estimado por
   llamada al modelo. Al superar el umbral de aviso emite una alerta en la
   traza; al superar el limite duro impide nuevas llamadas al proveedor y el
   sistema continua con el motor determinista. Asi un caso patologico no puede
   consumir presupuesto de forma indefinida.

2. CircuitBreaker — abre el circuito tras N fallos consecutivos del proveedor
   (errores de red, cuota agotada, respuestas invalidas). Mientras esta abierto
   no se intentan mas llamadas: se degrada de inmediato al motor determinista,
   evitando latencia y gasto en reintentos condenados a fallar. Tras un periodo
   de enfriamiento el circuito pasa a semiabierto y permite una llamada de
   prueba.

Los precios son estimaciones publicas por millon de tokens y sirven para dar
visibilidad de costo, no para facturacion.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

# Costo estimado en USD por millon de tokens (entrada, salida).
PRECIOS: dict[str, tuple[float, float]] = {
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-1.5-flash": (0.075, 0.30),
    "claude-sonnet-4-6": (3.00, 15.00),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "_default": (0.15, 0.60),
    "mock": (0.0, 0.0),
}


def estimar_tokens(texto: str) -> int:
    """Estimacion por longitud: ~4 caracteres por token en español e ingles.

    Se usa cuando el proveedor no devuelve el conteo real; cuando si lo
    devuelve, se prefiere ese dato.
    """
    return max(1, len(texto) // 4)


def costo_usd(modelo: str, tokens_in: int, tokens_out: int) -> float:
    pin, pout = PRECIOS.get(modelo, PRECIOS["_default"])
    return (tokens_in / 1_000_000) * pin + (tokens_out / 1_000_000) * pout


@dataclass
class TokenBudget:
    """Presupuesto de tokens por caso."""
    limite_tokens: int = 40_000
    umbral_aviso: float = 0.75          # fraccion del limite que dispara alerta
    tokens_in: int = 0
    tokens_out: int = 0
    costo: float = 0.0
    llamadas: int = 0
    por_tarea: dict[str, int] = field(default_factory=dict)
    _aviso_emitido: bool = False

    @property
    def total(self) -> int:
        return self.tokens_in + self.tokens_out

    @property
    def consumido(self) -> float:
        return self.total / self.limite_tokens if self.limite_tokens else 0.0

    def agotado(self) -> bool:
        """True si no deben hacerse mas llamadas al proveedor en este caso."""
        return self.total >= self.limite_tokens

    def registrar(self, modelo: str, tarea: str, tokens_in: int, tokens_out: int) -> dict:
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        self.llamadas += 1
        self.costo += costo_usd(modelo, tokens_in, tokens_out)
        self.por_tarea[tarea] = self.por_tarea.get(tarea, 0) + tokens_in + tokens_out
        return {"tarea": tarea, "tokens_in": tokens_in, "tokens_out": tokens_out,
                "acumulado": self.total, "consumido_pct": round(self.consumido * 100, 1),
                "costo_usd": round(self.costo, 6)}

    def debe_avisar(self) -> bool:
        """Alerta unica al cruzar el umbral de aviso."""
        if not self._aviso_emitido and self.consumido >= self.umbral_aviso:
            self._aviso_emitido = True
            return True
        return False

    def resumen(self) -> dict:
        return {"tokens_entrada": self.tokens_in, "tokens_salida": self.tokens_out,
                "tokens_total": self.total, "limite": self.limite_tokens,
                "consumido_pct": round(self.consumido * 100, 1),
                "costo_estimado_usd": round(self.costo, 6),
                "llamadas_al_modelo": self.llamadas, "por_tarea": self.por_tarea}


class CircuitBreaker:
    """Cortacircuitos ante fallos repetidos del proveedor de modelo.

    Estados: cerrado (opera normal) -> abierto (no se llama al proveedor)
             -> semiabierto (una llamada de prueba tras el enfriamiento).
    """

    def __init__(self, umbral_fallos: int = 3, enfriamiento_s: float = 30.0):
        self.umbral_fallos = umbral_fallos
        self.enfriamiento_s = enfriamiento_s
        self.fallos_consecutivos = 0
        self.abierto_desde: float | None = None
        self.aperturas = 0

    @property
    def estado(self) -> str:
        if self.abierto_desde is None:
            return "cerrado"
        if time.monotonic() - self.abierto_desde >= self.enfriamiento_s:
            return "semiabierto"
        return "abierto"

    def permite_llamada(self) -> bool:
        return self.estado != "abierto"

    def registrar_exito(self) -> None:
        self.fallos_consecutivos = 0
        self.abierto_desde = None

    def registrar_fallo(self) -> bool:
        """Devuelve True si este fallo abrio el circuito."""
        self.fallos_consecutivos += 1
        if self.fallos_consecutivos >= self.umbral_fallos and self.abierto_desde is None:
            self.abierto_desde = time.monotonic()
            self.aperturas += 1
            return True
        return False

    def resumen(self) -> dict:
        return {"estado": self.estado, "fallos_consecutivos": self.fallos_consecutivos,
                "aperturas": self.aperturas, "umbral": self.umbral_fallos}
