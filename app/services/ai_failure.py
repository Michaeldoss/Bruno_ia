"""Durable per-conversation fallback suppression; successful replies reset it."""
from app.models.database import Conversation

FAILURE_REPLY = "O atendimento automático está indisponível no momento. Sua mensagem ficou registrada para atendimento."


def failure_reply(db, phone):
    previous = (db.query(Conversation).filter(Conversation.phone == phone, Conversation.role == "assistant")
                .order_by(Conversation.created_at.desc(), Conversation.id.desc()).first())
    if previous and previous.content == FAILURE_REPLY:
        return []
    db.add(Conversation(phone=phone, role="assistant", content=FAILURE_REPLY))
    db.commit()
    return [FAILURE_REPLY]
