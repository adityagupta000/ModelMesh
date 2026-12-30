import asyncio
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, UploadFile, File, HTTPException
from upload_limits import UploadBodyLimit
from inference import transcribe, _load_model

AUDIO_MIME_TYPES = {
    "audio/wav", "audio/wave", "audio/x-wav",
    "audio/mpeg", "audio/mp3", "audio/ogg",
    "audio/webm", "audio/flac", "audio/x-flac",
    "application/octet-stream",
}

@asynccontextmanager
async def lifespan(app):
    await asyncio.to_thread(_load_model)
    yield


app = FastAPI(title='ASR Worker', version='1.0.0', lifespan=lifespan)
MAX_UPLOAD_BYTES = int(os.getenv('MAX_UPLOAD_BYTES', '10485760'))
app.add_middleware(UploadBodyLimit, max_file_bytes=MAX_UPLOAD_BYTES, paths=('/infer',))
_model_slot = asyncio.Semaphore(1)


@app.post('/infer')
async def infer(file: UploadFile = File(...)):
    try:
        if file.content_type and file.content_type not in AUDIO_MIME_TYPES:
            raise HTTPException(400, 'Unsupported audio content type')
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, 'File too large')
        if not data:
            raise HTTPException(400, 'Invalid audio data')
    finally:
        await file.close()
    async with _model_slot:
        task = asyncio.create_task(asyncio.to_thread(transcribe, data))
        try:
            return await asyncio.shield(task)
        except ValueError:
            raise HTTPException(400, 'Invalid audio data') from None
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
