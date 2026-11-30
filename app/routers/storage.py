import os
import uuid
import shutil
from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import Column, String, Integer, DateTime, ForeignKey, create_engine
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from dotenv import load_dotenv

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL")

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

UPLOAD_DIR = "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".pptx", ".txt", ".mp3", ".wav", ".m4a", ".ogg"}

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ==========================================
# 1. SQLAlchemy Model (Lecture Materials)
# ==========================================

class LectureMaterial(Base):
    __tablename__ = "lecture_materials"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    lecture_id = Column(UUID(as_uuid=True), nullable=False, index=True)  # يربط مع lectures.id
    original_filename = Column(String(255), nullable=False)
    stored_filename = Column(String(255), nullable=False, unique=True)
    file_type = Column(String(50), nullable=False)  # "document" | "audio"
    mime_type = Column(String(100), nullable=True)
    file_size_bytes = Column(Integer, nullable=False)
    storage_url = Column(String(500), nullable=False)
    processing_status = Column(String(50), default="uploaded")  # uploaded -> processing -> indexed
    created_at = Column(DateTime, default=datetime.utcnow)


# إنشاء الجدول تلقائياً في قاعدة بيانات Neon
Base.metadata.create_all(bind=engine)


# ==========================================
# 2. Pydantic Schemas
# ==========================================

class MaterialResponse(BaseModel):
    id: uuid.UUID
    lecture_id: uuid.UUID
    original_filename: str
    file_type: str
    file_size_bytes: int
    storage_url: str
    processing_status: str
    created_at: datetime

    class Config:
        from_attributes = True


# ==========================================
# 3. API Endpoints (/api/v1/storage)
# ==========================================

router = APIRouter(prefix="/api/v1/storage", tags=["Object Storage & Materials"])

@router.post("/upload", response_model=MaterialResponse, status_code=status.HTTP_201_CREATED)
async def upload_lecture_material(
    lecture_id: uuid.UUID = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    # 1. التحقق من امتداد الملف
    _, ext = os.path.splitext(file.filename.lower())
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format '{ext}'. Allowed: {', '.join(ALLOWED_EXTENSIONS)}"
        )

    # 2. تحديد نوع الملف (صوت أم مستند)
    audio_exts = {".mp3", ".wav", ".m4a", ".ogg"}
    file_category = "audio" if ext in audio_exts else "document"

    # 3. توليد اسم آمن وفريد للملف وحفظه
    material_id = uuid.uuid4()
    stored_name = f"{material_id}{ext}"
    file_path = os.path.join(UPLOAD_DIR, stored_name)

    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    file_size = os.path.getsize(file_path)
    storage_url = f"/api/v1/storage/download/{material_id}"

    # 4. حفظ البيانات في Neon DB
    material = LectureMaterial(
        id=material_id,
        lecture_id=lecture_id,
        original_filename=file.filename,
        stored_filename=stored_name,
        file_type=file_category,
        mime_type=file.content_type,
        file_size_bytes=file_size,
        storage_url=storage_url,
        processing_status="uploaded"
    )
    db.add(material)
    db.commit()
    db.refresh(material)

    return material


@router.get("/lectures/{lecture_id}/materials", response_model=List[MaterialResponse])
def list_lecture_materials(lecture_id: uuid.UUID, db: Session = Depends(get_db)):
    return db.query(LectureMaterial).filter(LectureMaterial.lecture_id == lecture_id).all()


@router.get("/download/{material_id}")
def download_material(material_id: uuid.UUID, db: Session = Depends(get_db)):
    material = db.query(LectureMaterial).filter(LectureMaterial.id == material_id).first()
    if not material:
        raise HTTPException(status_code=404, detail="Material not found")

    file_path = os.path.join(UPLOAD_DIR, material.stored_filename)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File missing from storage")

    return FileResponse(
        path=file_path,
        filename=material.original_filename,
        media_type=material.mime_type or "application/octet-stream"
    )


@router.delete("/materials/{material_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_material(material_id: uuid.UUID, db: Session = Depends(get_db)):
    material = db.query(LectureMaterial).filter(LectureMaterial.id == material_id).first()
    if not material:
        raise HTTPException(status_code=404, detail="Material not found")

    file_path = os.path.join(UPLOAD_DIR, material.stored_filename)
    if os.path.exists(file_path):
        os.remove(file_path)

    db.delete(material)
    db.commit()
    return None