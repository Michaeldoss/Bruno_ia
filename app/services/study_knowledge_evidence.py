"""Verify previously saved study audio; no transcription or model calls."""
import hashlib
from uuid import UUID


async def study_evidence_current(client, url, headers, source, org_id):
    try:
        study = source['study_review']
        study_id, job_id = str(UUID(study['study_id'])), str(UUID(study['job_id']))
        entries = study['evidence']
        if not isinstance(entries, list) or not 1 <= len(entries) <= 80:
            return False
        retained_ids = {e['id'] for e in source['evidence']}
        ids = set()
        for e in entries:
            mid = str(UUID(e['message_id']))
            if mid in ids or mid not in retained_ids:
                return False
            ids.add(mid)
            for key in ('sha256', 'media_sha256'):
                value = e[key]
                if not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
                    return False
    except (ValueError, TypeError, KeyError, AttributeError):
        return False
    scope = {'org_id': f'eq.{org_id}', 'conversation_id': f'eq.{source["conversation_id"]}'}
    response = await client.get(f'{url}/rest/v1/messages', headers=headers, params={**scope,
        'id': f'in.({",".join(sorted(ids))})', 'deleted_at': 'is.null', 'is_internal_note': 'eq.false',
        'type': 'in.(audio,ptt,voice,audiomessage)', 'select': 'id,media_url', 'limit': len(ids)})
    response.raise_for_status()
    messages = response.json()
    response = await client.get(f'{url}/rest/v1/crm_history_study_sources', headers=headers, params={**scope,
        'study_id': f'eq.{study_id}', 'job_id': f'eq.{job_id}', 'message_id': f'in.({",".join(sorted(ids))})',
        'status': 'eq.read', 'kind': 'eq.audio', 'select': 'message_id,source_text', 'limit': len(ids)})
    response.raise_for_status()
    sources = response.json()
    if not isinstance(messages, list) or not isinstance(sources, list) or len(messages) != len(ids) or len(sources) != len(ids):
        return False
    if any(not isinstance(v, dict) for v in messages + sources):
        return False
    if {v.get('id') for v in messages} != ids or {v.get('message_id') for v in sources} != ids:
        return False
    for e in entries:
        media = next(v for v in messages if v['id'] == e['message_id']).get('media_url')
        text = next(v for v in sources if v['message_id'] == e['message_id']).get('source_text')
        if not isinstance(media, str) or not media or not isinstance(text, str) or len(text.strip()) <= 10:
            return False
        if hashlib.sha256(media.encode()).hexdigest() != e['media_sha256'] or hashlib.sha256(text.encode()).hexdigest() != e['sha256']:
            return False
    return True
