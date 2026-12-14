"""Vector store backed by Postgres pgvector (Supabase-compatible).

Replaces ChromaDB so the whole system runs on serverless (Vercel) with a
single external Postgres. Same interface as the old ChromaDB wrapper:
  add_documents([{id, text, embedding, metadata}])
  search(query_embedding, top_k) -> [{id, text, metadata, distance}]
  delete_by_metadata(source_id) / delete_document(doc_id) / count()
"""
import json
import logging
from datetime import datetime, timezone

from sqlalchemy import create_engine, text as sql_text

from config import config

logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


def _normalized_url() -> str:
    url = config.DATABASE_URL
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def _connect_args() -> dict:
    if "sqlite" in config.DATABASE_URL:
        return {"check_same_thread": False}
    args = {}
    if "sslmode=" not in config.DATABASE_URL:
        args["sslmode"] = "require"
    args["connect_timeout"] = 15
    return args


class VectorStore:
    """knowledge_chunks table with a pgvector(1536) embedding column."""

    DIMS = 1536  # text-embedding-3-small

    def __init__(self):
        self.engine = create_engine(
            _normalized_url(),
            connect_args=_connect_args(),
            pool_pre_ping=True,
        )
        self._ensure_table()

    def _ensure_table(self):
        try:
            with self.engine.begin() as conn:
                if "sqlite" in config.DATABASE_URL:
                    # Local dev without Postgres: fallback table without vector column.
                    conn.execute(sql_text("""
                        CREATE TABLE IF NOT EXISTS knowledge_chunks (
                            id TEXT PRIMARY KEY,
                            document_id TEXT,
                            source_id TEXT,
                            title TEXT,
                            category TEXT,
                            chunk_index INTEGER DEFAULT 0,
                            source TEXT,
                            version INTEGER DEFAULT 1,
                            content TEXT NOT NULL,
                            embedding_json TEXT,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """))
                    conn.execute(sql_text(
                        "CREATE INDEX IF NOT EXISTS idx_kc_source ON knowledge_chunks (source_id)"
                    ))
                else:
                    conn.execute(sql_text("CREATE EXTENSION IF NOT EXISTS vector"))
                    conn.execute(sql_text(f"""
                        CREATE TABLE IF NOT EXISTS knowledge_chunks (
                            id TEXT PRIMARY KEY,
                            document_id TEXT,
                            source_id TEXT,
                            title TEXT,
                            category TEXT,
                            chunk_index INTEGER DEFAULT 0,
                            source TEXT,
                            version INTEGER DEFAULT 1,
                            content TEXT NOT NULL,
                            embedding vector({self.DIMS}),
                            created_at TIMESTAMPTZ DEFAULT now()
                        )
                    """))
                    conn.execute(sql_text(
                        "CREATE INDEX IF NOT EXISTS idx_kc_source ON knowledge_chunks (source_id)"
                    ))
        except Exception as e:
            print(f"[VectorStore] Init warning: {e}")

    # ---------- write ----------

    def add_documents(self, documents: list[dict]):
        if not documents:
            return
        is_sqlite = "sqlite" in config.DATABASE_URL
        with self.engine.begin() as conn:
            for d in documents:
                meta = d.get("metadata", {}) or {}
                emb = d.get("embedding")
                if is_sqlite:
                    conn.execute(sql_text("""
                        INSERT INTO knowledge_chunks
                            (id, document_id, source_id, title, category, chunk_index, source, version, content, embedding_json)
                        VALUES (:id, :document_id, :source_id, :title, :category, :chunk_index, :source, :version, :content, :embedding_json)
                        ON CONFLICT (id) DO UPDATE SET content = EXCLUDED.content,
                            embedding_json = EXCLUDED.embedding_json
                    """), {
                        "id": d["id"],
                        "document_id": meta.get("source_id"),
                        "source_id": meta.get("source_id"),
                        "title": meta.get("title", ""),
                        "category": meta.get("category", ""),
                        "chunk_index": int(meta.get("chunk_index", 0) or 0),
                        "source": meta.get("source", ""),
                        "version": int(meta.get("version", 1) or 1),
                        "content": d["text"],
                        "embedding_json": json.dumps(emb) if emb else None,
                    })
                else:
                    # pgvector accepts a text literal '[1,2,3]' for vector columns.
                    emb_lit = "[" + ",".join(f"{x:.7g}" for x in emb) + "]" if emb else None
                    conn.execute(sql_text("""
                        INSERT INTO knowledge_chunks
                            (id, document_id, source_id, title, category, chunk_index, source, version, content, embedding)
                        VALUES (:id, :document_id, :source_id, :title, :category, :chunk_index, :source, :version, :content, CAST(:embedding AS vector))
                        ON CONFLICT (id) DO UPDATE SET content = EXCLUDED.content,
                            embedding = EXCLUDED.embedding
                    """), {
                        "id": d["id"],
                        "document_id": meta.get("source_id"),
                        "source_id": meta.get("source_id"),
                        "title": meta.get("title", ""),
                        "category": meta.get("category", ""),
                        "chunk_index": int(meta.get("chunk_index", 0) or 0),
                        "source": meta.get("source", ""),
                        "version": int(meta.get("version", 1) or 1),
                        "content": d["text"],
                        "embedding": emb_lit,
                    })

    # ---------- read ----------

    def search(self, query_embedding: list[float], top_k: int = None) -> list[dict]:
        if top_k is None:
            top_k = config.RAG_TOP_K
        is_sqlite = "sqlite" in config.DATABASE_URL
        results = []
        with self.engine.connect() as conn:
            if is_sqlite:
                rows = conn.execute(sql_text(
                    "SELECT id, content, embedding_json, source_id, title, category, chunk_index, source, version "
                    "FROM knowledge_chunks"
                )).all()
                import math
                q = query_embedding
                qn = math.sqrt(sum(x * x for x in q)) or 1.0
                scored = []
                for r in rows:
                    try:
                        v = json.loads(r[2] or "[]")
                    except Exception:
                        continue
                    if not v:
                        continue
                    dot = sum(a * b for a, b in zip(q, v))
                    vn = math.sqrt(sum(x * x for x in v)) or 1.0
                    cosine = dot / (qn * vn)
                    scored.append((1.0 - cosine, r))
                scored.sort(key=lambda t: t[0])
                for distance, r in scored[:top_k]:
                    results.append({
                        "id": r[0], "text": r[1], "distance": distance,
                        "metadata": {"source_id": r[3], "title": r[4], "category": r[5],
                                     "chunk_index": r[6], "source": r[7], "version": r[8]},
                    })
            else:
                emb_lit = "[" + ",".join(f"{x:.7g}" for x in query_embedding) + "]"
                rows = conn.execute(sql_text("""
                    SELECT id, content, 1 - (embedding <=> CAST(:q AS vector)) AS similarity,
                           source_id, title, category, chunk_index, source, version
                    FROM knowledge_chunks
                    ORDER BY embedding <=> CAST(:q AS vector)
                    LIMIT :k
                """), {"q": emb_lit, "k": top_k}).all()
                for r in rows:
                    results.append({
                        "id": r[0], "text": r[1], "distance": 1.0 - float(r[2]),
                        "metadata": {"source_id": r[3], "title": r[4], "category": r[5],
                                     "chunk_index": r[6], "source": r[7], "version": r[8]},
                    })
        return results

    # ---------- delete ----------

    def delete_document(self, doc_id: str):
        self.delete_by_metadata(doc_id)

    def delete_by_metadata(self, source_id: str):
        try:
            with self.engine.begin() as conn:
                conn.execute(sql_text(
                    "DELETE FROM knowledge_chunks WHERE source_id = :sid"
                ), {"sid": source_id})
        except Exception as e:
            print(f"[VectorStore] Delete warning: {e}")

    def count(self) -> int:
        try:
            with self.engine.connect() as conn:
                return int(conn.execute(sql_text("SELECT count(*) FROM knowledge_chunks")).scalar() or 0)
        except Exception:
            return 0


vector_store = VectorStore()
