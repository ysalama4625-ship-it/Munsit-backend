from datetime import datetime, timedelta
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy.orm import Session
from jose import jwt, JWTError

from app.routers.main import (
    User,
    BlacklistedToken,
    UserResponse,
    Token,
    get_db,
    oauth2_scheme,
    SECRET_KEY,
    ALGORITHM,
    ACCESS_TOKEN_EXPIRE_MINUTES,
    generate_otp,
    get_password_hash,
    verify_password,
    validate_password_strength,
    send_verification_email,
    create_access_token,
    create_refresh_token,
)

router = APIRouter(prefix="/api/v1/auth", tags=["Auth & Profile"])


class RefreshTokenRequest(BaseModel):
    refresh_token: str


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    email: EmailStr
    otp: str = Field(..., min_length=6, max_length=6)
    new_password: str = Field(..., min_length=8)

    @field_validator("new_password")
    @classmethod
    def check_new_password(cls, v):
        return validate_password_strength(v)


class UpdateProfileRequest(BaseModel):
    full_name: Optional[str] = Field(None, min_length=2)
    current_password: Optional[str] = None
    new_password: Optional[str] = Field(None, min_length=8)

    @field_validator("new_password")
    @classmethod
    def check_update_password(cls, v):
        if v is not None:
            return validate_password_strength(v)
        return v


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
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


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if getattr(current_user, "role", "student") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="غير مصرح لك بالوصول، هذه الصلاحية للمسؤولين (Admin) فقط",
        )
    return current_user


@router.post("/refresh", response_model=Token)
def refresh_access_token(payload: RefreshTokenRequest, db: Session = Depends(get_db)):
    is_blacklisted = db.query(BlacklistedToken).filter(BlacklistedToken.token == payload.refresh_token).first()
    if is_blacklisted:
        raise HTTPException(status_code=401, detail="هذا الـ Refresh Token غير صالح أو تم إبطاله")

    try:
        decoded = jwt.decode(payload.refresh_token, SECRET_KEY, algorithms=[ALGORITHM])
        email: str = decoded.get("sub")
        if email is None or decoded.get("type") != "refresh":
            raise HTTPException(status_code=401, detail="Refresh Token غير صالح")
    except JWTError:
        raise HTTPException(status_code=401, detail="انتهت صلاحية الجلسة، يرجى تسجيل الدخول مجدداً")

    user = db.query(User).filter(User.email == email).first()
    if not user:
        raise HTTPException(status_code=401, detail="المستخدم غير موجود")

    user_role = getattr(user, "role", "student") or "student"
    token_payload = {"sub": user.email, "role": user_role}

    return {
        "access_token": create_access_token(data=token_payload),
        "refresh_token": create_refresh_token(data=token_payload),
        "token_type": "bearer",
        "expires_in": ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        "role": user_role,
    }


@router.post("/logout")
def logout(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    existing = db.query(BlacklistedToken).filter(BlacklistedToken.token == token).first()
    if not existing:
        blacklisted = BlacklistedToken(token=token)
        db.add(blacklisted)
        db.commit()
    return {"message": "تم تسجيل الخروج وإبطال التوكن بنجاح"}


@router.post("/forgot-password")
def forgot_password(payload: ForgotPasswordRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == payload.email).first()
    if not user:
        raise HTTPException(status_code=404, detail="لا يوجد حساب مسجل بهذا البريد الإلكتروني")

    now = datetime.utcnow()
    if user.otp_last_sent_at and (now - user.otp_last_sent_at).total_seconds() < 60:
        raise HTTPException(status_code=429, detail="يرجى الانتظار 60 ثانية قبل طلب كود جديد")

    otp_code = generate_otp()
    user.otp_hash = get_password_hash(otp_code)
    user.otp_expires_at = now + timedelta(minutes=10)
    user.otp_attempts = 0
    user.otp_last_sent_at = now
    db.commit()

    send_verification_email(user.email, user.full_name, otp_code)
    return {"message": "تم إرسال كود استعادة كلمة المرور إلى بريدك الإلكتروني"}


@router.post("/reset-password")
def reset_password(payload: ResetPasswordRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == payload.email).first()
    if not user:
        raise HTTPException(status_code=404, detail="المستخدم غير موجود")

    if not user.otp_hash or not user.otp_expires_at:
        raise HTTPException(status_code=400, detail="لم يتم طلب كود استعادة كلمة المرور")

    if datetime.utcnow() > user.otp_expires_at:
        raise HTTPException(status_code=400, detail="انتهت صلاحية الكود، اطلب كوداً جديداً")

    if (user.otp_attempts or 0) >= 5:
        raise HTTPException(status_code=429, detail="تجاوزت الحد الأقصى للمحاولات، اطلب كوداً جديداً")

    if not verify_password(payload.otp, user.otp_hash):
        user.otp_attempts = (user.otp_attempts or 0) + 1
        db.commit()
        raise HTTPException(status_code=400, detail="كود التحقق غير صحيح")

    user.hashed_password = get_password_hash(payload.new_password)
    user.otp_hash = None
    user.otp_expires_at = None
    user.otp_attempts = 0
    db.commit()
    return {"message": "تم تغيير كلمة المرور بنجاح، يمكنك تسجيل الدخول الآن"}


@router.patch("/me", response_model=UserResponse)
def update_profile(
    payload: UpdateProfileRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.full_name:
        current_user.full_name = payload.full_name

    if payload.new_password:
        if not payload.current_password or not verify_password(payload.current_password, current_user.hashed_password):
            raise HTTPException(status_code=400, detail="كلمة المرور الحالية غير صحيحة")
        current_user.hashed_password = get_password_hash(payload.new_password)

    db.commit()
    db.refresh(current_user)
    return current_user