"""Conexion a la base de datos y carga de datos semilla."""
import logging
from contextlib import contextmanager

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker, Session

from app.core.config import settings
from app.db.models import Base, Customer, Order

log = logging.getLogger(__name__)


def normalize_url(url: str) -> str:
    """Acepta cadenas tal como las entregan los paneles de Neon, Azure o Heroku.

    Corrige dos incompatibilidades habituales al pegarlas directamente:
      * el prefijo `postgresql://` (o `postgres://`), que SQLAlchemy resuelve a
        psycopg2 en lugar del driver psycopg 3 que usa este proyecto;
      * el parametro `channel_binding`, que psycopg 3 no admite en la conexion.
    """
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)

    if "channel_binding" in url:
        base, _, query = url.partition("?")
        params = [q for q in query.split("&") if q and not q.startswith("channel_binding")]
        url = base + ("?" + "&".join(params) if params else "")
        log.info("Se elimino 'channel_binding' de la cadena de conexion (no soportado por psycopg 3)")
    return url


DATABASE_URL = normalize_url(settings.database_url)
engine = create_engine(DATABASE_URL, pool_pre_ping=True, echo=False)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def get_session() -> Session:
    """Dependencia de FastAPI."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope():
    """Uso fuera de FastAPI (workers, scripts)."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


SEED_CUSTOMERS = [
    ("CUST-001", "Laura Martinez", "estandar", "laura@example.com"),
    ("CUST-002", "Carlos Perez", "premium", "carlos@example.com"),
    ("CUST-003", "Ana Gomez", "estandar", "ana@example.com"),
    ("CUST-004", "Diego Ramirez", "premium", "diego@example.com"),
]

SEED_ORDERS = [
    ("PED-1001", "CUST-001", "Audifonos inalambricos", 180.0, 12),
    ("PED-2002", "CUST-002", "Laptop ultradelgada", 2500.0, 8),
    ("PED-3003", "CUST-003", "Cafetera automatica", 320.0, 75),
    ("PED-4004", "CUST-004", "Monitor curvo 34\"", 890.0, 5),
    ("PED-4005", "CUST-001", "Teclado mecanico", 145.0, 20),
    ("PED-4006", "CUST-002", "Silla ergonomica", 6200.0, 10),
]


def init_db() -> None:
    """Crea las tablas y carga datos semilla si la base esta vacia."""
    Base.metadata.create_all(engine)
    with session_scope() as db:
        if db.scalar(select(Customer).limit(1)) is None:
            db.add_all([Customer(id=i, nombre=n, segmento=s, email=e)
                        for i, n, s, e in SEED_CUSTOMERS])
            db.add_all([Order(id=i, customer_id=c, producto=p, monto=m, dias_desde_compra=d)
                        for i, c, p, m, d in SEED_ORDERS])
            log.info("Datos semilla cargados: %d clientes, %d pedidos",
                     len(SEED_CUSTOMERS), len(SEED_ORDERS))
