"""Punto de entrada de la aplicacion FastAPI."""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router
from app.core.config import settings
from app.db.session import init_db
from app.llm.service import LLMService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
log = logging.getLogger("app")

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Iniciando %s v%s", settings.app_name, settings.app_version)
    init_db()
    log.info("Proveedor de LLM activo: %s", LLMService().active_provider)
    yield
    log.info("Aplicacion detenida")


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "Sistema multi-agente de IA agentica para la gestion end-to-end de reclamos.\n\n"
        "**Arquitectura**: topologia Hub-and-Spoke sobre un grafo LangGraph con seis agentes "
        "especializados (recepcion, conocimiento, resolucion, validacion, ejecucion y "
        "comunicacion), mas un evaluador de calidad.\n\n"
        "**Capacidades**: RAG sobre politicas corporativas, memoria de largo plazo, "
        "razonamiento ReAct, herramientas con validacion estricta y control de acceso por "
        "identidad, aprobacion humana con ejecucion duradera y trazabilidad completa."),
    lifespan=lifespan,
    docs_url="/docs", redoc_url="/redoc")

app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"])

app.include_router(router, prefix="/api")

if os.path.isdir(os.path.join(WEB_DIR, "static")):
    app.mount("/static", StaticFiles(directory=os.path.join(WEB_DIR, "static")), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(os.path.join(WEB_DIR, "index.html"))
