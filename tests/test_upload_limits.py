import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock

import httpx
import pytest
from fastapi import FastAPI, UploadFile, File
from upload_limits import UploadBodyLimit
from helpers import load_module_from_path

pytestmark = pytest.mark.asyncio(scope='session')


@pytest.mark.parametrize('known', [True, False])
@pytest.mark.parametrize('excess', [0, 1])
async def test_body_envelope_counts_actual_bytes_and_never_calls_parser(known, excess):
    application = AsyncMock()
    guard = UploadBodyLimit(application, 16, ('/infer',))
    size = 16 + 65536 + excess
    headers = [(b'content-length', str(size).encode())] if known else []
    scope = {'type':'http', 'method':'POST', 'path':'/infer', 'headers':headers}
    chunks = [{'type':'http.request', 'body':b'x'*n, 'more_body':more}
              for n,more in [(size//2,True),(size-size//2,False)]]
    receive = AsyncMock(side_effect=chunks)
    send = AsyncMock()
    await guard(scope, receive, send)
    if excess:
        application.assert_not_awaited()
        assert send.await_args_list[0].args[0]['status'] == 413
        assert sum(call.args[0]['type'] == 'http.response.start' for call in send.await_args_list) == 1
        if known: receive.assert_not_awaited()
    else:
        application.assert_awaited_once()


@pytest.mark.parametrize('length_header', [True, False])
async def test_multipart_exact_file_cap_and_extra_form_overhead(length_header):
    app = FastAPI()
    app.add_middleware(UploadBodyLimit, max_file_bytes=1024, paths=('/infer',))
    @app.post('/infer')
    async def upload(file: UploadFile=File(...)):
        try:
            data = await file.read(1025)
            from fastapi import HTTPException
            if len(data)>1024: raise HTTPException(413, 'File too large')
            return {'size':len(data)}
        finally: await file.close()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://test') as client:
        for count,status in [(1024,200),(1025,413)]:
            request = client.build_request('POST','/infer', files={'file':('file',b'x'*count)})
            if not length_header:
                await request.aread(); del request.headers['content-length']
            response = await client.send(request)
            assert response.status_code == status
            if status==200: assert response.json()=={'size':1024}
        response = await client.post('/infer', files={'file':('file',b'x'*1024)}, data={'extra':'z'*66000})
        assert response.status_code==413


async def test_non_upload_routes_bypass_guard_and_disconnect_cleans_spool(monkeypatch):
    import upload_limits
    app = AsyncMock()
    guard = UploadBodyLimit(app, 16, ('/infer',))
    scope={'type':'http','method':'GET','path':'/health','headers':[]}
    await guard(scope,AsyncMock(),AsyncMock()); app.assert_awaited_once()
    real = upload_limits.tempfile.SpooledTemporaryFile
    files=[]
    def spool(**kwargs):
        file=real(**kwargs);files.append(file);return file
    monkeypatch.setattr(upload_limits.tempfile,'SpooledTemporaryFile',spool)
    scope.update(method='POST',path='/infer')
    await guard(scope,AsyncMock(return_value={'type':'http.disconnect'}),AsyncMock())
    assert files[0].closed


@pytest.mark.parametrize('worker,function', [('doc_ocr','extract_text'),('asr','transcribe')])
async def test_worker_offload_health_and_cancellation_hold_model_slot(monkeypatch,worker,function):
    entered=threading.Event();release=threading.Event();calls=[]
    def native(data):
        calls.append(data);entered.set();release.wait(3);return {'text':'ok'}
    module=load_module_from_path('bounded_'+worker,'workers/'+worker+'/main.py',
        stubs={'inference':SimpleNamespace(**{function:native,'_load_model':lambda:None})},monkeypatch=monkeypatch)
    def upload():return SimpleNamespace(content_type='application/octet-stream',read=AsyncMock(return_value=b'file'),close=AsyncMock())
    first=asyncio.create_task(module.infer(upload()))
    assert await asyncio.to_thread(entered.wait,1)
    second=asyncio.create_task(module.infer(upload()))
    try:
        assert await asyncio.wait_for(module.health(),0.2)=={'status':'ok'}
        first.cancel()
        await asyncio.sleep(0)
        assert calls==[b'file']
    finally:release.set()
    with pytest.raises(asyncio.CancelledError):await first
    assert await second=={'text':'ok'}
    assert calls==[b'file',b'file']


@pytest.mark.parametrize('worker,function', [('doc_ocr','extract_text'),('asr','transcribe')])
@pytest.mark.parametrize('payload,status', [(b'',400),(b'x'*17,413)])
async def test_worker_file_boundary_closes_upload(monkeypatch,worker,function,payload,status):
    inference=MagicMock()
    module=load_module_from_path('filecap_'+worker,'workers/'+worker+'/main.py',
        stubs={'inference':SimpleNamespace(**{function:inference,'_load_model':lambda:None})},monkeypatch=monkeypatch)
    monkeypatch.setattr(module,'MAX_UPLOAD_BYTES',16)
    file=SimpleNamespace(content_type='application/octet-stream',read=AsyncMock(return_value=payload),close=AsyncMock())
    with pytest.raises(module.HTTPException) as error:await module.infer(file)
    assert error.value.status_code==status
    file.read.assert_awaited_once_with(17);file.close.assert_awaited_once();inference.assert_not_called()

@pytest.mark.parametrize('length_header',[True,False])
async def test_malformed_oversized_multipart_stays_413(length_header):
    app=FastAPI()
    app.add_middleware(UploadBodyLimit,max_file_bytes=16,paths=('/infer',))
    @app.post('/infer')
    async def upload(file:UploadFile=File(...)):pytest.fail('oversized malformed body reached parser')
    body=b'--broken\r\n'+b'x'*65553
    headers={'content-type':'multipart/form-data; boundary=broken'}
    async def chunks():
        yield body[:20];yield body[20:]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://test') as client:
        if length_header:headers['content-length']=str(len(body))
        response=await client.post('/infer',headers=headers,content=chunks())
        assert response.status_code==413
        assert response.json()=={'detail':'Upload body too large'}

async def test_spool_rolls_to_disk_before_large_chunk_write(monkeypatch):
    import upload_limits
    real=upload_limits.tempfile.SpooledTemporaryFile
    observed=[]
    class CheckedSpool:
        def __init__(self,**kwargs):self.file=real(**kwargs)
        def __enter__(self):return self
        def __exit__(self,*args):self.file.close()
        def __getattr__(self,name):return getattr(self.file,name)
        def write(self,data):
            observed.append(self.file._rolled)
            assert self.file._rolled
            return self.file.write(data)
    monkeypatch.setattr(upload_limits.tempfile,'SpooledTemporaryFile',CheckedSpool)
    async def application(scope,receive,send):
        message=await receive();assert len(message['body'])==65536
        message=await receive();assert message['body']==b'x' and not message['more_body']
    guard=UploadBodyLimit(application,65537,('/infer',))
    receive=AsyncMock(return_value={'type':'http.request','body':b'x'*65537,'more_body':False})
    await guard({'type':'http','method':'POST','path':'/infer','headers':[]},receive,AsyncMock())
    assert observed==[True]
