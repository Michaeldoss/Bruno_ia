import time
import logging
import asyncio
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional, Dict, Any
import httpx
from app.config import get_settings
from app.services.uniplus_sale_payment import sale_payment

settings = get_settings()
logger = logging.getLogger(__name__)

UNIPLUS_BASE_URL = settings.UNIPLUS_BASE_URL.rstrip("/")
UNIPLUS_CLIENT_ID = settings.UNIPLUS_CLIENT_ID
UNIPLUS_CLIENT_SECRET = settings.UNIPLUS_CLIENT_SECRET
UNIPLUS_FILIAL = settings.UNIPLUS_FILIAL
UNIPLUS_LOCAL_ESTOQUE = settings.UNIPLUS_LOCAL_ESTOQUE
UNIPLUS_OS_ENDPOINT = settings.UNIPLUS_OS_ENDPOINT
UNIPLUS_RECEIVABLES_ENDPOINT = settings.UNIPLUS_RECEIVABLES_ENDPOINT.strip()
UNIPLUS_STATUS_FINALIZADA = settings.UNIPLUS_STATUS_FINALIZADA

# ---------------------------------------------------------------------------
# Cache de token OAuth2 — evita gerar novo token a cada chamada
# ---------------------------------------------------------------------------
_token_cache: Dict[str, Any] = {"token": "", "expires_at": 0}


async def _get_token() -> str:
    """Busca token OAuth2 do Uniplus com cache de 50 minutos."""
    agora = time.time()
    if _token_cache["token"] and agora < _token_cache["expires_at"]:
        return _token_cache["token"]

    if not (UNIPLUS_CLIENT_ID and UNIPLUS_CLIENT_SECRET):
        raise Exception("Uniplus OAuth2 não configurado")

    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            f"{UNIPLUS_BASE_URL}/oauth/token",
            data={"grant_type": "client_credentials", "scope": "public-api"},
            auth=(UNIPLUS_CLIENT_ID, UNIPLUS_CLIENT_SECRET),
        )
        if r.status_code >= 400:
            raise Exception(f"Uniplus OAuth2 falhou: {r.text[:200]}")
        data = r.json()
        token = data.get("access_token") or ""
        expires_in = int(data.get("expires_in") or 3600)
        _token_cache["token"] = token
        _token_cache["expires_at"] = agora + min(expires_in - 60, 3000)
        logger.info("Uniplus: token OAuth2 renovado")
        return token


async def _headers() -> Dict[str, str]:
    token = await _get_token()
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


# ---------------------------------------------------------------------------
# Consulta de saldo em estoque
# ---------------------------------------------------------------------------
async def get_saldo_estoque(codigo_produto: str) -> Optional[float]:
    """
    Consulta saldo em estoque de um produto no Uniplus.
    Retorna float com a quantidade ou None em caso de erro.
    """
    try:
        hdrs = await _headers()
        params = {
            "produto": codigo_produto,
            "filial": UNIPLUS_FILIAL,
            "localestoque": UNIPLUS_LOCAL_ESTOQUE,
        }
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{UNIPLUS_BASE_URL}/public-api/v1/saldo-estoque",
                headers=hdrs,
                params=params,
            )
            if r.status_code >= 400:
                logger.warning(f"Uniplus estoque {codigo_produto}: {r.status_code} {r.text[:100]}")
                return None
            # API retorna número simples: "43.000"
            try:
                return float(r.text.strip())
            except Exception:
                data = r.json()
                if isinstance(data, list):
                    return sum(float(x.get("saldo") or 0) for x in data)
                return 0.0
    except Exception as e:
        logger.error(f"Uniplus get_saldo_estoque({codigo_produto}): {e}")
        return None


