import os
import uuid
from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import Column, String, Integer, DateTime, Text, create_engine, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from pgvector.sqlalchemy import Vector
from dotenv import load_dotenv

from app.routers.auth import get_current_user

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL")

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

EMBEDDING_DIM = 768  # متوافق مع text-embedding-004 ونماذج Multilingual

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ==========================================
# 1. تفعيل pgvector في Neon وبناء الجدول والفهرس
# ==========================================

with engine.begin() as conn:
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))

class LectureChunk(Base):
    __tablename__ = "lecture_chunks"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    lecture_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    material_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    chunk_index = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    source_type = Column(String(50), default="document")  # "document" | "transcript"
    page_number = Column(Integer, nullable=True)          # لملفات الـ PDF والمستندات
    timestamp_start = Column(String(50), nullable=True)   # للصوتيات مثلاً "04:15"
    embedding = Column(Vector(EMBEDDING_DIM), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

Base.metadata.create_all(bind=engine)

# إضافة عمود page_number وفهرس HNSW تلقائياً إذا كان الجدول موجوداً مسبقاً
with engine.begin() as conn:
    conn.execute(text("ALTER TABLE lecture_chunks ADD COLUMN IF NOT EXISTS page_number INTEGER"))
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_lecture_chunks_embedding_hnsw
        ON lecture_chunks USING hnsw (embedding vector_cosine_ops)
    """))


# ==========================================
# 2. Pydantic Schemas
# ==========================================

class ChunkCreate(BaseModel):
    lecture_id: uuid.UUID
    material_id: Optional[uuid.UUID] = None
    chunk_index: int
    content: str
    source_type: Optional[str] = "document"
    page_number: Optional[int] = None
    timestamp_start: Optional[str] = None
    embedding: List[float]

class ChunkResponse(BaseModel):
    id: uuid.UUID
    lecture_id: uuid.UUID
    chunk_index: int
    content: str
    source_type: str
    page_number: Optional[int]
    timestamp_start: Optional[str]

    class Config:
        from_attributes = True

class VectorSearchRequest(BaseModel):
    lecture_id: Optional[uuid.UUID] = None
    query_embedding: List[float]
    top_k: int = 5

class VectorSearchResult(BaseModel):
    id: uuid.UUID
    lecture_id: uuid.UUID
    content: str
    source_type: str
    page_number: Optional[int]
    timestamp_start: Optional[str]
    similarity_score: float


# ==========================================
# 3. API Endpoints (/api/v1/rag)
# ==========================================

router = APIRouter(prefix="/api/v1/rag", tags=["RAG Vector Store"])

@router.post("/chunks", response_model=ChunkResponse, status_code=status.HTTP_201_CREATED)
def store_chunk(
    payload: ChunkCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if len(payload.embedding) != EMBEDDING_DIM:
        raise HTTPException(
            status_code=400,
            detail=f"Embedding dimension mismatch. Expected {EMBEDDING_DIM}, got {len(payload.embedding)}"
        )
    chunk = LectureChunk(**payload.model_dump())
    db.add(chunk)
    db.commit()
    db.refresh(chunk)
    return chunk

@router.post("/chunks/bulk", status_code=status.HTTP_201_CREATED)
def store_chunks_bulk(
    chunks: List[ChunkCreate],
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    db_chunks = []
    for item in chunks:
        if len(item.embedding) != EMBEDDING_DIM:
            raise HTTPException(
                status_code=400,
                detail=f"Chunk {item.chunk_index} embedding must be {EMBEDDING_DIM} dimensions"
            )
        db_chunks.append(LectureChunk(**item.model_dump()))
    db.add_all(db_chunks)
    db.commit()
    return {"inserted_count": len(db_chunks)}

@router.post("/search", response_model=List[VectorSearchResult])
def semantic_search(
    payload: VectorSearchRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if len(payload.query_embedding) != EMBEDDING_DIM:
        raise HTTPException(
            status_code=400,
            detail=f"Query embedding must be {EMBEDDING_DIM} dimensions"
        )

    distance_expr = LectureChunk.embedding.cosine_distance(payload.query_embedding)
    query = db.query(LectureChunk, (1 - distance_expr).label("similarity"))

    if payload.lecture_id:
        query = query.filter(LectureChunk.lecture_id == payload.lecture_id)

    results = query.order_by(distance_expr).limit(payload.top_k).all()

    return [
        VectorSearchResult(
            id=chunk.id,
            lecture_id=chunk.lecture_id,
            content=chunk.content,
            source_type=chunk.source_type,
            page_number=chunk.page_number,
            timestamp_start=chunk.timestamp_start,
            similarity_score=round(float(sim), 4)
        )
        for chunk, sim in results
    ]