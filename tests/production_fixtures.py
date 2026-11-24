"""Deterministic local audio fixture."""
import math
from pathlib import Path
import wave
from manimind.production_quality import text_units

def write_voice(path, text, pitch=220, duration=None):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    sr=16000
    duration=duration if duration is not None else max(.25,text_units(text)/4)
    import struct
    frames=b''.join(struct.pack('<h',int(6000*math.sin(2*math.pi*pitch*i/sr))) for i in range(round(sr*duration)))
    with wave.open(str(path),'wb') as stream:
        stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(sr);stream.writeframes(frames)
    return str(path)

