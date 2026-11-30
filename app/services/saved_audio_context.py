"""Read already completed transcripts for the resolved customer's conversations.

No transcription, model call, queue mutation or cross-customer search.
"""
from uuid import UUID
from app.services.memory_tenant import require_org


async def saved_audio_sources(client, url, headers, *, org_id, conversation_ids):
    org_id = require_org(org_id)
    ids = [str(UUID(cid)) for cid in conversation_ids[:100]]
    if not ids:
        return []
    response = await client.get(f"{url}/rest/v1/audio_transcriptions", headers=headers, params={
        "org_id": f"eq.{org_id}", "conversation_id": f"in.({','.join(ids)})",
        "status": "eq.completed",
        "select": "id,org_id,conversation_id,message_id,transcription,updated_at",
        "order": "created_at.desc,id.asc", "limit": 12})
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        return []
    rows = [r for r in rows if isinstance(r, dict) and r.get("org_id") == org_id
            and r.get("conversation_id") in ids and isinstance(r.get("transcription"), str)
            and r["transcription"].strip()]
    if not rows:
        return []
    message_ids = [str(UUID(r["message_id"])) for r in rows]
    response = await client.get(f"{url}/rest/v1/messages", headers=headers, params={
        "org_id": f"eq.{org_id}", "conversation_id": f"in.({','.join(ids)})",
        "id": f"in.({','.join(message_ids)})", "deleted_at": "is.null",
        "is_internal_note": "eq.false", "type": "in.(audio,ptt,voice,audiomessage)",
        "select": "id,conversation_id,is_from_contact,created_at", "limit": 12})
    response.raise_for_status()
    messages = response.json()
    if not isinstance(messages, list):
        return []
    retained = {m["id"]: m for m in messages if isinstance(m, dict) and m.get("id") in message_ids}
    sources, budget = [], 5000
    for row in rows:
        message = retained.get(row["message_id"])
        if not message or message.get("conversation_id") != row["conversation_id"]:
            continue
        transcript = row["transcription"].strip()
        if len(transcript) > min(budget, 2000):
            continue  # Do not cut off a negation or condition.
        budget -= len(transcript)
        sources.append({
            "source_type": "saved_audio_transcript", "org_id": org_id,
            "conversation_id": row["conversation_id"], "message_id": row["message_id"],
            "created_at": message.get("created_at"),
            "speaker": "customer" if message.get("is_from_contact") is True else
                       "outbound_author_unverified" if message.get("is_from_contact") is False else "unknown",
            "transcript": transcript, "coverage": {"complete": False},
        })
    return sorted(sources, key=lambda row: (row.get("created_at") or "", row["message_id"]))
