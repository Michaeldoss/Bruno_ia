"""Read the receivable types attached to one fiscal sale."""
import asyncio
from datetime import date

import httpx


async def sale_payment(read_page, customer, sale_id, items):
    # The same invoice number can be reused by other customers and branches.
    identities = {(str(row.get("codigoFilial") or ""), str(row.get("emissao") or "")[:10])
                  for row in items}
    if len(identities) != 1:
        return {"state": "unavailable"}
    branch, day = identities.pop()
    try:
        if not branch.isdigit() or date.fromisoformat(day).isoformat() != day:
            return {"state": "unavailable"}
        return await asyncio.wait_for(
            _read_titles(read_page, customer, sale_id, branch, day), timeout=4
        )
    except (httpx.HTTPError, RuntimeError, ValueError, asyncio.TimeoutError):
        # The item list remains usable during a finance service outage.
        return {"state": "unavailable"}


async def _read_titles(read_page, customer, sale_id, branch, day):
    labels = []
    seen = set()
    for offset in range(0, 250, 25):
        rows = await read_page(params={"codigoEntidade.eq": customer, "emissao.eq": day,
                                       "offset": offset, "limit": 25})
        if not isinstance(rows, list) or len(rows) > 25:
            return {"state": "unavailable"}
        for row in rows:
            if (not isinstance(row, dict) or str(row.get("codigoEntidade")) != customer
                    or str(row.get("emissao", ""))[:10] != day):
                return {"state": "unavailable"}
            record_id = str(row.get("id") or "")
            if not record_id or record_id in seen:
                return {"state": "unavailable"}
            seen.add(record_id)
            if (str(row.get("idOrigem")) != sale_id or str(row.get("tipoOrigem")) != "2"
                    or row.get("tipo") != "R" or str(row.get("codigoFilial")) != branch):
                continue
            label = row.get("descricaoTipoDocumentoFinanceiro")
            if not isinstance(label, str) or not label.strip():
                return {"state": "unavailable"}
            if label.strip() not in labels:
                labels.append(label.strip())
        if len(rows) < 25:
            return {"state": "found", "titles": labels} if labels else {"state": "missing"}
    return {"state": "unavailable"}
