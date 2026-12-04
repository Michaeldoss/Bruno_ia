import unittest
from types import SimpleNamespace
import httpx
from app.services.uniplus_inventory import inventory_read, number

class Inventory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests=[];self.reads=[];self.rows=[];self.allowed=True
        def handle(request):
            self.requests.append(request)
            return httpx.Response(200,json=[{'org_id':'org'}] if self.allowed else [])
        self.client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
        async def read(resource,key=None,params=None):
            self.reads.append((resource,params))
            if resource=='produtos':return self.rows
            if params['produto']=='2':raise RuntimeError('synthetic unavailable')
            return '8.25'
        async def rpc(*args,**kwargs):return {'ok':True}
        async def token():return 'synthetic'
        self.worker=SimpleNamespace(client=self.client,headers={},settings=SimpleNamespace(SUPABASE_URL='https://tenant.invalid',UNIPLUS_FILIAL='2',UNIPLUS_LOCAL_ESTOQUE='2'),read=read,rpc=rpc,access_token=token)
        self.job={'id':'job','org_id':'org','owner_id':'owner','payload':{'inventory_mode':'catalog'}}
    async def asyncTearDown(self):await self.client.aclose()
    async def test_catalog_pagination_and_projection(self):
        self.rows=[{'codigo':str(i),'nome':'Synthetic','unidadeMedida':'UN','estoqueMinimo':10,'token':'never'} for i in range(100)]
        self.job['payload']['offset']=100
        result=(await inventory_read(self.worker,self.job))['inventory_catalog']
        self.assertTrue(result['has_more']);self.assertEqual(result['next_offset'],101)
        self.assertNotIn('token',result['products'][0]);self.assertEqual(result['products'][0]['inventory_fields'],{'estoqueMinimo':10})
        self.assertEqual(self.reads[0][1]['offset'],100)
    async def test_empty_is_complete(self):
        result=(await inventory_read(self.worker,self.job))['inventory_catalog'];self.assertFalse(result['has_more'])
    async def test_requires_global_authorization(self):
        self.allowed=False
        with self.assertRaises(ValueError):await inventory_read(self.worker,self.job)
        self.assertEqual(self.reads,[])
    async def test_duplicate_page_is_rejected(self):
        self.rows=[{'codigo':'1'},{'codigo':'1'}]
        with self.assertRaises(ValueError):await inventory_read(self.worker,self.job)
    async def test_balance_failure_does_not_poison_other_items(self):
        self.job['payload']={'inventory_mode':'balances','product_codes':['1','2'],'scopes':[{'branch':'2','stock_location':'3'}]}
        rows=(await inventory_read(self.worker,self.job))['inventory_balances']
        self.assertEqual(rows[0]['quantity'],8.25);self.assertEqual(rows[1]['quantity'],None);self.assertEqual(rows[1]['state'],'unavailable')
        self.assertEqual(self.reads[0][1]['localestoque'],'3')
    async def test_bounds_and_path_injection(self):
        for payload in [{'inventory_mode':'catalog','offset':-1},{'inventory_mode':'balances','product_codes':['../1']},{'inventory_mode':'balances','product_codes':['1'],'scopes':[{'branch':'https://evil','stock_location':'2'}]}]:
            self.job['payload']=payload
            with self.assertRaises(ValueError):await inventory_read(self.worker,self.job)
    def test_invalid_stock_not_zero(self):
        for value in [None,True,'NaN','Infinity',{},[]]:
            with self.assertRaises(ValueError):number(value)

    async def test_movement_probe_date_and_fixed_route(self):
        self.job['payload']={'inventory_mode':'movement_probe','date':'2026-12-03'}
        await inventory_read(self.worker,self.job)
        self.assertEqual(self.requests[-1].url.path,'/public-api/v2/movimentacao-estoque')
        self.assertEqual(self.requests[-1].url.params['data'],'2026-12-03')
        self.assertEqual(self.requests[-1].method,'GET')
        for value in ['2026-02-30','../secret','2026-12-03&x=y',None]:
            self.job['payload']['date']=value
            with self.assertRaises(ValueError):await inventory_read(self.worker,self.job)

    async def test_entry_history_requires_complete_daily_coverage(self):
        def handle(request):
            if request.url.host=='tenant.invalid':return httpx.Response(200,json=[{'org_id':'org'}])
            day=request.url.params['data']
            return httpx.Response(200,json=[{'codigoFilial':'2','codigoLocalEstoque':'2','codigoProduto':'1','quantidadeEntrada':1 if day=='2026-12-02' else 0}])
        await self.client.aclose();self.client=httpx.AsyncClient(transport=httpx.MockTransport(handle));self.worker.client=self.client
        self.job['payload']={'inventory_mode':'entry_history','start':'2026-12-01','end':'2026-12-03'}
        result=(await inventory_read(self.worker,self.job))['inventory_entry_history']
        self.assertTrue(result['complete']);self.assertEqual(result['days_checked'],3);self.assertEqual(result['latest_entries'],{'1':'2026-12-02'})
        def failed(request):
            if request.url.host=='tenant.invalid':return httpx.Response(200,json=[{'org_id':'org'}])
            return httpx.Response(503,json={})
        await self.client.aclose();self.client=httpx.AsyncClient(transport=httpx.MockTransport(failed));self.worker.client=self.client
        result=(await inventory_read(self.worker,self.job))['inventory_entry_history']
        self.assertFalse(result['complete']);self.assertEqual(result['days_checked'],0)
        self.job['payload']['start']='2020-01-01'
        with self.assertRaises(ValueError):await inventory_read(self.worker,self.job)

    async def test_demand_includes_zero_days_and_requires_complete_data(self):
        def handle(request):
            if request.url.host=='tenant.invalid':return httpx.Response(200,json=[{'org_id':'org'}])
            rows=[] if request.url.params['data']!='2026-12-02' else [{'codigoFilial':'2','codigoLocalEstoque':'2','codigoProduto':'1','quantidadeEntrada':0,'quantidadeSaida':9}]
            return httpx.Response(200,json=rows)
        await self.client.aclose();self.client=httpx.AsyncClient(transport=httpx.MockTransport(handle));self.worker.client=self.client
        self.job['payload']={'inventory_mode':'demand_history','start':'2026-12-01','end':'2026-12-03'}
        result=(await inventory_read(self.worker,self.job))['inventory_demand_history']
        self.assertTrue(result['complete']);row=result['products']['1']
        self.assertEqual(row['daily_mean'],3);self.assertEqual(row['weekly_mean'],21);self.assertEqual(row['monthly_30_mean'],90)
        self.assertEqual(row['days_with_outgoing'],1);self.assertEqual(row['daily_stddev'],27**.5)
        def broken(request):
            if request.url.host=='tenant.invalid':return httpx.Response(200,json=[{'org_id':'org'}])
            return httpx.Response(200,json=[{'codigoFilial':'2','codigoLocalEstoque':'2','codigoProduto':'1','quantidadeEntrada':0,'quantidadeSaida':None}])
        await self.client.aclose();self.client=httpx.AsyncClient(transport=httpx.MockTransport(broken));self.worker.client=self.client
        result=(await inventory_read(self.worker,self.job))['inventory_demand_history']
        self.assertFalse(result['complete']);self.assertEqual(result['products'],{})

    async def test_replenishment_probe_fixed_read_only_routes(self):
        self.job['payload']={'inventory_mode':'replenishment_probe','url':'https://evil.invalid'}
        result=await inventory_read(self.worker,self.job)
        self.assertEqual(len(result['inventory_replenishment_probe']),7)
        self.assertTrue(all(r.method=='GET' for r in self.requests))
        self.assertFalse(any(r.url.host=='evil.invalid' for r in self.requests))
