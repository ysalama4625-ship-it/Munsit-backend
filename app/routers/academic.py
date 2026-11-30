import uuid
from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import Column, String, Integer, DateTime, ForeignKey, Text, create_engine
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import declarative_base, sessionmaker, Session, relationship
import os
from dotenv import load_dotenv

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL")

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ==========================================
# 1. SQLAlchemy Models (UUID-based)
# ==========================================

class Faculty(Base):
    __tablename__ = "faculties"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(255), nullable=False, unique=True)
    code = Column(String(50), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    levels = relationship("AcademicLevel", back_populates="faculty", cascade="all, delete-orphan")


class AcademicLevel(Base):
    __tablename__ = "academic_levels"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    faculty_id = Column(UUID(as_uuid=True), ForeignKey("faculties.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(100), nullable=False)  # e.g., "Level 1", "الفرقة الأولى"
    order_index = Column(Integer, default=1)
    created_at = Column(DateTime, default=datetime.utcnow)

    faculty = relationship("Faculty", back_populates="levels")
    departments = relationship("Department", back_populates="level", cascade="all, delete-orphan")


class Department(Base):
    __tablename__ = "departments"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    level_id = Column(UUID(as_uuid=True), ForeignKey("academic_levels.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)  # e.g., "Computer Science", "General"
    created_at = Column(DateTime, default=datetime.utcnow)

    level = relationship("AcademicLevel", back_populates="departments")
    courses = relationship("Course", back_populates="department", cascade="all, delete-orphan")


class Course(Base):
    __tablename__ = "courses"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    department_id = Column(UUID(as_uuid=True), ForeignKey("departments.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(255), nullable=False)
    course_code = Column(String(50), nullable=True)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    department = relationship("Department", back_populates="courses")
    lectures = relationship("Lecture", back_populates="course", cascade="all, delete-orphan")


class Lecture(Base):
    __tablename__ = "lectures"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    course_id = Column(UUID(as_uuid=True), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(255), nullable=False)
    lecture_number = Column(Integer, default=1)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    course = relationship("Course", back_populates="lectures")


# إنشاء الجداول تلقائياً في قاعدة بيانات Neon
Base.metadata.create_all(bind=engine)


# ==========================================
# 2. Pydantic Schemas (API Contract)
# ==========================================

class FacultyCreate(BaseModel):
    name: str
    code: Optional[str] = None

class FacultyResponse(BaseModel):
    id: uuid.UUID
    name: str
    code: Optional[str]
    class Config:
        from_attributes = True


class LevelCreate(BaseModel):
    faculty_id: uuid.UUID
    name: str
    order_index: Optional[int] = 1

class LevelResponse(BaseModel):
    id: uuid.UUID
    faculty_id: uuid.UUID
    name: str
    order_index: int
    class Config:
        from_attributes = True


class DepartmentCreate(BaseModel):
    level_id: uuid.UUID
    name: str

class DepartmentResponse(BaseModel):
    id: uuid.UUID
    level_id: uuid.UUID
    name: str
    class Config:
        from_attributes = True


class CourseCreate(BaseModel):
    department_id: uuid.UUID
    title: str
    course_code: Optional[str] = None
    description: Optional[str] = None

class CourseResponse(BaseModel):
    id: uuid.UUID
    department_id: uuid.UUID
    title: str
    course_code: Optional[str]
    description: Optional[str]
    class Config:
        from_attributes = True


class LectureCreate(BaseModel):
    course_id: uuid.UUID
    title: str
    lecture_number: Optional[int] = 1
    notes: Optional[str] = None

class LectureResponse(BaseModel):
    id: uuid.UUID
    course_id: uuid.UUID
    title: str
    lecture_number: int
    notes: Optional[str]
    created_at: datetime
    class Config:
        from_attributes = True


# ==========================================
# 3. API Endpoints (/api/v1/academic)
# ==========================================

router = APIRouter(prefix="/api/v1/academic", tags=["Academic Structure"])

# --- Faculties ---
@router.post("/faculties", response_model=FacultyResponse, status_code=status.HTTP_201_CREATED)
def create_faculty(payload: FacultyCreate, db: Session = Depends(get_db)):
    existing = db.query(Faculty).filter(Faculty.name == payload.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="Faculty already exists")
    faculty = Faculty(**payload.model_dump())
    db.add(faculty)
    db.commit()
    db.refresh(faculty)
    return faculty

@router.get("/faculties", response_model=List[FacultyResponse])
def list_faculties(db: Session = Depends(get_db)):
    return db.query(Faculty).all()


# --- Academic Levels ---
@router.post("/levels", response_model=LevelResponse, status_code=status.HTTP_201_CREATED)
def create_level(payload: LevelCreate, db: Session = Depends(get_db)):
    if not db.query(Faculty).filter(Faculty.id == payload.faculty_id).first():
        raise HTTPException(status_code=404, detail="Faculty not found")
    level = AcademicLevel(**payload.model_dump())
    db.add(level)
    db.commit()
    db.refresh(level)
    return level

@router.get("/faculties/{faculty_id}/levels", response_model=List[LevelResponse])
def list_levels_by_faculty(faculty_id: uuid.UUID, db: Session = Depends(get_db)):
    return db.query(AcademicLevel).filter(AcademicLevel.faculty_id == faculty_id).order_by(AcademicLevel.order_index).all()


# --- Departments ---
@router.post("/departments", response_model=DepartmentResponse, status_code=status.HTTP_201_CREATED)
def create_department(payload: DepartmentCreate, db: Session = Depends(get_db)):
    if not db.query(AcademicLevel).filter(AcademicLevel.id == payload.level_id).first():
        raise HTTPException(status_code=404, detail="Academic level not found")
    dept = Department(**payload.model_dump())
    db.add(dept)
    db.commit()
    db.refresh(dept)
    return dept

@router.get("/levels/{level_id}/departments", response_model=List[DepartmentResponse])
def list_departments_by_level(level_id: uuid.UUID, db: Session = Depends(get_db)):
    return db.query(Department).filter(Department.level_id == level_id).all()


# --- Courses ---
@router.post("/courses", response_model=CourseResponse, status_code=status.HTTP_201_CREATED)
def create_course(payload: CourseCreate, db: Session = Depends(get_db)):
    if not db.query(Department).filter(Department.id == payload.department_id).first():
        raise HTTPException(status_code=404, detail="Department not found")
    course = Course(**payload.model_dump())
    db.add(course)
    db.commit()
    db.refresh(course)
    return course

@router.get("/departments/{department_id}/courses", response_model=List[CourseResponse])
def list_courses_by_department(department_id: uuid.UUID, db: Session = Depends(get_db)):
    return db.query(Course).filter(Course.department_id == department_id).all()


# --- Lectures ---
@router.post("/lectures", response_model=LectureResponse, status_code=status.HTTP_201_CREATED)
def create_lecture(payload: LectureCreate, db: Session = Depends(get_db)):
    if not db.query(Course).filter(Course.id == payload.course_id).first():
        raise HTTPException(status_code=404, detail="Course not found")
    lecture = Lecture(**payload.model_dump())
    db.add(lecture)
    db.commit()
    db.refresh(lecture)
    return lecture

@router.get("/courses/{course_id}/lectures", response_model=List[LectureResponse])
def list_lectures_by_course(course_id: uuid.UUID, db: Session = Depends(get_db)):
    return db.query(Lecture).filter(Lecture.course_id == course_id).order_by(Lecture.lecture_number).all()