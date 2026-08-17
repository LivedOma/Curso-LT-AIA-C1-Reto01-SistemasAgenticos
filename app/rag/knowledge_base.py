"""RAG sobre el conocimiento corporativo.

Implementa un indice vectorial con embeddings TF-IDF y busqueda por similitud
coseno sobre fragmentos (chunks) de las politicas. Se eligio esta via en lugar
de una base vectorial externa para mantener el contenedor liviano y el arranque
inmediato; la interfaz `retrieve(query, k)` es la misma que expondria un store
vectorial (pgvector, Chroma, Pinecone), por lo que sustituirlo es cambiar esta
clase sin tocar a los agentes.

Pipeline: cargar politicas -> trocear en chunks -> vectorizar (TF-IDF con
sublinear tf e idf suavizado) -> normalizar -> similitud coseno -> top-k.
"""
from __future__ import annotations

import json
import math
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

POLICY_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "data", "policies")

STOPWORDS = {
    "de", "la", "el", "los", "las", "un", "una", "unos", "unas", "y", "o", "que",
    "en", "por", "para", "con", "del", "al", "se", "su", "sus", "es", "son", "mi",
    "me", "lo", "le", "no", "si", "ya", "muy", "mas", "pero", "como", "este",
    "esta", "estos", "estas", "ser", "hay", "han", "fue",
}


def normalize(text: str) -> list[str]:
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    return [t for t in re.findall(r"[a-z0-9]+", text) if len(t) > 2 and t not in STOPWORDS]


@dataclass
class Chunk:
    doc_id: str
    titulo: str
    parametros: dict
    texto: str
    vector: dict[str, float] = field(default_factory=dict)


class VectorIndex:
    """Indice TF-IDF con similitud coseno."""

    def __init__(self):
        self.chunks: list[Chunk] = []
        self.idf: dict[str, float] = {}

    # ------------------------------------------------------------ construccion
    def build(self, chunks: list[Chunk]) -> None:
        self.chunks = chunks
        n = len(chunks)
        df = Counter()
        tokenized = []
        for c in chunks:
            # El titulo se pondera x3: es el resumen semantico del documento y
            # evita que un chunk largo de otra politica lo desplace en el ranking.
            toks = normalize(c.titulo) * 3 + normalize(c.texto)
            tokenized.append(toks)
            df.update(set(toks))
        self.idf = {t: math.log((n + 1) / (d + 1)) + 1.0 for t, d in df.items()}
        for c, toks in zip(chunks, tokenized):
            c.vector = self._vectorize(toks)

    def _vectorize(self, tokens: list[str]) -> dict[str, float]:
        tf = Counter(tokens)
        vec = {t: (1 + math.log(f)) * self.idf.get(t, 1.0) for t, f in tf.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in vec.items()}

    # ---------------------------------------------------------------- consulta
    def search(self, query: str, k: int = 3) -> list[tuple[float, Chunk]]:
        qv = self._vectorize(normalize(query))
        scored = []
        for c in self.chunks:
            # coseno: ambos vectores ya estan normalizados
            score = sum(w * c.vector.get(t, 0.0) for t, w in qv.items())
            if score > 0:
                scored.append((score, c))
        scored.sort(key=lambda x: -x[0])
        return scored[:k]


class KnowledgeBase:
    """Base de conocimiento corporativa: carga, trocea e indexa las politicas."""

    def __init__(self, policy_dir: str = POLICY_DIR):
        self.policy_dir = policy_dir
        self.index = VectorIndex()
        self.documents: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        chunks: list[Chunk] = []
        for fname in sorted(os.listdir(self.policy_dir)):
            if not fname.endswith(".md"):
                continue
            with open(os.path.join(self.policy_dir, fname), encoding="utf-8") as f:
                raw = f.read()
            meta_match = re.search(r"<!--(.*?)-->", raw, re.S)
            meta = json.loads(meta_match.group(1)) if meta_match else {}
            body = re.sub(r"<!--.*?-->", "", raw, flags=re.S).strip()
            doc_id = meta.get("id", fname)
            self.documents[doc_id] = {"id": doc_id, "titulo": meta.get("titulo", fname),
                                      "parametros": meta.get("parametros", {}), "texto": body}
            for parrafo in self._chunk(body):
                chunks.append(Chunk(doc_id=doc_id, titulo=meta.get("titulo", fname),
                                    parametros=meta.get("parametros", {}), texto=parrafo))
        self.index.build(chunks)

    @staticmethod
    def _chunk(text: str, max_chars: int = 420) -> list[str]:
        """Trocea por parrafos, agrupando los cortos para dar contexto suficiente."""
        parrafos = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        out, buf = [], ""
        for p in parrafos:
            if len(buf) + len(p) <= max_chars:
                buf = f"{buf}\n{p}".strip()
            else:
                if buf:
                    out.append(buf)
                buf = p
        if buf:
            out.append(buf)
        return out

    # ---------------------------------------------------------------- retrieve
    # Politicas que SIEMPRE deben estar en contexto: definen los topes duros del
    # agente. Sin ellas el modelo podria decidir sin conocer sus propios limites.
    ALWAYS_INCLUDE = ("POL-LIMITES-02",)

    def retrieve(self, query: str, k: int = 3) -> list[dict]:
        """Devuelve los fragmentos mas relevantes, deduplicados por documento."""
        results, vistos = [], set()
        for score, c in self.index.search(query, k=k * 3):
            if c.doc_id in vistos:
                continue
            vistos.add(c.doc_id)
            results.append({"id": c.doc_id, "titulo": c.titulo, "score": round(float(score), 4),
                            "parametros": c.parametros, "extracto": c.texto})
            if len(results) >= k:
                break
        for doc_id in self.ALWAYS_INCLUDE:
            if doc_id not in vistos and (d := self.documents.get(doc_id)):
                results.append({"id": d["id"], "titulo": d["titulo"], "score": 0.0,
                                "parametros": d["parametros"], "extracto": d["texto"][:420],
                                "motivo": "politica de limites siempre incluida"})
        return results

    def get(self, doc_id: str) -> dict | None:
        return self.documents.get(doc_id)

    def list_documents(self) -> list[dict]:
        return [{"id": d["id"], "titulo": d["titulo"], "parametros": d["parametros"]}
                for d in self.documents.values()]


_kb: KnowledgeBase | None = None


def get_knowledge_base() -> KnowledgeBase:
    global _kb
    if _kb is None:
        _kb = KnowledgeBase()
    return _kb
