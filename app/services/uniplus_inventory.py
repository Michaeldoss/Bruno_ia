"""Bounded, read-only inventory discovery and balances. No ERP writes."""
import asyncio
import re
import math
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from app.services.uniplus_access_audit import require_global_read, ORIGIN

CONTRACT = 'stock_inventory_v1'
SCOPES = {
 'branches': '/public-api/v1/filiais',
 'branch': '/public-api/v1/filial',
 'locations': '/public-api/v1/locais-estoque',
 'location': '/public-api/v1/local-estoque',
 'stock': '/public-api/v1/estoque',
 'balances': '/public-api/v1/saldo-estoque',
}
IDENTITY_FIELDS = ('codigo','nome','descricao','inativo','codigoFilial','filial','codigoLocalEstoque','localEstoque','produto','codigoProduto','saldo','quantidade','estoqueMinimo','estoqueMaximo')

def numeric_code(value):
    if not isinstance(value,str) or not re.fullmatch(r'[0-9]{1,20}',value):
        raise ValueError('invalid_inventory_code')
    return value

def number(value):
    if isinstance(value,bool) or not isinstance(value,(str,int,float)):
        raise ValueError('invalid_inventory_number')
    try: result=Decimal(str(value))
    except InvalidOperation: raise ValueError('invalid_inventory_number') from None
    if not result.is_finite():raise ValueError('invalid_inventory_number')
    return float(result)