# ---------------------------------------------------------------------------
# Busca produto por código
# ---------------------------------------------------------------------------
async def get_produto(codigo_produto: str) -> Optional[Dict[str, Any]]:
    """
    Busca dados de um produto no Uniplus pelo código.
    Retorna dict com nome, preço, unidade, etc. ou None.
    """
    try:
        hdrs = await _headers()
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{UNIPLUS_BASE_URL}/public-api/v1/produtos/{codigo_produto}",
                headers=hdrs,
            )
            if r.status_code == 404:
                return None
            if r.status_code >= 400:
                logger.warning(f"Uniplus produto {codigo_produto}: {r.status_code}")
                return None
            p = r.json()
            return {
                "codigo": str(p.get("codigo") or codigo_produto),
                "nome": str(p.get("nome") or ""),
                "descricao": str(p.get("descricaoShop") or p.get("infoShop") or ""),
                "preco": float(p.get("preco") or 0),
                "unidade": str(p.get("unidadeMedida") or "UN"),
                "grupo": str(p.get("nomeGrupoProduto") or ""),
                "ativo": p.get("inativo") == 0,
            }
    except Exception as e:
        logger.error(f"Uniplus get_produto({codigo_produto}): {e}")
        return None


# ---------------------------------------------------------------------------
# Busca produto + estoque em uma só chamada
# ---------------------------------------------------------------------------
async def get_stock_and_price(codigo_produto: str) -> Optional[Dict[str, Any]]:
    """
    Retorna produto com nome, preço e estoque atual.
    Usado pelo Bruno para informar disponibilidade de tintas/suprimentos.
    """
    try:
        produto, saldo = await asyncio.gather(
            get_produto(codigo_produto),
            get_saldo_estoque(codigo_produto),
            return_exceptions=True,
        )
        if isinstance(produto, Exception) or produto is None:
            return None
        estoque = saldo if isinstance(saldo, float) else 0.0
        return {
            "codigo": produto["codigo"],
            "nome": produto["nome"],
            "preco": produto["preco"],
            "unidade": produto["unidade"],
            "estoque": estoque,
            "disponivel": estoque > 0,
        }
    except Exception as e:
        logger.error(f"Uniplus get_stock_and_price({codigo_produto}): {e}")
        return None


# ---------------------------------------------------------------------------
# Busca cliente por telefone
# ---------------------------------------------------------------------------
async def get_customer_by_phone(phone: str) -> Optional[Dict[str, Any]]:
    """
    Busca cliente no Uniplus pelo telefone.
    Retorna dict com id, nome ou None se não encontrado.
    """
    try:
        hdrs = await _headers()
        phone_clean = "".join(c for c in phone if c.isdigit())
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{UNIPLUS_BASE_URL}/public-api/v1/contatos",
                headers=hdrs,
                params={"telefone": phone_clean, "limit": "1"},
            )
            if r.status_code >= 400:
                return None
            data = r.json()
            if isinstance(data, list) and data:
                return data[0]
            if isinstance(data, dict) and data.get("id"):
                return data
            return None
    except Exception as e:
        logger.error(f"Uniplus get_customer_by_phone({phone}): {e}")
        return None


# ---------------------------------------------------------------------------
# Lista contas a receber vencidas
# ---------------------------------------------------------------------------
async def list_receivables(days_offset: int = 1) -> list:
    """
    Lista títulos vencidos no Uniplus.
    Usado para alertar o Bruno sobre clientes com débito.
    """
    try:
        hdrs = await _headers()
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{UNIPLUS_BASE_URL}/public-api/v1/titulos-receber",
                headers=hdrs,
                params={"vencidos": "true", "limit": "100"},
            )
            if r.status_code >= 400:
                return []
            data = r.json()
            return data if isinstance(data, list) else []
    except Exception as e:
        logger.error(f"Uniplus list_receivables: {e}")
        return []


# ---------------------------------------------------------------------------
# Testa conexão
# ---------------------------------------------------------------------------
async def test_connection() -> Dict[str, Any]:
    """Testa OAuth2 e retorna status da conexão."""
    try:
        token = await _get_token()
        return {"ok": True, "conectado": True, "token_preview": token[:20] + "..."}
    except Exception as e:
        return {"ok": False, "conectado": False, "erro": str(e)}


