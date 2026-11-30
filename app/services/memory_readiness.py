"""Cheap readiness checks, separate from paid analysis and historical ingestion."""
import os
from app.config import get_settings
from app.services.memory_tenant import require_org

DEFAULT_ORG = "dafa7ea5-08c4-44dd-886e-d58905fca38c"
SAFE_REASONS = {
    "global_meter_unavailable", "live_service_reserve", "memory_meter_unavailable",
    "memory_monthly_limit", "available",
}


def configured_memory_organizations():
    return list(dict.fromkeys(require_org(value.strip()) for value in
        os.getenv("CRM_MEMORY_ORG_IDS", DEFAULT_ORG).split(',') if value.strip()))


def memory_readiness():
    """No customer reads, AI generation, transcription, sends or operational writes."""
    settings = get_settings()
    if not settings.OPENAI_API_KEY or settings.OPENAI_API_KEY == "stub":
        return {"state": "blocked", "reason": "openai_not_configured"}
    if not settings.SUPABASE_SERVICE_ROLE_KEY or settings.SUPABASE_SERVICE_ROLE_KEY == "stub":
        return {"state": "blocked", "reason": "supabase_not_configured"}
    try:
        organizations = configured_memory_organizations()
    except ValueError:
        return {"state": "blocked", "reason": "invalid_organization_configuration"}
    if not organizations:
        return {"state": "blocked", "reason": "no_organizations_configured"}
    try:
        from app.services.crm_memory_service import memory_budget_status
        budget = memory_budget_status()
        reason = budget.get("reason")
        reason = reason if reason in SAFE_REASONS else "budget_unavailable"
        return {"state": "scheduled" if budget.get("allowed") else "blocked",
                "reason": reason, "organization_count": len(organizations)}
    except Exception:
        return {"state": "blocked", "reason": "memory_initialization_failed"}
