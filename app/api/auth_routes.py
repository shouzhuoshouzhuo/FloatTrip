"""用户注册 / 登录接口。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.core import db_models as db
from app.core.auth import create_token, hash_password, verify_password
from app.core.database import get_session

router = APIRouter(prefix="/api/auth", tags=["auth"])


class AuthRequest(BaseModel):
    username: str
    password: str


@router.post("/register")
def register(req: AuthRequest):
    if not req.username.strip() or not req.password:
        raise HTTPException(400, "用户名和密码不能为空")
    user_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    try:
        with get_session() as conn:
            conn.add(
                db.User(
                    id=user_id,
                    username=req.username.strip(),
                    password_hash=hash_password(req.password),
                    created_at=now,
                )
            )
    except sa.exc.IntegrityError as e:
        if "users.username" in str(e.orig):
            raise HTTPException(409, "用户名已存在")
        raise HTTPException(500, "注册失败") from e
    return {"user_id": user_id, "token": create_token(user_id), "username": req.username.strip()}


@router.post("/login")
def login(req: AuthRequest):
    with get_session() as conn:
        user = conn.scalar(sa.select(db.User).where(db.User.username == req.username.strip()))
    if not user or not verify_password(req.password, user.password_hash):
        raise HTTPException(401, "用户名或密码错误")
    return {"user_id": user.id, "token": create_token(user.id), "username": user.username}