# ---------------------------------------------------------------------------
# Lista OS dentro de uma janela de datas (usado pela Pesquisa de Satisfação)
# ---------------------------------------------------------------------------
async def list_os_recentes(dias_agendamento: int = 7) -> list:
    """
    Busca OS agendadas dentro de uma janela larga de dias (não horas —
    uma OS pode ser agendada num dia e finalizada só no dia seguinte
    ou depois, então a busca por agendamento precisa de folga).
    Quem decide o que é "recente de verdade" é list_os_finalizadas,
    usando a data real do último evento (dataUltmoEvento), não a
    data de agendamento.
    A API Uniplus não filtra por status via parâmetro (confirmado no
    .env do conferencia_os_drive: UNIPLUS_STATUS_PARAM vazio), então
    o filtro de status precisa ser feito depois, no código.
    """
    try:
        from datetime import datetime, timedelta, timezone
        hdrs = await _headers()
        agora = datetime.now(timezone.utc)
        inicio = agora - timedelta(days=dias_agendamento)

        todas = []
        offset = 0
        pagina_tamanho = 100

        # IMPORTANTE: a API trata datas sem hora como 00:00:00. Se gte e lte
        # forem o mesmo dia, a janela vira largura zero e retorna sempre
        # vazio — descoberto testando direto (agendamento.gte=X e lte=X no
        # mesmo dia sempre retornava []). Por isso lte usa o dia SEGUINTE,
        # cobrindo o dia de "agora" por inteiro.
        fim_busca = (agora + timedelta(days=1)).strftime("%Y-%m-%d")

        async with httpx.AsyncClient(timeout=15) as client:
            while True:
                r = await client.get(
                    f"{UNIPLUS_BASE_URL}{UNIPLUS_OS_ENDPOINT}",
                    headers=hdrs,
                    params={
                        "agendamento.gte": inicio.strftime("%Y-%m-%d"),
                        "agendamento.lte": fim_busca,
                        "limit": str(pagina_tamanho),
                        "offset": str(offset),
                    },
                )
                if r.status_code >= 400:
                    logger.warning(f"Uniplus list_os_recentes: {r.status_code} {r.text[:200]}")
                    break

                data = r.json()
                if isinstance(data, list):
                    pagina = data
                else:
                    pagina = data.get("data") or data.get("dados") or data.get("items") or data.get("results") or []

                todas.extend(pagina)

                if len(pagina) < pagina_tamanho:
                    break  # última página
                offset += pagina_tamanho

                if offset > 1000:  # trava de segurança, evita loop infinito por bug de paginação
                    logger.warning("Uniplus list_os_recentes: parou em 1000 registros (trava de segurança)")
                    break

        return todas
    except Exception as e:
        logger.error(f"Uniplus list_os_recentes: {e}")
        return []


async def list_os_finalizadas(horas_janela: int = 3, dias_agendamento: int = 7) -> list:
    """
    OS com status 'Finalizada' cujo ÚLTIMO EVENTO (dataUltmoEvento —
    o momento real da finalização, não o agendamento) caiu dentro das
    últimas `horas_janela` horas. A busca no Uniplus usa uma janela
    larga de `dias_agendamento` pra não perder OS agendadas há dias
    mas finalizadas só agora; a precisão de "é recente mesmo" é
    aplicada aqui, no código, usando o timestamp real de finalização.
    """
    from datetime import datetime, timedelta, timezone

    todas = await list_os_recentes(dias_agendamento)
    agora = datetime.now(timezone.utc)
    corte = agora - timedelta(hours=horas_janela)

    resultado = []
    for os_item in todas:
        if str(os_item.get("status")) != UNIPLUS_STATUS_FINALIZADA:
            continue

        data_evento_raw = os_item.get("dataUltmoEvento") or os_item.get("fimServico")
        if not data_evento_raw:
            # sem data de evento pra comparar — inclui por segurança,
            # o dedup do Supabase evita reenvio se já foi processada antes
            resultado.append(os_item)
            continue

        try:
            data_evento = datetime.fromisoformat(str(data_evento_raw).replace("Z", "+00:00"))
            if data_evento.tzinfo is None:
                # A API do Uniplus devolve horários em Brasília (UTC-3), sem
                # sufixo de fuso — NÃO é UTC. Tratar como UTC (bug anterior)
                # fazia o horário real parecer 3h mais cedo do que é de
                # verdade, jogando eventos recentes pra fora da janela.
                data_evento = data_evento.replace(tzinfo=timezone(timedelta(hours=-3)))
        except Exception:
            resultado.append(os_item)
            continue

        if data_evento >= corte:
            resultado.append(os_item)

    return resultado


