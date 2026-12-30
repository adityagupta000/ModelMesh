import asyncio
import io
import json
import wave
from concurrent import futures

import grpc
import pytest

from grpc_client import MAX_MSG, call_worker_grpc
import inference_pb2
import inference_pb2_grpc


@pytest.mark.asyncio(scope="session")
async def test_six_mib_wav_payload_traverses_grpc_transport():
    target_size = 6 * 1024 * 1024
    wav_data_size = target_size - 44
    assert wav_data_size % 2 == 0
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00" * wav_data_size)
    payload = buffer.getvalue()
    assert len(payload) == target_size
    assert payload[:4] == b"RIFF" and payload[8:12] == b"WAVE"
    assert len(payload) < MAX_MSG

    class PayloadSizeServicer(inference_pb2_grpc.InferenceWorkerServicer):
        def Predict(self, request, context):
            return inference_pb2.InferenceResponse(
                result_json=json.dumps({"payload_bytes": len(request.payload)}),
                latency_ms=0,
            )

    executor = futures.ThreadPoolExecutor(max_workers=1)
    server = grpc.server(
        executor,
        options=[
            ("grpc.max_send_message_length", MAX_MSG),
            ("grpc.max_receive_message_length", MAX_MSG),
        ],
    )
    inference_pb2_grpc.add_InferenceWorkerServicer_to_server(
        PayloadSizeServicer(), server
    )
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        result = await call_worker_grpc(
            f"127.0.0.1:{port}", "asr", payload
        )
    finally:
        await asyncio.to_thread(lambda: server.stop(0).wait())
        executor.shutdown(wait=True)

    assert result == {"payload_bytes": target_size}

@pytest.fixture
def worker_service(monkeypatch):
    from helpers import load_module_from_path
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from contextlib import contextmanager
    @contextmanager
    def service(worker='asr', inference=None, limit=10485760):
        function='transcribe' if worker=='asr' else 'extract_text'
        infer=inference or MagicMock(return_value={'text':'ok'})
        module=load_module_from_path('grpc_'+worker,'workers/'+worker+'/grpc_server.py',
            stubs={'inference':SimpleNamespace(**{function:infer,'_load_model':MagicMock()})},monkeypatch=monkeypatch)
        module.MAX_UPLOAD_BYTES=limit
        executor=futures.ThreadPoolExecutor(max_workers=4)
        server=grpc.server(executor,options=[('grpc.max_receive_message_length',MAX_MSG),('grpc.max_send_message_length',MAX_MSG)])
        inference_pb2_grpc.add_InferenceWorkerServicer_to_server(module.InferenceWorkerServicer(),server)
        port=server.add_insecure_port('127.0.0.1:0');server.start()
        try:yield f'127.0.0.1:{port}',infer,module
        finally:server.stop(0).wait();executor.shutdown(wait=True)
    return service


@pytest.mark.parametrize('worker',['asr','doc_ocr'])
@pytest.mark.asyncio(scope='session')
async def test_worker_unary_real_transport_limits_and_sanitization(worker_service,worker):
    from fastapi import HTTPException
    from unittest.mock import MagicMock
    with worker_service(worker,limit=16) as (endpoint,infer,module):
        assert await call_worker_grpc(endpoint,worker,b'x'*16)=={'text':'ok'}
        for payload,status in [(b'',400),(b'x'*17,413)]:
            with pytest.raises(HTTPException) as error:await call_worker_grpc(endpoint,worker,payload)
            assert error.value.status_code==status
        assert infer.call_count==1
    with worker_service(worker,inference=MagicMock(side_effect=RuntimeError('PRIVATE http://private C:/secret'))) as (endpoint,infer,module):
        with pytest.raises(HTTPException) as error:await call_worker_grpc(endpoint,worker,b'input')
        assert error.value.status_code==502
        assert error.value.detail=='Inference failed'
    with worker_service(worker,inference=MagicMock(side_effect=ValueError('PRIVATE'))) as (endpoint,infer,module):
        with pytest.raises(HTTPException) as error:await call_worker_grpc(endpoint,worker,b'input')
        assert error.value.status_code==400
        assert error.value.detail=='Invalid input data'


