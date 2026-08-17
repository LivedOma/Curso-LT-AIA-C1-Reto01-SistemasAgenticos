"""Configuracion central del sistema (12-factor: todo por variables de entorno)."""
from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Aplicacion ---
    app_name: str = "Sistema Multi-Agente de Gestion de Reclamos"
    app_version: str = "2.0.0"
    debug: bool = False

    # --- Base de datos ---
    # Neon, contenedor Docker o Postgres local: solo cambia esta cadena.
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/reclamos"

    # --- Proveedor de LLM ---
    # Opciones: gemini | anthropic | groq | ollama | mock
    llm_provider: str = "gemini"
    llm_model: str = ""              # vacio = usa el modelo por defecto del proveedor
    google_api_key: str = ""
    anthropic_api_key: str = ""
    groq_api_key: str = ""
    ollama_base_url: str = "http://localhost:11434"
    llm_timeout_s: int = 45

    # --- Reglas de negocio (gobierno) ---
    hitl_monto_umbral: float = 1000.0     # POL-REEMBOLSO-01
    hitl_confianza_umbral: float = 0.7    # POL-LIMITES-02
    reembolso_limite_duro: float = 5000.0
    max_reintentos_validacion: int = 2

    # --- RAG ---
    rag_top_k: int = 3

    # --- Gobierno de consumo ---
    token_budget_limite: int = 40_000          # tokens maximos por caso
    circuit_breaker_umbral: int = 3            # fallos consecutivos para abrir
    circuit_breaker_enfriamiento_s: float = 30.0

    # --- Tool search ---
    tool_search_habilitado: bool = True
    tool_search_top_k: int = 3


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
