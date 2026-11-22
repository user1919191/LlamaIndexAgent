from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.security import decode_access_token
from app.db import get_db
from app.models.user import User


bearer_scheme = HTTPBearer(auto_error=False)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise AppError(401, 40101, "未认证")
    payload = decode_access_token(credentials.credentials)
    try:
        user_id = int(payload["sub"])
    except (TypeError, ValueError) as exc:
        raise AppError(401, 40101, "未认证") from exc
    user = db.scalar(select(User).where(User.id == user_id))
    if user is None or user.deleted_at is not None or user.status != 1:
        raise AppError(401, 40102, "用户不可用")
    if payload.get("token_version") != user.token_version:
        raise AppError(401, 40102, "用户不可用")
    return user