@pytest.mark.asyncio(scope='session')
async def test_asr_two_complete_chunks_stop_after_final(worker_service):
    from grpc_client import stream_worker_grpc
    with worker_service(limit=8) as (endpoint,infer,module):
        async def chunks():
            yield b'abcd',1,False
            yield b'efgh',2,True
            pytest.fail('read after final')
        results=[result async for result in stream_worker_grpc(endpoint,'asr',chunks())]
        assert results==[{'text':'ok','is_final':False,'confidence':0.0},{'text':'ok','is_final':True,'confidence':0.0}]
        assert [call.args[0] for call in infer.call_args_list]==[b'abcd',b'efgh']


@pytest.mark.parametrize('kind',['bytes','empty_final','messages','missing_final','failure'])
@pytest.mark.asyncio(scope='session')
async def test_asr_stream_failures_are_rpc_errors(worker_service,kind):
    from grpc_client import stream_worker_grpc
    from unittest.mock import MagicMock
    from fastapi import HTTPException
    infer=MagicMock(return_value={'text':'ok'})
    if kind=='failure':infer.side_effect=RuntimeError('PRIVATE')
    with worker_service(inference=infer,limit=8) as (endpoint,infer,module):
        module.MAX_STREAM_CHUNKS=2
        async def chunks():
            if kind=='bytes':
                yield b'12345',1,False;yield b'6789',2,True
            elif kind=='empty_final':yield b'',1,True
            elif kind=='messages':
                for index in range(3):yield b'a',index,index==2
            else:yield b'a',1,kind=='failure'
        results=[]
        with pytest.raises(HTTPException) as error:
            async for result in stream_worker_grpc(endpoint,'asr',chunks()):results.append(result)
        assert error.value.status_code==({'bytes':413,'empty_final':400,'messages':413,'missing_final':400,'failure':502}[kind])
        assert not any(result['is_final'] for result in results)
        assert 'PRIVATE' not in str(results)+str(error.value.detail)


@pytest.mark.asyncio(scope='session')
async def test_unavailable_grpc_maps_controlled_error():
    from fastapi import HTTPException
    import socket
    with socket.socket() as bound:
        bound.bind(('127.0.0.1',0));port=bound.getsockname()[1]
    with pytest.raises(HTTPException) as error:await call_worker_grpc(f'127.0.0.1:{port}','asr',b'input')
    assert error.value.status_code==503
    assert error.value.detail=='Inference service unavailable'

@pytest.mark.asyncio(scope='session')
async def test_grpc_deadline_prevents_waiting_model_start(worker_service):
    import threading
    entered=threading.Event();release=threading.Event();finished=threading.Event();calls=[]
    def busy(data):
        calls.append(data);entered.set()
        try:release.wait(3);return {'text':'ok'}
        finally:finished.set()
    with worker_service(inference=busy) as (endpoint,infer,module):
        async with grpc.aio.insecure_channel(endpoint) as channel:
            stub=inference_pb2_grpc.InferenceWorkerStub(channel)
            first=stub.Predict(inference_pb2.InferenceRequest(payload=b'first'),timeout=0.1)
            try:
                assert await asyncio.to_thread(entered.wait,1)
                with pytest.raises(grpc.aio.AioRpcError) as error:await first
                assert error.value.code()==grpc.StatusCode.DEADLINE_EXCEEDED
                with pytest.raises(grpc.aio.AioRpcError) as error:
                    await stub.Predict(inference_pb2.InferenceRequest(payload=b'second'),timeout=0.1)
                assert error.value.code()==grpc.StatusCode.DEADLINE_EXCEEDED
                assert calls==[b'first']
                assert not finished.is_set()  # Cancellation does not stop native work.
            finally:release.set()
            assert await asyncio.to_thread(finished.wait,1)
    assert calls==[b'first']
