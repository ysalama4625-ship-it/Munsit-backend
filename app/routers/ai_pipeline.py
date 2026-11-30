import os
import uuid
from typing import List
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from pypdf import PdfReader
import docx
from google import genai
from google.genai import types
from dotenv import load_dotenv

from app.routers.storage import LectureMaterial, UPLOAD_DIR, get_db
from app.routers.rag import LectureChunk, EMBEDDING_DIM

load_dotenv()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

router = APIRouter(prefix="/api/v1/ai", tags=["AI Pipeline & RAG Chat"])


# ==========================================
# 1. استخراج النصوص وتقسيمها (Chunking)
# ==========================================

def extract_text_from_file(file_path: str) -> str:
    _, ext = os.path.splitext(file_path.lower())
    text_content = ""

    if ext == ".pdf":
        reader = PdfReader(file_path)
        for page in reader.pages:
            extracted = page.extract_text()
            if extracted:
                text_content += extracted + "\n"
    elif ext == ".docx":
        doc = docx.Document(file_path)
        text_content = "\n".join([para.text for para in doc.paragraphs if para.text.strip()])
    elif ext == ".txt":
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            text_content = f.read()
    else:
        raise HTTPException(status_code=400, detail=f"Text extraction not yet supported for {ext}")

    return text_content.strip()


def chunk_text(text: str, chunk_size: int = 800, overlap: int = 150) -> List[str]:
    words = text.split()
    if not words:
        return []
    chunks = []
    step = max(1, chunk_size - overlap)
    for i in range(0, len(words), step):
        chunk = " ".join(words[i:i + chunk_size])
        chunks.append(chunk)
    return chunks


def get_embedding(text: str) -> List[float]:
    if not client:
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY is missing in .env")
    response = client.models.embed_content(
        model="text-embedding-004",
        contents=text,
        config=types.EmbedContentConfig(output_dimensionality=EMBEDDING_DIM)
    )
    return response.embeddings[0].values


# ==========================================
# 2. Pydantic Schemas
# ==========================================

class AskRequest(BaseModel):
    lecture_id: uuid.UUID
    question: str
    top_k: int = 4

class SourceSnippet(BaseModel):
    chunk_index: int
    content: str
    similarity: float

class AskResponse(BaseModel):
    answer: str
    sources: List[SourceSnippet]


# ==========================================
# 3. API Endpoints (/api/v1/ai)
# ==========================================

@router.post("/materials/{material_id}/process", status_code=status.HTTP_200_OK)
def process_and_index_material(material_id: uuid.UUID, db: Session = Depends(get_db)):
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

        raw_text = extract_text_from_file(file_path)
        if not raw_text:
            raise HTTPException(status_code=400, detail="No readable text found in document")

        text_chunks = chunk_text(raw_text)
        db.query(LectureChunk).filter(LectureChunk.material_id == material.id).delete()

        new_chunks = []
        for idx, chunk_str in enumerate(text_chunks):
            vec = get_embedding(chunk_str)
            new_chunks.append(
                LectureChunk(
                    lecture_id=material.lecture_id,
                    material_id=material.id,
                    chunk_index=idx,
                    content=chunk_str,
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
def ask_lecture(payload: AskRequest, db: Session = Depends(get_db)):
    if not client:
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY is missing in .env")

    query_vec = get_embedding(payload.question)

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
        context_blocks.append(f"[مقطع {chunk.chunk_index}]: {chunk.content}")
        sources.append(
            SourceSnippet(
                chunk_index=chunk.chunk_index,
                content=chunk.content[:200] + "...",
                similarity=round(float(sim), 4)
            )
        )

    context_text = "\n\n".join(context_blocks)
    system_prompt = (
        "أنت مساعد أكاديمي ذكي في منصة 'منصت' (Munsit). "
        "أجب عن سؤال الطالب بدقة ووضوح بالاعتماد فقط على مقتطفات المحاضرة المرفقة أدناه. "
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