"""Recheck conversation-derived knowledge without returning private source text."""
import hashlib
import json
from uuid import UUID

from app.services.memory_tenant import require_org
from app.services.study_knowledge_evidence import study_evidence_current


async def evidence_is_current(client, url, headers, row, *, org_id):
    org_id = require_org(org_id)
    if row.get("org_id") != org_id:
        return False
    if row.get("source_type") != "conversation_candidate":
        return True  # Manually maintained sources follow the existing approval policy.
    try:
        source = json.loads(row.get("source_reference") or "")
        if not isinstance(source, dict) or source.get("version") not in (1, 2, 3) or source.get("org_id") != org_id:
            return False
        conversation_id = str(UUID(source["conversation_id"]))
        evidence = source["evidence"]
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 400:
            return False
        expected = {}
        for entry in evidence:
            message_id = str(UUID(entry["id"]))
            digest = entry["sha256"]
            if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                return False
            if message_id in expected:
                return False
            expected[message_id] = digest
        audio = (source.get("audio_review") or {}).get("evidence", [])
        if not isinstance(audio, list) or len(audio) > 80:
            return False
        if source.get("version") == 2 and not audio:
            return False
        audio_ids, audio_messages = set(), set()
        for entry in audio:
            tid, mid = str(UUID(entry["id"])), str(UUID(entry["message_id"]))
            digest = entry["sha256"]
            if tid in audio_ids or mid in audio_messages:
                return False
            if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                return False
            audio_ids.add(tid)
            audio_messages.add(mid)
    except (ValueError, TypeError, KeyError, AttributeError):
        return False

    response = await client.get(f"{url}/rest/v1/conversations", headers=headers,
        params={"org_id": f"eq.{org_id}", "id": f"eq.{conversation_id}", "select": "id", "limit": 1})
    response.raise_for_status()
    conversations = response.json()
    if not isinstance(conversations, list) or len(conversations) != 1 or conversations[0].get("id") != conversation_id:
        return False

    ids = list(expected)
    for offset in range(0, len(ids), 80):
        batch = ids[offset:offset + 80]
        response = await client.get(f"{url}/rest/v1/messages", headers=headers, params={
            "org_id": f"eq.{org_id}", "conversation_id": f"eq.{conversation_id}",
            "id": f"in.({','.join(batch)})", "deleted_at": "is.null",
            "is_internal_note": "eq.false", "select": "id,content", "limit": len(batch)})
        response.raise_for_status()
        messages = response.json()
        if not isinstance(messages, list) or len(messages) != len(batch):
            return False
        if any(not isinstance(message, dict) for message in messages):
            return False
        if {message.get("id") for message in messages} != set(batch):
            return False
        for message in messages:
            content = message.get("content") or ""
            if not isinstance(content, str) or hashlib.sha256(content.encode()).hexdigest() != expected[message["id"]]:
                return False
    if audio:
        response = await client.get(f"{url}/rest/v1/messages", headers=headers, params={
            "org_id": f"eq.{org_id}", "conversation_id": f"eq.{conversation_id}",
            "id": f"in.({','.join(sorted(audio_messages))})", "deleted_at": "is.null",
            "is_internal_note": "eq.false", "type": "in.(audio,ptt,voice,audiomessage)",
            "select": "id", "limit": len(audio_messages)})
        response.raise_for_status()
        retained = response.json()
        if not isinstance(retained, list) or len(retained) != len(audio_messages):
            return False
        if any(not isinstance(r, dict) for r in retained) or {r.get("id") for r in retained} != audio_messages:
            return False
        response = await client.get(f"{url}/rest/v1/audio_transcriptions", headers=headers, params={
            "org_id": f"eq.{org_id}", "conversation_id": f"eq.{conversation_id}",
            "id": f"in.({','.join(sorted(audio_ids))})", "status": "eq.completed",
            "select": "id,message_id,transcription", "limit": len(audio_ids)})
        response.raise_for_status()
        transcripts = response.json()
        if not isinstance(transcripts, list) or len(transcripts) != len(audio):
            return False
        if any(not isinstance(r, dict) for r in transcripts):
            return False
        by_id = {r.get("id"): r for r in transcripts}
        for entry in audio:
            current = by_id.get(entry["id"], {})
            text = current.get("transcription")
            if current.get("message_id") != entry["message_id"] or not isinstance(text, str) or not text.strip():
                return False
            if hashlib.sha256(text.encode()).hexdigest() != entry["sha256"]:
                return False
    if source.get("version") == 3:
        return await study_evidence_current(client, url, headers, source, org_id)
    return True
