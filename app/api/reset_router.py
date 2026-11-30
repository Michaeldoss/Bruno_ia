from fastapi import APIRouter, Depends, HTTPException, Request
from app.models.database import SessionLocal, Lead, Conversation, LeadState, MediaSent
from app.services.operator_auth import require_operator

router = APIRouter()


def require_write_operator(request: Request):
    # Require an explicit header for destructive operations, not browser cookies/Basic auth.
    if not request.headers.get("x-bruno-key"):
        raise HTTPException(status_code=401, detail="Cabecalho administrativo requerido")
    require_operator(request)


@router.post("/reset/{phone}", dependencies=[Depends(require_write_operator)])
def reset_lead(phone: str):
    db = SessionLocal()
    try:
        for model in (Conversation, LeadState, Lead, MediaSent):
            db.query(model).filter(model.phone == phone).delete()
        db.commit()
        return {"ok": "Historico reiniciado"}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@router.get("/lista-phones", dependencies=[Depends(require_operator)])
def lista_phones():
    db = SessionLocal()
    try:
        return [{"phone": row.phone, "name": row.name} for row in db.query(Lead).all()]
    finally:
        db.close()
