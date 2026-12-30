import os
import tempfile
import threading
import whisper
import json
import math
import subprocess

_model = None
_lock = threading.Lock()
_execution_lock = threading.Lock()
MAX_AUDIO_SECONDS = float(os.getenv('MAX_AUDIO_SECONDS', '300'))
PROBE_TIMEOUT = 10


def _load_model():
    global _model
    with _lock:
        if _model is None:
            model_size = os.getenv("WHISPER_MODEL", "tiny")
            _model = whisper.load_model(model_size)
    return _model


def _validate_audio(path):
    try:
        probe = subprocess.run(
            ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
             '-select_streams', 'a:0', '-show_entries', 'stream=duration:format=duration',
             '-of', 'json', path], capture_output=True, timeout=PROBE_TIMEOUT, check=True,
        )
        metadata = json.loads(probe.stdout)
        if not metadata.get('streams'):
            raise ValueError('Invalid audio data')
        durations = [entry.get('duration') for entry in metadata['streams']]
        durations.append(metadata.get('format', {}).get('duration'))
        known = []
        for value in durations:
            try:
                duration = float(value)
            except (ValueError, TypeError):
                continue
            if math.isfinite(duration) and duration > 0:
                known.append(duration)
        if known:
            if max(known) > MAX_AUDIO_SECONDS:
                raise ValueError('Audio duration limit exceeded')
            return
        # A bounded decode verifies unknown duration without truncating accepted
        # audio: the extra sample distinguishes exact-limit from oversized input.
        samples = int(MAX_AUDIO_SECONDS * 16000)
        decoded = subprocess.run(
            ['ffmpeg', '-v', 'error', '-nostdin', '-protocol_whitelist', 'file,pipe',
             '-i', path, '-map', '0:a:0', '-ac', '1', '-ar', '16000',
             '-t', str((samples + 1) / 16000), '-f', 's16le', 'pipe:1'],
            capture_output=True, timeout=PROBE_TIMEOUT, check=True,
        ).stdout
        if len(decoded) > samples * 2:
            raise ValueError('Audio duration limit exceeded')
        if not decoded:
            raise ValueError('Invalid audio data')
    except (subprocess.SubprocessError, json.JSONDecodeError):
        raise ValueError('Invalid audio data') from None


def transcribe(audio_bytes: bytes) -> dict:
    # None of the supported encoded audio containers has a complete header and
    # audio frame in fewer than 16 bytes. Reject truncated data before probing.
    if len(audio_bytes) < 16:
        raise ValueError('Invalid audio data')
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
            tmp_path = f.name
            f.write(audio_bytes)
        _validate_audio(tmp_path)
        with _execution_lock:
            result = _load_model().transcribe(tmp_path)
    except RuntimeError as exc:
        if str(exc).startswith("Failed to load audio"):
            raise ValueError("Invalid audio data") from exc
        raise
    finally:
        if tmp_path is not None:
            os.unlink(tmp_path)
    return {"text": result["text"]}
