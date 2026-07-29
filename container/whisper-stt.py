#!/usr/bin/env python3
"""Whisper STT service - transcribes audio the phone records.

The phone captures with getUserMedia + MediaRecorder and POSTs the audio blob
(proxied through the channel server, which holds the token gate). We transcribe
with faster-whisper and return plain text.

This is the ear that finally works on iOS: getUserMedia coexists with audio
playback, unlike the browser's webkitSpeechRecognition, which goes permanently
deaf after any sound plays. Loopback-only; the channel server is the front door.
"""
import logging
import tempfile

from faster_whisper import WhisperModel
from flask import Flask, Response, request

MODEL = "base.en"
MODEL_DIR = "/opt/whisper/models"

logging.getLogger("werkzeug").setLevel(logging.WARNING)
model = WhisperModel(MODEL, device="cpu", compute_type="int8", download_root=MODEL_DIR)
app = Flask(__name__)


@app.post("/stt")
def stt() -> Response:
    data = request.get_data()
    if not data:
        return Response("", mimetype="text/plain")
    # iOS Safari's MediaRecorder emits mp4/AAC; Chrome emits webm/Opus. PyAV
    # (a faster-whisper dep) bundles ffmpeg, so it decodes either straight off
    # disk with no conversion.
    with tempfile.NamedTemporaryFile(suffix=".bin") as f:
        f.write(data)
        f.flush()
        segments, _ = model.transcribe(
            f.name, language="en", vad_filter=True, beam_size=1
        )
        text = " ".join(s.text.strip() for s in segments).strip()
    return Response(text, mimetype="text/plain; charset=utf-8")


@app.get("/health")
def health() -> Response:
    return Response("ok", mimetype="text/plain")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8792, threaded=True)
