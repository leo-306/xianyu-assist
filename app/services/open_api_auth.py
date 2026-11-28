"""OpenAPI 鉴权（API-1）：静态 API Key 与后台管理员 JWT 双兼容。"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from app.services.open_api_store import KEY_PREFIX, OpenApiStore

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, description="静态密钥 xyb_sk_...")
_bearer = HTTPBearer(auto_error=False, description="xyb_sk_... 密钥或管理后台登录 JWT")


def create_open_api_auth(store: OpenApiStore, verify_token: Callable[..., Optional[Dict[str, Any]]]):
    """返回 FastAPI 依赖：通过则返回 principal 字典，否则 401。"""

    def _auth(
        request: Request,
        api_key: Optional[str] = Depends(_api_key_header),
        bearer: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    ) -> Dict[str, Any]:
        candidate = api_key or (bearer.credentials if bearer else None)
        if candidate and candidate.startswith(KEY_PREFIX):
            info = store.verify_key(candidate)
            if info:
                return {"type": "api_key", **info}
            raise HTTPException(status_code=401, detail="API Key 无效或已吊销")
        if bearer:
            user = verify_token(bearer)
            if user:
                return {"type": "jwt", "username": user.get("username"), "user_id": user.get("user_id")}
        raise HTTPException(status_code=401, detail="未授权：请提供 X-API-Key 或有效的登录令牌")

    return _auth