# ---------------------------------------------------------------------------
# Busca cliente por CNPJ/CPF (usado pela Pesquisa de Satisfação pra achar
# o telefone a partir do cliente vinculado à OS, já que a OS não traz
# telefone direto — só cnpjCpfCliente / idCliente).
#
# CONFIRMADO testando direto contra a API real:
# - Endpoint correto é /public-api/v1/entidades (não /contatos, que nem
#   existe — descoberto que get_customer_by_phone acima provavelmente
#   nunca funcionou de verdade em produção).
# - O CNPJ/CPF precisa ir COM pontuação (ex: "40.570.894/0001-70"),
#   mandar só dígitos retorna vazio.
# ---------------------------------------------------------------------------
async def get_customer_by_cnpj(cnpj_cpf: str) -> Optional[Dict[str, Any]]:
    if not cnpj_cpf:
        return None
    try:
        hdrs = await _headers()
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{UNIPLUS_BASE_URL}/public-api/v1/entidades",
                headers=hdrs,
                params={"cnpjCpf": cnpj_cpf, "limit": "1"},
            )
            if r.status_code >= 400:
                logger.warning(f"Uniplus get_customer_by_cnpj({cnpj_cpf}): {r.status_code} {r.text[:150]}")
                return None
            data = r.json()
            if isinstance(data, list) and data:
                return data[0]
            if isinstance(data, dict) and data.get("codigo"):
                return data
            return None
    except Exception as e:
        logger.error(f"Uniplus get_customer_by_cnpj({cnpj_cpf}): {e}")
        return None


# ---------------------------------------------------------------------------
# Busca títulos a receber por data de vencimento (usado pela régua de
# cobrança). ENDPOINT AINDA NÃO CONFIRMADO — testei mais de 20 variações
# de nome (/titulos-receber, /contas-receber, /titulos-a-receber, etc.)
# e nenhuma existe na API real do Uniplus. Precisa confirmar com o
# suporte do Uniplus o nome certo antes de usar isso de verdade.
#
# Assim que souber o endpoint certo, troque a linha da URL abaixo —
# o resto (paginação, filtro por data) já está pronto no padrão que
# funcionou pra ordem-servico.
# ---------------------------------------------------------------------------
async def get_titulos_a_receber(data_vencimento) -> list:
    try:
        # Never call a placeholder route. The legacy collection service is
        # intentionally inert until a verified Uniplus endpoint is configured.
        if not UNIPLUS_RECEIVABLES_ENDPOINT:
            return []
        hdrs = await _headers()
        data_str = data_vencimento.strftime("%Y-%m-%d") if hasattr(data_vencimento, "strftime") else str(data_vencimento)
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(
                f"{UNIPLUS_BASE_URL}{UNIPLUS_RECEIVABLES_ENDPOINT}",
                headers=hdrs,
                params={"vencimento": data_str, "limit": "100"},
            )
            if r.status_code >= 400:
                logger.warning(f"Uniplus get_titulos_a_receber: {r.status_code} {r.text[:200]}")
                return []
            data = r.json()
            if isinstance(data, list):
                return data
            return data.get("data") or data.get("dados") or data.get("items") or data.get("results") or []
    except Exception as e:
        logger.error(f"Uniplus get_titulos_a_receber: {e}")
        return []


# ---------------------------------------------------------------------------
# Histórico fiscal de compras para o Doss CRM (somente leitura)
# ---------------------------------------------------------------------------
_SALE_FIELDS = (
    "idVenda","documento","pdv","codigoCliente","nomeCliente","emissao",
    "dataHoraEmissao","codigoFilial","status","nomeVendedor","valorProdutos",
    "desconto","valorTotal","chaveAcesso",
)
_SALE_ITEM_FIELDS = (
    "idVenda","iditem","documento","modelo","pdv","codigoCliente","nomeCliente",
    "codigoVendedor","nomeVendedor","emissao","dataHoraEmissao","codigoProduto",
    "descricaoProduto","codigoUnidadeMedida","quantidade","precoUnitario","desconto",
    "total","valorProdutos","valorTotal","condicaoPagamento","frete","seguro",
    "outrasDespesas","status","tipoItem","codigoFilial","cfop",
)

