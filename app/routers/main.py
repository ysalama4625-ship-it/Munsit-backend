import subprocess, sys, os, secrets, smtplib, re
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

# تثبيت المكتبات أوتوماتيك من غير Terminal
packages = ["fastapi", "uvicorn", "sqlalchemy", "psycopg2-binary", "python-dotenv", "passlib[bcrypt]", "python-jose[cryptography]", "pydantic[email]", "slowapi"]
subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *packages])

from datetime import datetime, timedelta
from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, field_validator
from sqlalchemy import create_engine, Column, Integer, String, DateTime, Boolean, text
from sqlalchemy.orm import sessionmaker, declarative_base, Session
from passlib.context import CryptContext
from jose import JWTError, jwt
from dotenv import load_dotenv
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
import uvicorn

# 1. تحميل المتغيرات من ملف .env
load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL")
SECRET_KEY = os.getenv("SECRET_KEY", "munsit_secret_key_2026")
ALGORITHM = "HS256"

# مدة التوكن بالثواني والدقائق
ACCESS_TOKEN_EXPIRE_MINUTES = 30
REFRESH_TOKEN_EXPIRE_DAYS = 7

SMTP_EMAIL = os.getenv("SMTP_EMAIL")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")

OTP_EXPIRE_MINUTES = 10
MAX_OTP_ATTEMPTS = 5
RESEND_COOLDOWN_SECONDS = 60

# 2. إعداد الاتصال بقاعدة بيانات Neon
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=300
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# 3. نماذج الجداول (Users + Token Blacklist)
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    full_name = Column(String, nullable=False)
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    is_verified = Column(Boolean, default=False)
    role = Column(String, default="student")
    otp_hash = Column(String, nullable=True)
    otp_expires_at = Column(DateTime, nullable=True)
    otp_attempts = Column(Integer, default=0)
    otp_last_sent_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

class BlacklistedToken(Base):
    __tablename__ = "blacklisted_tokens"
    id = Column(Integer, primary_key=True, index=True)
    token = Column(String, unique=True, index=True, nullable=False)
    blacklisted_at = Column(DateTime, default=datetime.utcnow)

Base.metadata.create_all(bind=engine)

with engine.begin() as conn:
    conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_verified BOOLEAN DEFAULT FALSE;"))
    conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS otp_hash VARCHAR;"))
    conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS otp_expires_at TIMESTAMP;"))
    conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS otp_attempts INTEGER DEFAULT 0;"))
    conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS otp_last_sent_at TIMESTAMP;"))
    conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR DEFAULT 'student';"))

# 4. إعدادات التشفير والـ Token و الـ OTP
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password):
    return pwd_context.hash(password)

def validate_password_strength(password: str):
    if len(password) < 8:
        raise ValueError("كلمة المرور يجب أن تكون 8 أحرف على الأقل")
    if not re.search(r"[A-Z]", password):
        raise ValueError("كلمة المرور يجب أن تحتوي على حرف كبير واحد على الأقل")
    if not re.search(r"[a-z]", password):
        raise ValueError("كلمة المرور يجب أن تحتوي على حرف صغير واحد على الأقل")
    if not re.search(r"\d", password):
        raise ValueError("كلمة المرور يجب أن تحتوي على رقم واحد على الأقل")
    return password

def generate_otp() -> str:
    return f"{secrets.randbelow(1000000):06d}"