async def inventory_read(worker,job):
    await require_global_read(worker,job)
    payload=job.get('payload') or {}
    mode=payload.get('inventory_mode')
    branch=numeric_code(str(worker.settings.UNIPLUS_FILIAL))
    location=numeric_code(str(worker.settings.UNIPLUS_LOCAL_ESTOQUE))
    if mode in ('entry_history','demand_history'):
        start=payload.get('start');end=payload.get('end')
        if any(not isinstance(d,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',d) for d in (start,end)):raise ValueError('invalid_inventory_dates')
        first=date.fromisoformat(start);last=date.fromisoformat(end)
        if not 0<=(last-first).days<=100:raise ValueError('invalid_inventory_window')
        days=[(first+timedelta(days=i)).isoformat() for i in range((last-first).days+1)]
        semaphore=asyncio.Semaphore(3)
        async def one(day):
            async with semaphore:
                try:
                    token=await worker.access_token()
                    response=await worker.client.get(ORIGIN+'/public-api/v2/movimentacao-estoque',params={'data':day,'codigoFilial':branch,'codigoLocalEstoque':location},headers={'Authorization':'Bearer '+token,'Accept':'application/json'},timeout=25,follow_redirects=False)
                    response.raise_for_status()
                    if len(response.content)>4000000:raise ValueError('movement_response_too_large')
                    rows=response.json()
                    if not isinstance(rows,list) or len(rows)>20000:raise ValueError('invalid_movement_list')
                    entries=[];exits={}
                    for row in rows:
                        if not isinstance(row,dict) or str(row.get('codigoFilial'))!=branch or str(row.get('codigoLocalEstoque'))!=location:raise ValueError('movement_scope_mismatch')
                        code=numeric_code(str(row.get('codigoProduto','')))
                        quantity=number(row.get('quantidadeEntrada'))
                        if quantity<0:raise ValueError('invalid_entry_quantity')
                        if quantity>0:entries.append(code)
                        if mode=='demand_history':
                            outgoing=number(row.get('quantidadeSaida'))
                            if outgoing<0 or code in exits:raise ValueError('invalid_daily_outgoing')
                            exits[code]=outgoing
                    return day,entries,exits,True
                except Exception:return day,[],{},False
        if not (await worker.rpc('heartbeat',job) or {}).get('ok'):raise ValueError('lease_lost')
        results=await asyncio.wait_for(asyncio.gather(*(one(d) for d in days)),timeout=180)
        failed=[d for d,entries,exits,ok in results if not ok]
        latest={}
        for day,entries,exits,ok in results:
            for code in entries:latest[code]=max(latest.get(code,day),day)
        if mode=='demand_history':
            codes={code for _,_,exits,_ in results for code in exits}
            stats={}
            if not failed:
                for code in sorted(codes):
                    values=[exits.get(code,0) for _,_,exits,_ in results]
                    total=sum(values);mean=total/len(days)
                    stats[code]={'total_outgoing':total,'daily_mean':mean,'weekly_mean':mean*7,'monthly_30_mean':mean*30,
                        'daily_stddev':math.sqrt(sum((v-mean)**2 for v in values)/(len(days)-1)) if len(days)>1 else 0,
                        'days_with_outgoing':sum(v>0 for v in values),'max_daily':max(values),
                        'last_7_total':sum(values[-7:]),'last_30_total':sum(values[-30:])}
            return {'inventory_demand_history':{'start':start,'end':end,'branch':branch,'stock_location':location,
                'complete':not failed,'days_expected':len(days),'days_checked':len(days)-len(failed),
                'failed_days':failed,'basis':'gross_stock_outgoing_calendar_days','products':stats}}
        return {'inventory_entry_history':{'start':start,'end':end,'branch':branch,'stock_location':location,'complete':not failed,'days_expected':len(days),'days_checked':len(days)-len(failed),'failed_days':failed,'latest_entries':latest}}
    if mode=='replenishment_probe':
        # Fixed read-only routes. Return schemas only; never headers, tokens or financial payloads.
        paths=['/public-api/v1/pedidos-compra','/public-api/v2/pedido-compra',
               '/public-api/v1/pedido-compra-item','/public-api/v1/pedidos-compra-itens',
               '/public-api/v1/nota-fiscal-entrada','/public-api/v2/compra',
               '/public-api/v1/produtos/221836']
        diagnostics=[]
        for path in paths:
            if not (await worker.rpc('heartbeat',job) or {}).get('ok'):raise ValueError('lease_lost')
            try:
                token=await worker.access_token()
                response=await worker.client.get(ORIGIN+path,params={'limit':1,'offset':0,'filial':branch},headers={'Authorization':'Bearer '+token,'Accept':'application/json'},timeout=15,follow_redirects=False)
                out={'path':path,'http_status':response.status_code}
                if response.is_success and len(response.content)<2000000:
                    body=response.json();row=body[0] if isinstance(body,list) and body else body
                    out['shape']='list' if isinstance(body,list) else 'object'
                    if isinstance(row,dict):
                        out['fields']=sorted(row)
                        out['nested_fields']={k:sorted(v[0] if isinstance(v,list) and v and isinstance(v[0],dict) else v) for k,v in row.items() if isinstance(v,dict) or (isinstance(v,list) and v and isinstance(v[0],dict))}
                        out['inventory_fields']={k:v for k,v in row.items() if re.search('estoque|minimo|maximo|seguran|prazo',k,re.I) and (v is None or type(v) in (str,int,float,bool))}
                diagnostics.append(out)
            except Exception:diagnostics.append({'path':path,'state':'unavailable'})
        return {'inventory_replenishment_probe':diagnostics}
    if mode=='movement_probe':
        day=payload.get('date')
        if not isinstance(day,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',day):raise ValueError('invalid_inventory_date')
        date.fromisoformat(day)
        params={'data':day,'codigoFilial':branch,'codigoLocalEstoque':location,'limit':100,'offset':0}
        token=await worker.access_token()
        response=await worker.client.get(ORIGIN+'/public-api/v2/movimentacao-estoque',params=params,headers={'Authorization':'Bearer '+token,'Accept':'application/json'},timeout=25,follow_redirects=False)
        out={'http_status':response.status_code,'date':day,'branch':branch,'stock_location':location}
        if len(response.content)>2000000:raise ValueError('movement_probe_too_large')
        try:body=response.json()
        except ValueError:return {'inventory_movement_probe':{**out,'shape':'not_json'}}
        if isinstance(body,list):
            out.update(shape='list',count=len(body),fields=sorted(body[0]) if body and isinstance(body[0],dict) else [],sample=[{k:v for k,v in row.items() if re.search('codigo|data|quant|tipo|natureza|operacao|entrada|saida|cancel|documento|origem',k,re.I) and not re.search('token|secret|authorization',k,re.I) and (v is None or type(v) in (str,int,float,bool))} for row in body[:3] if isinstance(row,dict)])
        elif isinstance(body,dict):out.update(shape='object',fields=sorted(body),validation={k:str(body[k])[:500] for k in ('message','mensagem','error','erro','errors','details') if k in body and not re.search('bearer|authorization|secret|token',str(body[k]),re.I)})
        return {'inventory_movement_probe':out}
    if mode=='catalog_probe':
        diagnostics=[]
        for params in [None, {'limit':1}, {'limit':100,'offset':0}, {'codigo.gt':'0','limit':100,'offset':0}]:
            token=await worker.access_token()
            response=await worker.client.get(ORIGIN+'/public-api/v1/produtos',params=params,headers={'Authorization':'Bearer '+token,'Accept':'application/json'},timeout=25,follow_redirects=False)
            out={'params':params,'http_status':response.status_code}
            if len(response.content)<2000000:
                try:
                    body=response.json()
                    if isinstance(body,list):out.update(shape='list',count=len(body),fields=sorted(body[0]) if body and isinstance(body[0],dict) else [])
                    elif isinstance(body,dict):
                        out['fields']=sorted(body)
                        out['validation']={k:str(body[k])[:500] for k in ('message','mensagem','error','erro','errors','details') if k in body and not re.search('bearer|authorization|secret|token',str(body[k]),re.I)}
                except ValueError:out['shape']='not_json'
            diagnostics.append(out)
        return {'inventory_catalog_diagnostics':diagnostics}
    if mode=='catalog':
        offset=payload.get('offset',0)
        if type(offset) is not int or not 0<=offset<=1000000:raise ValueError('invalid_inventory_offset')
        rows=await worker.read('produtos',params={'limit':100,'offset':offset})
        if not isinstance(rows,list) or len(rows)>100:raise ValueError('invalid_inventory_catalog')
        products=[];seen=set()
        for row in rows:
            if not isinstance(row,dict):raise ValueError('invalid_inventory_product')
            code=numeric_code(str(row.get('codigo','')).strip())
            if code in seen:raise ValueError('duplicate_inventory_product')
            seen.add(code)
            hints={k:v for k,v in row.items() if re.search('estoque|minimo|maximo|seguran|saldo',k,re.I) and (v is None or type(v) in (str,int,float,bool))}
            products.append({'codigo':code,'nome':str(row.get('nome') or '')[:500], 'unidadeMedida':str(row.get('unidadeMedida') or '')[:30], 'inativo':row.get('inativo'), 'inventory_fields':hints})
        return {'inventory_catalog':{'products':products,'offset':offset,'next_offset':offset+1,'has_more':len(rows)==100,'branch':branch,'stock_location':location,'schema_fields':sorted(rows[0]) if rows else []}}
    if mode=='scope_probe':
        results=[]
        for name,path in SCOPES.items():
            if not (await worker.rpc('heartbeat',job) or {}).get('ok'):raise ValueError('lease_lost')
            token=await worker.access_token()
            try:
                response=await worker.client.get(ORIGIN+path,params={'limit':100,'offset':0},headers={'Authorization':'Bearer '+token,'Accept':'application/json'},timeout=15,follow_redirects=False)
                result={'resource':name,'path':path,'http_status':response.status_code}
                if response.is_success and len(response.content)<2000000:
                    body=response.json()
                    if isinstance(body,list):
                        result.update(shape='list',count=len(body),fields=sorted(body[0]) if body and isinstance(body[0],dict) else [],rows=[{k:r[k] for k in IDENTITY_FIELDS if k in r and (r[k] is None or type(r[k]) in (str,int,float,bool))} for r in body[:100] if isinstance(r,dict)])
                    elif isinstance(body,dict):result.update(shape='object',fields=sorted(body))
                    else:result.update(shape='scalar')
                results.append(result)
            except Exception:results.append({'resource':name,'path':path,'state':'unavailable'})
        return {'inventory_scope_probe':results,'configured_scope':{'branch':branch,'stock_location':location}}
    if mode=='balances':
        products=payload.get('product_codes')
        scopes=payload.get('scopes') or [{'branch':branch,'stock_location':location}]
        if not isinstance(products,list) or not 1<=len(products)<=100 or len(set(products))!=len(products):raise ValueError('invalid_inventory_products')
        for code in products:numeric_code(code)
        if not isinstance(scopes,list) or not 1<=len(scopes)<=20 or len(products)*len(scopes)>200:raise ValueError('invalid_inventory_scopes')
        for scope in scopes:
            if not isinstance(scope,dict):raise ValueError('invalid_inventory_scope')
            numeric_code(scope.get('branch'));numeric_code(scope.get('stock_location'))
        if len({(s['branch'],s['stock_location']) for s in scopes})!=len(scopes):raise ValueError('duplicate_inventory_scope')
        semaphore=asyncio.Semaphore(4)
        async def balance(code,scope):
            async with semaphore:
                row={'product_code':code,**scope}
                try:
                    value=await worker.read('saldo-estoque',params={'produto':code,'filial':scope['branch'],'localestoque':scope['stock_location']})
                    row.update(quantity=number(value),state='ok')
                except Exception:row.update(quantity=None,state='unavailable')
                return row
        if not (await worker.rpc('heartbeat',job) or {}).get('ok'):raise ValueError('lease_lost')
        rows=await asyncio.wait_for(asyncio.gather(*(balance(code,scope) for code in products for scope in scopes)),timeout=180)
        return {'inventory_balances':rows,'scopes':scopes}
    raise ValueError('invalid_inventory_mode')
