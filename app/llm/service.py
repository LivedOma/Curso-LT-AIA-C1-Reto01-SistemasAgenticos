"""Capa de modelos de lenguaje multi-proveedor.

Proveedores soportados: gemini | anthropic | groq | ollama | mock
Todos exponen la misma interfaz:  complete(task, payload) -> dict

Diseño clave:
  * Structured outputs: cada tarea define un contrato JSON de salida fijo;
    la respuesta se valida y, si el modelo devuelve algo invalido, se aplica
    reparacion y en ultimo caso el fallback determinista (nunca rompe el flujo).
  * Fallback en cascada: si el proveedor configurado falla (sin API key, sin
    red, cuota agotada), el sistema degrada al motor determinista y lo registra
    en la traza, manteniendo la disponibilidad del proceso de negocio.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request

from app.core.budget import CircuitBreaker, TokenBudget, estimar_tokens
from app.core.config import settings
from app.llm.prompts import SYSTEM_PROMPTS
from app.llm.deterministic import DeterministicEngine

log = logging.getLogger(__name__)


class LLMError(Exception):
    pass


def _extract_json(text: str) -> dict:
    """Extrae un objeto JSON de la respuesta del modelo de forma tolerante."""
    text = re.sub(r"```(?:json)?", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start, depth = None, 0
    for i, ch in enumerate(text):
        if ch == "{":
            if start is None:
                start = i
            depth += 1
        elif ch == "}" and start is not None:
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    start = None
    raise LLMError(f"El modelo no devolvio JSON valido: {text[:200]}")


def _http_json(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------------------
class BaseProvider:
    name = "base"
    available = False

    def generate(self, system: str, user: str) -> tuple[str, dict]:
        """Devuelve (texto, uso) donde uso = {"in": tokens, "out": tokens}."""
        raise NotImplementedError


class GeminiProvider(BaseProvider):
    """Google Gemini — capa gratuita generosa, sin tarjeta de credito."""
    name = "gemini"
    DEFAULT_MODEL = "gemini-2.0-flash"

    def __init__(self):
        self.key = settings.google_api_key
        self.model = settings.llm_model or self.DEFAULT_MODEL
        self.available = bool(self.key)

    def generate(self, system: str, user: str) -> tuple[str, dict]:
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
               f"{self.model}:generateContent?key={self.key}")
        body = {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1024,
                                 "responseMimeType": "application/json"},
        }
        data = _http_json(url, body, {}, settings.llm_timeout_s)
        try:
            texto = data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError) as e:
            raise LLMError(f"Respuesta inesperada de Gemini: {str(data)[:200]}") from e
        # Gemini reporta el consumo real; se prefiere al estimado por longitud.
        u = data.get("usageMetadata", {})
        uso = {"in": u.get("promptTokenCount", 0), "out": u.get("candidatesTokenCount", 0)}
        return texto, uso


class AnthropicProvider(BaseProvider):
    name = "anthropic"
    DEFAULT_MODEL = "claude-sonnet-4-6"

    def __init__(self):
        self.key = settings.anthropic_api_key
        self.model = settings.llm_model or self.DEFAULT_MODEL
        self.available = bool(self.key)

    def generate(self, system: str, user: str) -> tuple[str, dict]:
        body = {"model": self.model, "max_tokens": 1024, "system": system,
                "messages": [{"role": "user", "content": user}]}
        data = _http_json("https://api.anthropic.com/v1/messages", body,
                          {"x-api-key": self.key, "anthropic-version": "2023-06-01"},
                          settings.llm_timeout_s)
        texto = "".join(b.get("text", "") for b in data.get("content", []))
        u = data.get("usage", {})
        return texto, {"in": u.get("input_tokens", 0), "out": u.get("output_tokens", 0)}


class GroqProvider(BaseProvider):
    name = "groq"
    DEFAULT_MODEL = "llama-3.3-70b-versatile"

    def __init__(self):
        self.key = settings.groq_api_key
        self.model = settings.llm_model or self.DEFAULT_MODEL
        self.available = bool(self.key)

    def generate(self, system: str, user: str) -> tuple[str, dict]:
        body = {"model": self.model, "temperature": 0.2,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}]}
        data = _http_json("https://api.groq.com/openai/v1/chat/completions", body,
                          {"Authorization": f"Bearer {self.key}"}, settings.llm_timeout_s)
        u = data.get("usage", {})
        return (data["choices"][0]["message"]["content"],
                {"in": u.get("prompt_tokens", 0), "out": u.get("completion_tokens", 0)})


class OllamaProvider(BaseProvider):
    """Modelos locales (sin costo, sin internet). Requiere Ollama instalado."""
    name = "ollama"
    DEFAULT_MODEL = "llama3.1:8b"

    def __init__(self):
        self.model = settings.llm_model or self.DEFAULT_MODEL
        self.base = settings.ollama_base_url.rstrip("/")
        self.available = True  # se verifica en tiempo de ejecucion

    def generate(self, system: str, user: str) -> tuple[str, dict]:
        body = {"model": self.model, "stream": False, "format": "json",
                "options": {"temperature": 0.2},
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}]}
        data = _http_json(f"{self.base}/api/chat", body, {}, settings.llm_timeout_s)
        return (data["message"]["content"],
                {"in": data.get("prompt_eval_count", 0), "out": data.get("eval_count", 0)})


PROVIDERS = {p.name: p for p in (GeminiProvider, AnthropicProvider, GroqProvider, OllamaProvider)}


# ---------------------------------------------------------------------------
class LLMService:
    """Servicio de LLM con salida estructurada, presupuesto y degradacion segura.

    Tres controles operan en cada llamada:
      * Presupuesto de tokens por caso: al agotarse, se deja de consultar al
        proveedor y el caso se completa con el motor determinista.
      * Cortacircuitos: tras varios fallos consecutivos deja de intentarlo, en
        lugar de gastar tiempo y dinero en reintentos condenados a fallar.
      * Degradacion: cualquier fallo cae al motor determinista y queda trazado.
    """

    def __init__(self, provider: str | None = None):
        self.fallback = DeterministicEngine()
        self.breaker = CircuitBreaker(
            umbral_fallos=settings.circuit_breaker_umbral,
            enfriamiento_s=settings.circuit_breaker_enfriamiento_s)
        self.budget: TokenBudget | None = None
        name = (provider or settings.llm_provider or "mock").lower()
        self.provider: BaseProvider | None = None
        if name != "mock":
            cls = PROVIDERS.get(name)
            if cls is None:
                log.warning("Proveedor '%s' desconocido; se usara el motor determinista", name)
            else:
                p = cls()
                if p.available:
                    self.provider = p
                else:
                    log.warning("Proveedor '%s' sin credenciales; se usara el motor determinista", name)

    @property
    def active_provider(self) -> str:
        return self.provider.name if self.provider else "mock"

    @property
    def model_name(self) -> str:
        return getattr(self.provider, "model", "mock")

    def nuevo_presupuesto(self) -> TokenBudget:
        """Abre un presupuesto para un caso nuevo."""
        self.budget = TokenBudget(limite_tokens=settings.token_budget_limite)
        return self.budget

    # ------------------------------------------------------------------ call
    def complete(self, task: str, payload: dict, tracer=None, agent: str = "?") -> dict:
        """Ejecuta una tarea del LLM devolviendo SIEMPRE un dict valido."""
        system = SYSTEM_PROMPTS[task]
        user = json.dumps(payload, ensure_ascii=False, default=str)

        motivo_omision = None
        if self.provider is not None:
            if self.budget is not None and self.budget.agotado():
                motivo_omision = "presupuesto de tokens agotado"
            elif not self.breaker.permite_llamada():
                motivo_omision = "cortacircuitos abierto por fallos consecutivos"

        if motivo_omision and tracer:
            tracer.log(agent, "llm_skipped", {"task": task, "motivo": motivo_omision}, level="WARN")

        if self.provider is not None and not motivo_omision:
            try:
                raw, uso = self.provider.generate(system, user)
                result = _extract_json(raw)
                result = self.fallback.repair(task, result, payload)
                self.breaker.registrar_exito()
                self._contabilizar(task, system + user, raw, uso, tracer, agent)
                if tracer:
                    tracer.log(agent, "llm_call", {"provider": self.provider.name, "task": task})
                return result
            except (LLMError, urllib.error.URLError, urllib.error.HTTPError,
                    TimeoutError, KeyError, json.JSONDecodeError, OSError) as e:
                log.warning("Fallo el proveedor %s en '%s': %s", self.provider.name, task, e)
                abrio = self.breaker.registrar_fallo()
                if tracer:
                    tracer.log(agent, "llm_fallback",
                               {"provider": self.provider.name, "task": task,
                                "error": str(e)[:200]}, level="WARN")
                    if abrio:
                        tracer.log(agent, "circuit_open",
                                   {"motivo": f"{self.breaker.umbral_fallos} fallos consecutivos "
                                              f"del proveedor; se suspenden las llamadas",
                                    **self.breaker.resumen()}, level="ERROR")

        result = self.fallback.complete(task, payload)
        # El guardrail de salida se aplica SIEMPRE, venga del LLM o del motor
        # determinista: las invariantes de negocio no dependen del proveedor.
        result = self.fallback.repair(task, result, payload)
        if tracer:
            tracer.log(agent, "llm_call", {"provider": "mock", "task": task})
        return result

    # ------------------------------------------------------------ presupuesto
    def _contabilizar(self, task: str, entrada: str, salida: str, uso: dict,
                      tracer, agent: str) -> None:
        if self.budget is None:
            return
        tin = uso.get("in") or estimar_tokens(entrada)
        tout = uso.get("out") or estimar_tokens(salida)
        detalle = self.budget.registrar(self.model_name, task, tin, tout)
        if tracer:
            tracer.log(agent, "token_usage", detalle)
            if self.budget.debe_avisar():
                tracer.log("Supervisor", "budget_warning",
                           {"mensaje": "El caso supero el umbral de aviso del presupuesto "
                                       "de tokens", **self.budget.resumen()}, level="WARN")
            if self.budget.agotado():
                tracer.log("Supervisor", "budget_exhausted",
                           {"mensaje": "Presupuesto agotado: el resto del caso se resuelve "
                                       "con el motor determinista", **self.budget.resumen()},
                           level="ERROR")