def _numeric_erp_code(value: str) -> str:
    code = str(value or "").strip()
    if not code.isdigit() or len(code) > 20:
        raise ValueError("invalid_erp_code")
    return code

def _project_erp(row: Dict[str, Any], fields) -> Dict[str, Any]:
    return {key: row.get(key) for key in fields if key in row}

async def list_customer_sales_headers(customer_code: str, limit: int = 40) -> Dict[str, Any]:
    customer = _numeric_erp_code(customer_code)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid_history_limit")

    hdrs = await _headers()
    rows_by_id: Dict[str, Dict[str, Any]] = {}
    async with httpx.AsyncClient(timeout=12) as client:
        for offset in range(0, 5000, 100):
            response = await client.get(
                f"{UNIPLUS_BASE_URL}/public-api/v2/venda",
                headers=hdrs,
                params={"codigoCliente.eq": customer, "limit": "100", "offset": str(offset)},
            )
            response.raise_for_status()
            rows = response.json()
            if not isinstance(rows, list):
                raise RuntimeError("erp_sales_list_invalid")
            for row in rows:
                if not isinstance(row, dict) or str(row.get("codigoCliente")) != customer:
                    raise RuntimeError("erp_customer_filter_not_honored")
                sale_id = str(row.get("idVenda") or "")
                if not sale_id.isdigit():
                    raise RuntimeError("erp_sale_id_missing")
                if sale_id in rows_by_id:
                    raise RuntimeError("erp_pagination_repeated")
                rows_by_id[sale_id] = _project_erp(row, _SALE_FIELDS)
            if len(rows) < 100:
                break
        else:
            raise RuntimeError("erp_pagination_limit")

    sales = list(rows_by_id.values())
    sales.sort(
        key=lambda row: (
            str(row.get("dataHoraEmissao") or row.get("emissao") or ""),
            int(row.get("idVenda") or 0),
        ),
        reverse=True,
    )
    selected = sales[:limit]
    return {
        "sales_total": len(sales),
        "sales_returned": len(selected),
        "sales_truncated": len(selected) < len(sales),
        "sales": selected,
        "source": "uniplus_direct_v2_sales_headers",
    }

async def list_customer_sale_items(customer_code: str, sale_id: str) -> Dict[str, Any]:
    customer = _numeric_erp_code(customer_code)
    sale = _numeric_erp_code(sale_id)
    hdrs = await _headers()
    rows_by_key: Dict[str, Dict[str, Any]] = {}

    async with httpx.AsyncClient(timeout=12) as client:
        for offset in range(0, 500, 100):
            response = await client.get(
                f"{UNIPLUS_BASE_URL}/public-api/v2/venda-item",
                headers=hdrs,
                params={
                    "codigoCliente.eq": customer,
                    "idVenda.eq": sale,
                    "limit": "100",
                    "offset": str(offset),
                },
            )
            response.raise_for_status()
            rows = response.json()
            if not isinstance(rows, list):
                raise RuntimeError("erp_sale_items_invalid")
            for row in rows:
                if not isinstance(row, dict):
                    raise RuntimeError("erp_object_invalid")
                if str(row.get("codigoCliente")) != customer or str(row.get("idVenda")) != sale:
                    raise RuntimeError("erp_sale_item_filter_not_honored")
                item_id = str(row.get("iditem") or "")
                if not item_id.isdigit():
                    raise RuntimeError("erp_sale_item_id_missing")
                key = f"{sale}:{item_id}"
                if key in rows_by_key:
                    raise RuntimeError("erp_pagination_repeated")
                rows_by_key[key] = _project_erp(row, _SALE_ITEM_FIELDS)
            if len(rows) < 100:
                break
        else:
            raise RuntimeError("erp_sale_item_pagination_limit")

        async def read_finance(*, params):
            response = await client.get(f"{UNIPLUS_BASE_URL}/public-api/v1/documento-financeiro",
                                        headers=hdrs, params=params)
            response.raise_for_status()
            return response.json()

        payment = await sale_payment(read_finance, customer, sale, rows_by_key.values())

    items = list(rows_by_key.values())
    items.sort(key=lambda row: int(row.get("iditem") or 0))
    return {
        "sale_id": sale,
        "item_count": len(items),
        "items": items,
        "source": "uniplus_direct_v2_sale_items",
        "payment": payment,
    }


