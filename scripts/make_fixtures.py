#!/usr/bin/env python3
"""Generate disposable deterministic plumbing fixtures in a NEW directory."""
import argparse
import hashlib
import json
from pathlib import Path
import wave

from PIL import Image, ImageDraw, __version__ as pillow_version


def generate(output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    for name, size, lines in (
        ('sample_document.jpg', (900, 200), 1),
        ('page_document.png', (1240, 1754), 30),
    ):
        image = Image.new('RGB', size, 'white')
        draw = ImageDraw.Draw(image)
        # Pillow's bundled default font avoids a platform-dependent font path.
        for line in range(lines):
            draw.text((40, 50 + line * 54), 'HELLO', fill='black', font_size=48)
        image.save(output / name)
    with wave.open(str(output / 'sample_audio.wav'), 'wb') as audio:
        audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\0' * 64000)
    metadata = {'generator': 'scripts/make_fixtures.py', 'pillow': pillow_version,
                'generator_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                'fixtures': {}}
    for path in sorted(output.iterdir()):
        entry = {'bytes': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        if path.suffix == '.wav':
            entry.update(format='PCM WAV', sample_rate_hz=16000, channels=1, sample_width_bytes=2,
                         duration_seconds=2, expected='silence; empty transcript; no accuracy claim')
        else:
            with Image.open(path) as image:
                entry.update(format=image.format, dimensions=list(image.size), expected='HELLO')
        metadata['fixtures'][path.name] = entry
    (output / 'manifest.json').write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    return metadata


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, help='new directory; existing directories are refused')
    print(json.dumps(generate(parser.parse_args().output), indent=2))
