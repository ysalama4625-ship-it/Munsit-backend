import os
import uuid
from typing import List, Optional, Tuple
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from pypdf import PdfReader
import docx
from google import genai
from google.genai import types
from dotenv import load_dotenv

from app.routers.auth import get_current_user
from app.routers.storage import LectureMaterial, UPLOAD_DIR, get_db
from app.routers.rag import LectureChunk, EMBEDDING_DIM

load_dotenv()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

router = APIRouter(prefix="/api/v1/ai", tags=["AI Pipeline & RAG Chat"])


# ==========================================
# 1. استخراج النصوص مع رقم الصفحة وتقسيمها
# ==========================================

def extract_pages_from_file(file_path: str) -> List[Tuple[Optional[int], str]]:
    """يرجع قائمة من (رقم_الصفحة, النص) للحفاظ على أرقام الصفحات في الـ PDF"""
    _, ext = os.path.splitext(file_path.lower())
    pages: List[Tuple[Optional[int], str]] = []

    if ext == ".pdf":
        reader = PdfReader(file_path)
        for page_idx, page in enumerate(reader.pages, start=1):
            extracted = page.extract_text()
            if extracted and extracted.strip():
                pages.append((page_idx, extracted.strip()))
    elif ext == ".docx":
        doc = docx.Document(file_path)
        full_text = "\n".join([para.text for para in doc.paragraphs if para.text.strip()])
        if full_text.strip():
            pages.append((None, full_text.strip()))
    elif ext == ".txt":
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read().strip()
            if content:
                pages.append((None, content))
    else:
        raise HTTPException(status_code=400, detail=f"Text extraction not yet supported for {ext}")

    return pages


def chunk_pages(
    pages: List[Tuple[Optional[int], str]],
    chunk_size: int = 800,
    overlap: int = 150
) -> List[dict]:
    """يقطع النص إلى مقاطع مع الاحتفاظ برقم الصفحة لكل مقطع"""
    structured_chunks = []
    step = max(1, chunk_size - overlap)
    chunk_counter = 0

    for page_num, text in pages:
        words = text.split()
        if not words:
            continue
        for i in range(0, len(words), step):
            chunk_str = " ".join(words[i:i + chunk_size])
            structured_chunks.append({
                "chunk_index": chunk_counter,
                "page_number": page_num,
                "content": chunk_str
            })
            chunk_counter += 1

    return structured_chunks


def get_embeddings_batch(texts: List[str], batch_size: int = 50) -> List[List[float]]:
    """استخراج الـ Embeddings على دفعات (Batches) لتسريع الفهرسة"""
    if not client:
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY is missing in .env")

    all_embeddings: List[List[float]] = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        response = client.models.embed_content(
            model="text-embedding-004",
            contents=batch,
            config=types.EmbedContentConfig(output_dimensionality=EMBEDDING_DIM)
        )
        all_embeddings.extend([emb.values for emb in response.embeddings])

    return all_embeddings


# ==========================================
# 2. Pydantic Schemas
# ==========================================

class AskRequest(BaseModel):
    lecture_id: uuid.UUID
    question: str
    top_k: int = 4

class SourceSnippet(BaseModel):
    chunk_index: int
    source_type: str
    page_number: Optional[int] = None
    timestamp_start: Optional[str] = None
    content: str
    similarity: float

class AskResponse(BaseModel):
    answer: str
    sources: List[SourceSnippet]


# ==========================================
# 3. API Endpoints (/api/v1/ai)
# ==========================================

@router.post("/materials/{material_id}/process", status_code=status.HTTP_200_OK)
def process_and_index_material(
    material_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    material = db.query(LectureMaterial).filter(LectureMaterial.id == material_id).first()
    if not material:
        raise HTTPException(status_code=404, detail="Material not found")

    if material.file_type != "document":
        raise HTTPException(status_code=400, detail="Only document files can be processed here")

    file_path = os.path.join(UPLOAD_DIR, material.stored_filename)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File not found on server")

    try:
        material.processing_status = "processing"
        db.commit()

        pages = extract_pages_from_file(file_path)
        if not pages:
            raise HTTPException(status_code=400, detail="No readable text found in document")

        structured_chunks = chunk_pages(pages)
        texts_only = [item["content"] for item in structured_chunks]
        vectors = get_embeddings_batch(texts_only)

        db.query(LectureChunk).filter(LectureChunk.material_id == material.id).delete()

        new_chunks = []
        for item, vec in zip(structured_chunks, vectors):
            new_chunks.append(
                LectureChunk(
                    lecture_id=material.lecture_id,
                    material_id=material.id,
                    chunk_index=item["chunk_index"],
                    page_number=item["page_number"],
                    content=item["content"],
                    source_type="document",
                    embedding=vec
                )
            )

        db.add_all(new_chunks)
        material.processing_status = "indexed"
        db.commit()

        return {
            "status": "indexed",
            "material_id": str(material.id),
            "chunks_created": len(new_chunks)
        }

    except Exception as e:
        material.processing_status = "failed"
        db.commit()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/ask", response_model=AskResponse)
def ask_lecture(
    payload: AskRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not client:
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY is missing in .env")

    query_vec = get_embeddings_batch([payload.question])[0]

    distance_expr = LectureChunk.embedding.cosine_distance(query_vec)
    results = (
        db.query(LectureChunk, (1 - distance_expr).label("similarity"))
        .filter(LectureChunk.lecture_id == payload.lecture_id)
        .order_by(distance_expr)
        .limit(payload.top_k)
        .all()
    )

    if not results:
        raise HTTPException(status_code=404, detail="لا يوجد محتوى مفهرس لهذه المحاضرة بعد.")

    context_blocks = []
    sources = []
    for chunk, sim in results:
        ref_label = f"مقطع {chunk.chunk_index}"
        if chunk.page_number:
            ref_label += f" - صفحة {chunk.page_number}"
        elif chunk.timestamp_start:
            ref_label += f" - توقيت {chunk.timestamp_start}"

        context_blocks.append(f"[{ref_label}]: {chunk.content}")
        sources.append(
            SourceSnippet(
                chunk_index=chunk.chunk_index,
                source_type=chunk.source_type,
                page_number=chunk.page_number,
                timestamp_start=chunk.timestamp_start,
                content=chunk.content[:200] + "...",
                similarity=round(float(sim), 4)
            )
        )

    context_text = "\n\n".join(context_blocks)
    system_prompt = (
        "أنت مساعد أكاديمي ذكي في منصة 'منصت' (Munsit). "
        "أجب عن سؤال الطالب بدقة ووضوح بالاعتماد فقط على مقتطفات المحاضرة المرفقة أدناه، "
        "مع الإشارة إلى رقم الصفحة أو التوقيت عند الاقتباس إن وُجد. "
        "إذا لم تكن الإجابة موجودة في المقتطفات، قل بوضوح إن هذه المعلومة غير مذكورة في محتوى المحاضرة ولا تخترع معلومات."
    )

    user_prompt = f"مقتطفات المحاضرة:\n{context_text}\n\nسؤال الطالب:\n{payload.question}"

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.2
        )
    )

    return AskResponse(answer=response.text, sources=sources)