# ---------------------------------------------------------------------------
# Instância compatível com o código atual do Bruno
# ---------------------------------------------------------------------------
def validate_catalog_codes(product_codes):
    """Bound a read-only product request before obtaining ERP credentials."""
    if (not isinstance(product_codes, list) or not 1 <= len(product_codes) <= 4
            or any(not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}", value)
                   for value in product_codes)
            or len(set(product_codes)) != len(product_codes)):
        raise ValueError("invalid_product_codes")
    return product_codes


def _catalog_number(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("invalid_catalog_number")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("invalid_catalog_number") from None
    if not number.is_finite() or (positive and number <= 0):
        raise ValueError("invalid_catalog_number")
    result = float(number)
    if not (-1e100 < result < 1e100):
        raise ValueError("invalid_catalog_number")
    return result


async def read_product_catalog(product_codes):
    """Live catalog prices, not customer-specific terms or permission to issue orders.

    Only configured ERP routes/branch/location are used. Stock failure stays
    unknown; a failed product read never becomes a price of zero.
    The HTTP endpoint owns the total deadline, including OAuth acquisition.
    """
    validate_catalog_codes(product_codes)
    branch, location = str(UNIPLUS_FILIAL), str(UNIPLUS_LOCAL_ESTOQUE)
    if not all(re.fullmatch(r"[0-9]{1,20}", value) for value in (branch, location)):
        raise RuntimeError("invalid_catalog_configuration")
    hdrs = await _headers()
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        async def read_stock(product_code):
            try:
                response = await client.get(
                    f"{UNIPLUS_BASE_URL}/public-api/v1/saldo-estoque",
                    headers=hdrs,
                    params={"produto": product_code, "filial": branch, "localestoque": location},
                    follow_redirects=False, timeout=2,
                )
                response.raise_for_status()
                return _catalog_number(response.json())
            except (httpx.HTTPError, ValueError, TypeError):
                return None

        async def read_product(product_code):
            response = await client.get(
                f"{UNIPLUS_BASE_URL}/public-api/v1/produtos/{product_code}",
                headers=hdrs, params={"filial": branch}, follow_redirects=False,
            )
            response.raise_for_status()
            record = response.json()
            if not isinstance(record, dict) or str(record.get("codigo")) != product_code:
                raise RuntimeError("erp_product_mismatch")
            if record.get("inativo") not in (0, "0", False):
                raise RuntimeError("erp_product_not_active")
            name = record.get("nome")
            unit = record.get("unidadeMedida")
            if (not isinstance(name, str) or not name.strip() or len(name) > 240
                    or not isinstance(unit, str) or not unit.strip() or len(unit) > 32):
                raise RuntimeError("erp_product_incomplete")
            return {"codigo": product_code, "nome": name.strip(), "inativo": 0,
                    "preco": _catalog_number(record.get("preco"), positive=True),
                    "unidadeMedida": unit.strip()}

        async def read_one(product_code):
            # Stock cannot extend the full request deadline or hide a valid price.
            reads = [asyncio.create_task(read_product(product_code)),
                     asyncio.create_task(read_stock(product_code))]
            try:
                product, stock = await asyncio.gather(*reads)
            finally:
                for task in reads:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*reads, return_exceptions=True)
            return {"product": product, "available": stock}

        tasks = [asyncio.create_task(read_one(value)) for value in product_codes]
        try:
            products = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    return {"source": "uniplus", "price_scope": "catalog",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "products": products}


class UniplusService:
    async def get_customer_by_phone(self, phone: str):
        return await get_customer_by_phone(phone)

    async def list_receivables(self, days_offset: int = 1):
        return await list_receivables(days_offset)

    async def get_stock_and_price(self, query: str):
        return await get_stock_and_price(query)


uniplus_service = UniplusService()

