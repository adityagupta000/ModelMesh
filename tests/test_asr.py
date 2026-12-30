"""
Unit tests for the ASR worker inference function.
These run without Docker or a downloaded Whisper model.
"""

import io
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from helpers import load_module_from_path


def _make_silence_wav() -> bytes:
    """Generate a minimal valid WAV file (one second of silence)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 16000)
    return buf.getvalue()


@pytest.fixture
def asr_module(monkeypatch):
    whisper_stub = MagicMock()
    module = load_module_from_path(
        "asr_inference",
        "workers/asr/inference.py",
        stubs={"whisper": whisper_stub},
        monkeypatch=monkeypatch,
    )
    # Unit models remain substituted; real ffprobe/model calls run in smoke images.
    import subprocess
    module.subprocess = SimpleNamespace(
        run=MagicMock(return_value=SimpleNamespace(stdout=b'{"streams":[{"duration":"1"}]}')),
        SubprocessError=subprocess.SubprocessError,
    )
    return module, whisper_stub


def test_transcribe_returns_text(asr_module):
    module, whisper_stub = asr_module
    mock_model = MagicMock()
    mock_model.transcribe.return_value = {"text": " hello world"}
    whisper_stub.load_model.return_value = mock_model

    assert module.transcribe(_make_silence_wav()) == {"text": " hello world"}


def test_transcribe_empty_audio(asr_module):
    module, whisper_stub = asr_module
    mock_model = MagicMock()
    mock_model.transcribe.return_value = {"text": ""}
    whisper_stub.load_model.return_value = mock_model

    assert module.transcribe(_make_silence_wav()) == {"text": ""}


def test_invalid_audio_decode_runtime_becomes_permanent_input_error(asr_module):
    module, whisper_stub = asr_module
    mock_model = MagicMock()
    mock_model.transcribe.side_effect = RuntimeError(
        "Failed to load audio: invalid input"
    )
    whisper_stub.load_model.return_value = mock_model

    with pytest.raises(ValueError, match="Invalid audio data"):
        module.transcribe(b"not a wav file")


def test_unrelated_model_runtime_error_is_not_reclassified(asr_module):
    module, whisper_stub = asr_module
    mock_model = MagicMock()
    mock_model.transcribe.side_effect = RuntimeError("model execution failed")
    whisper_stub.load_model.return_value = mock_model

    with pytest.raises(RuntimeError, match="model execution failed"):
        module.transcribe(_make_silence_wav())


@pytest.mark.asyncio(scope="session")
async def test_asr_http_endpoint_returns_400_for_invalid_audio(monkeypatch):
    inference_stub = SimpleNamespace(
        transcribe=MagicMock(side_effect=ValueError("Invalid audio data")),
        _load_model=MagicMock(),
    )
    worker = load_module_from_path(
        "asr_http_worker",
        "workers/asr/main.py",
        stubs={"inference": inference_stub},
        monkeypatch=monkeypatch,
    )
    upload = SimpleNamespace(
        content_type="audio/wav",
        read=AsyncMock(return_value=b"not a wav file"),
        close=AsyncMock(),
    )

    with pytest.raises(HTTPException) as exc:
        await worker.infer(upload)

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid audio data"

@pytest.mark.parametrize('duration,accepted',[('300',True),('300.0001',False)])
def test_audio_duration_boundary_before_model(asr_module,monkeypatch,duration,accepted):
    module,whisper=asr_module
    module.subprocess.run.return_value.stdout=('{"streams":[{"duration":"'+duration+'"}]}').encode()
    if accepted:module.transcribe(_make_silence_wav());whisper.load_model.assert_called_once()
    else:
        with pytest.raises(ValueError,match='duration limit'):module.transcribe(_make_silence_wav())
        whisper.load_model.assert_not_called()
    args=module.subprocess.run.call_args.args[0]
    assert args[0]=='ffprobe' and '-protocol_whitelist' in args
    assert module.subprocess.run.call_args.kwargs['timeout']==10


@pytest.mark.parametrize('samples,accepted',[(16000,True),(16001,False),(0,False)])
def test_missing_duration_bounded_decode(asr_module,monkeypatch,samples,accepted):
    module,whisper=asr_module
    monkeypatch.setattr(module,'MAX_AUDIO_SECONDS',1)
    module.subprocess.run.side_effect=[SimpleNamespace(stdout=b'{"streams":[{}]}'),SimpleNamespace(stdout=b'\0'*(samples*2))]
    if accepted:module.transcribe(_make_silence_wav())
    else:
        with pytest.raises(ValueError):module.transcribe(_make_silence_wav())
        whisper.load_model.assert_not_called()
    args=module.subprocess.run.call_args.args[0]
    assert args[0]=='ffmpeg' and args[args.index('-t')+1]==str(16001/16000)
    assert '-nostdin' in args and args[-1]=='pipe:1'


def test_audio_write_failure_and_runtime_cleanup(asr_module,monkeypatch,tmp_path):
    module,whisper=asr_module
    paths=[]
    real=module.tempfile.NamedTemporaryFile
    def tempfile(**kwargs):
        f=real(dir=tmp_path,**kwargs);paths.append(f.name);return f
    monkeypatch.setattr(module.tempfile,'NamedTemporaryFile',tempfile)
    whisper.load_model.return_value.transcribe.side_effect=RuntimeError('model failed')
    with pytest.raises(RuntimeError):module.transcribe(_make_silence_wav())
    from pathlib import Path
    assert paths and all(not Path(p).exists() for p in paths)
    class FailedWrite:
        def __init__(self):self.file=real(dir=tmp_path,suffix='.wav',delete=False);self.name=self.file.name;paths.append(self.name)
        def __enter__(self):return self
        def __exit__(self,*args):self.file.close()
        def write(self,data):raise OSError('disk write failed')
    monkeypatch.setattr(module.tempfile,'NamedTemporaryFile',lambda **kwargs:FailedWrite())
    with pytest.raises(OSError):module.transcribe(_make_silence_wav())
    assert all(not Path(p).exists() for p in paths)


def test_genuine_audio_decode_error_remains_permanent(asr_module):
    module,whisper=asr_module
    whisper.load_model.return_value.transcribe.side_effect=RuntimeError('Failed to load audio: PRIVATE')
    with pytest.raises(ValueError,match='Invalid audio data'):module.transcribe(_make_silence_wav())
    whisper.load_model.return_value.transcribe.assert_called_once()
