import asyncio
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, UploadFile, File, HTTPException
from upload_limits import UploadBodyLimit
from inference import extract_text

app = FastAPI(title='Document OCR Worker', version='1.0.0')
MAX_UPLOAD_BYTES = int(os.getenv('MAX_UPLOAD_BYTES', '10485760'))
app.add_middleware(UploadBodyLimit, max_file_bytes=MAX_UPLOAD_BYTES, paths=('/infer',))
_model_slot = asyncio.Semaphore(1)


@app.post('/infer')
async def infer(file: UploadFile = File(...)):
    try:
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, 'File too large')
        if not data:
            raise HTTPException(400, 'Invalid image data')
    finally:
        await file.close()
    async with _model_slot:
        task = asyncio.create_task(asyncio.to_thread(extract_text, data))
        try:
            return await asyncio.shield(task)
        except ValueError:
            raise HTTPException(400, 'Invalid image data') from None
        except Exception:
            raise HTTPException(500, 'Inference failed') from None
        finally:
            # Cancellation cannot kill native inference; retain the slot until
            # it ends so a disconnected request cannot multiply model calls.
            if not task.done():
                try:
                    await asyncio.shield(task)
                except Exception:
                    pass


@app.get('/health')
async def health():
    return {'status': 'ok'}