def send_verification_email(to_email: str, full_name: str, otp_code: str):
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        raise HTTPException(status_code=500, detail="إعدادات البريد الإلكتروني غير مكتملة على السيرفر")
    
    msg = MIMEMultipart("alternative")
    msg["Subject"] = "MUNSIT AI - Email Verification Code"
    msg["From"] = f"MUNSIT AI <{SMTP_EMAIL}>"
    msg["To"] = to_email

    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 500px; margin: auto; padding: 20px; border: 1px solid #eee; border-radius: 10px;">
        <h2 style="color: #2c3e50;">أهلاً بك في MUNSIT AI، {full_name}!</h2>
        <p>استخدم كود التحقق التالي لتفعيل حسابك:</p>
        <div style="font-size: 32px; font-weight: bold; letter-spacing: 6px; color: #1a73e8; text-align: center; padding: 15px; background: #f4f7fa; border-radius: 8px; margin: 20px 0;">
            {otp_code}
        </div>
        <p style="color: #7f8c8d; font-size: 13px;">صلاحية هذا الكود <strong>10 دقائق</strong> فقط ولا يمكن استخدامه أكثر من مرة.</p>
    </div>
    """
    msg.attach(MIMEText(html_content, "html"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(SMTP_EMAIL, SMTP_PASSWORD)
            server.sendmail(SMTP_EMAIL, to_email, msg.as_string())
    except Exception as e:
        print(f"SMTP Error: {e}")
        raise HTTPException(status_code=500, detail="فشل إرسال كود التحقق عبر البريد الإلكتروني")

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire, "type": "access"})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

def create_refresh_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    to_encode.update({"exp": expire, "type": "refresh"})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

# 5. أشكال البيانات (Schemas)
class UserCreate(BaseModel):
    full_name: str
    email: EmailStr
    password: str

    @field_validator("password")
    @classmethod
    def check_password(cls, v):
        return validate_password_strength(v)

class UserResponse(BaseModel):
    id: int
    full_name: str
    email: EmailStr
    is_verified: bool
    role: str = "student"
    class Config:
        from_attributes = True

class RegisterResponse(BaseModel):
    message: str
    email: EmailStr

class VerifyEmailRequest(BaseModel):
    email: EmailStr
    otp: str

class ResendVerificationRequest(BaseModel):
    email: EmailStr

class MessageResponse(BaseModel):
    message: str

class Token(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int
    role: str

# 6. تطبيق FastAPI + Rate Limiter + Global Error Handlers
limiter = Limiter(key_func=get_remote_address)
app = FastAPI(title="Munsit Backend API", version="1.2.0")
app.state.limiter = limiter

@app.exception_handler(RateLimitExceeded)
async def custom_rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"success": False, "error_code": "RATE_LIMIT_EXCEEDED", "message": "تم تجاوز الحد المسموح من الطلبات، يرجى المحاولة لاحقاً"}
    )

@app.exception_handler(HTTPException)
async def custom_http_exception_handler(request: Request, exc: HTTPException):
    error_map = {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        429: "RATE_LIMIT_EXCEEDED",
        500: "INTERNAL_SERVER_ERROR",
    }
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            "error_code": error_map.get(exc.status_code, "API_ERROR"),
            "message": str(exc.detail)
        }
    )

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    first_error = exc.errors()[0].get("msg", "بيانات غير صالحة") if exc.errors() else "بيانات غير صالحة"
    return JSONResponse(
        status_code=422,
        content={
            "success": False,
            "error_code": "VALIDATION_ERROR",
            "message": first_error
        }
    )

ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "http://localhost:3000").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/")
def root():
    return {"message": "Welcome to Munsit API! Server is running.", "version": "1.2.0"}

@app.post("/api/v1/auth/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute")
def register(request: Request, user: UserCreate, db: Session = Depends(get_db)):
    existing_user = db.query(User).filter(User.email == user.email).first()
    if existing_user:
        if existing_user.is_verified:
            raise HTTPException(status_code=400, detail="البريد الإلكتروني مسجل ومفعّل بالفعل")
        else:
            raise HTTPException(status_code=409, detail="البريد مسجل مسبقاً ولكن غير مفعّل، يرجى طلب إعادة إرسال الكود")

    otp_code = generate_otp()
    now = datetime.utcnow()

    new_user = User(
        full_name=user.full_name,
        email=user.email,
        hashed_password=get_password_hash(user.password),
        is_verified=False,
        otp_hash=get_password_hash(otp_code),
        otp_expires_at=now + timedelta(minutes=OTP_EXPIRE_MINUTES),
        otp_attempts=0,
        otp_last_sent_at=now
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    send_verification_email(new_user.email, new_user.full_name, otp_code)
    return {"message": "تم إنشاء الحساب وإرسال كود التحقق إلى بريدك الإلكتروني", "email": new_user.email}

@app.post("/api/v1/auth/verify-email", response_model=MessageResponse)
def verify_email(payload: VerifyEmailRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == payload.email).first()
    if not user:
        raise HTTPException(status_code=404, detail="المستخدم غير موجود")
    if user.is_verified:
        return {"message": "الحساب مفعّل بالفعل"}
    if not user.otp_hash or not user.otp_expires_at:
        raise HTTPException(status_code=400, detail="لا يوجد كود تحقق نشط، يرجى طلب كود جديد")
    if user.otp_attempts >= MAX_OTP_ATTEMPTS:
        user.otp_hash = None
        user.otp_expires_at = None
        db.commit()
        raise HTTPException(status_code=429, detail="تم تجاوز الحد الأقصى للمحاولات، يرجى طلب كود جديد")
    if datetime.utcnow() > user.otp_expires_at:
        raise HTTPException(status_code=400, detail="انتهت صلاحية كود التحقق، يرجى طلب كود جديد")

    if not verify_password(payload.otp, user.otp_hash):
        user.otp_attempts += 1
        db.commit()
        remaining = MAX_OTP_ATTEMPTS - user.otp_attempts
        raise HTTPException(status_code=400, detail=f"كود التحقق غير صحيح. المحاولات المتبقية: {remaining}")

    user.is_verified = True
    user.otp_hash = None
    user.otp_expires_at = None
    user.otp_attempts = 0
    db.commit()
    return {"message": "تم تفعيل البريد الإلكتروني بنجاح"}

@app.post("/api/v1/auth/resend-verification", response_model=MessageResponse)
def resend_verification(payload: ResendVerificationRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == payload.email).first()
    if not user:
        raise HTTPException(status_code=404, detail="المستخدم غير موجود")
    if user.is_verified:
        raise HTTPException(status_code=400, detail="الحساب مفعّل بالفعل")

    now = datetime.utcnow()
    if user.otp_last_sent_at:
        elapsed = (now - user.otp_last_sent_at).total_seconds()
        if elapsed < RESEND_COOLDOWN_SECONDS:
            wait_seconds = int(RESEND_COOLDOWN_SECONDS - elapsed)
            raise HTTPException(status_code=429, detail=f"يرجى الانتظار {wait_seconds} ثانية قبل طلب كود جديد")

    otp_code = generate_otp()
    user.otp_hash = get_password_hash(otp_code)
    user.otp_expires_at = now + timedelta(minutes=OTP_EXPIRE_MINUTES)
    user.otp_attempts = 0
    user.otp_last_sent_at = now
    db.commit()

    send_verification_email(user.email, user.full_name, otp_code)
    return {"message": "تم إرسال كود تحقق جديد إلى بريدك الإلكتروني"}

@app.post("/api/v1/auth/login", response_model=Token)
@limiter.limit("5/minute")
def login(request: Request, form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == form_data.username).first()
    if not user or not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="بيانات الدخول غير صحيحة")
    if not user.is_verified:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="يرجى تفعيل بريدك الإلكتروني أولاً قبل تسجيل الدخول")
    
    user_role = getattr(user, "role", "student") or "student"
    token_payload = {"sub": user.email, "role": user_role}
    
    return {
        "access_token": create_access_token(data=token_payload),
        "refresh_token": create_refresh_token(data=token_payload),
        "token_type": "bearer",
        "expires_in": ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        "role": user_role
    }

@app.get("/api/v1/auth/me", response_model=UserResponse)
def read_users_me(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    is_blacklisted = db.query(BlacklistedToken).filter(BlacklistedToken.token == token).first()
    if is_blacklisted:
        raise HTTPException(status_code=401, detail="تم تسجيل الخروج بهذا التوكن مسبقاً")
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        email: str = payload.get("sub")
        if email is None or payload.get("type") != "access":
            raise HTTPException(status_code=401, detail="توكن غير صالح")
    except JWTError:
        raise HTTPException(status_code=401, detail="توكن غير صالح")
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        raise HTTPException(status_code=401, detail="المستخدم غير موجود")
    return user

from app.routers import auth, academic, storage, rag, ai_pipeline
app.include_router(auth.router)
app.include_router(academic.router)
app.include_router(storage.router)
app.include_router(rag.router)
app.include_router(ai_pipeline.router)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)