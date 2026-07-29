#!/usr/bin/env python3
"""Kokoro TTS service - natural speech on CPU, no cloud, no API key.

The channel server proxies /tts here and streams the WAV to the phone, which
plays it instead of the browser's robotic speechSynthesis voice.

Loopback-only: the channel server is the single front door, and it holds the
token gate. Nothing here should be reachable from outside the container.
"""
import io
import logging
import re

import soundfile as sf
from flask import Flask, Response, request
from kokoro_onnx import Kokoro

MODEL = "/opt/kokoro/models/kokoro-v1.0.onnx"
VOICES = "/opt/kokoro/models/voices-v1.0.bin"
DEFAULT_VOICE = "af_heart"
MAX_CHARS = 2000

logging.getLogger("werkzeug").setLevel(logging.WARNING)
kokoro = Kokoro(MODEL, VOICES)
app = Flask(__name__)


def spoken_form(text: str) -> str:
    """Strip what sounds terrible read aloud: markdown, code fences, long paths."""
    text = re.sub(r"```.*?```", " code block ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"[*_#>]+", "", text)
    text = re.sub(r"(/[\w.-]+){3,}", " that path ", text)
    return re.sub(r"\s+", " ", text).strip()[:MAX_CHARS]


@app.get("/tts")
def tts() -> Response:
    text = spoken_form(request.args.get("text", ""))
    if not text:
        return Response(status=400)
    voice = request.args.get("voice", DEFAULT_VOICE)
    try:
        speed = min(max(float(request.args.get("speed", 1.1)), 0.5), 2.0)
    except ValueError:
        speed = 1.1

    samples, rate = kokoro.create(text, voice=voice, speed=speed, lang="en-us")
    buf = io.BytesIO()
    sf.write(buf, samples, rate, format="WAV")
    return Response(
        buf.getvalue(),
        mimetype="audio/wav",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/health")
def health() -> Response:
    return Response("ok", mimetype="text/plain")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8791, threaded=True)
