"""Operator authentication; no credentials in URLs or public source code."""
import base64
import binascii
import hmac

from fastapi import HTTPException, Request
from app.config import get_settings


def require_operator(request: Request):
    expected = get_settings().BRUNO_API_KEY
    supplied = request.headers.get("x-bruno-key", "")
    authorization = request.headers.get("authorization", "")
    if not supplied and authorization.lower().startswith("basic "):
        try:
            username, supplied = base64.b64decode(authorization[6:], validate=True).decode().split(":", 1)
            if username != "admin":
                supplied = ""
        except (ValueError, UnicodeError, binascii.Error):
            supplied = ""
    if not expected or expected == "stub" or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Acesso administrativo requerido",
                            headers={"WWW-Authenticate": 'Basic realm="Bruno Admin"'})
