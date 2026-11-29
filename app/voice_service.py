"""Sarvam AI client: saaras STT (translate mode), bulbul TTS, Sarvam Translate.

Design rules
  * The key lives only on the server (env var or runtime setting) and is never
    returned to the browser.
  * No key -> every call returns {"status": "key_not_set", ...} (HTTP 200), and
    the browser falls back to its own speech engine.
  * Sarvam has renamed models and parameters between releases, so each call
    tries the configured model and then a known fallback.
"""
from __future__ import annotations

import io
import json
import logging
import os
import wave
from array import array
from typing import Dict, List, Optional, Tuple

import httpx

log = logging.getLogger("wardguard.sarvam")
BASE = "https://api.sarvam.ai"
# Documented defaults (docs.sarvam.ai, Nov 2026). Speakers are model-specific: a v3 name is a 400 on v4-flash.
DEFAULT_SPEAKER = {"bulbul:v4-flash": "shubh_enhi_ads", "bulbul:v3": "shubh"}
KEY_NOT_SET = {"status": "key_not_set", "message": "Sarvam API key not set — using local browser voice fallback."}

STT_KEYTERMS = ["NEWS2", "qSOFA", "GCS", "SpO2", "room air", "guarding", "rigidity", "distension", "free fluid",
                "clammy", "DVT", "calf swelling", "NG tube", "drain output", "oliguria", "AKI", "ISBAR"]

# Languages Sarvam accepts as BCP-47 codes. Hinglish is spoken back in Hindi.
SARVAM_LANGS = {"en-IN", "hi-IN", "kn-IN", "ta-IN", "te-IN", "mr-IN", "bn-IN", "gu-IN", "ml-IN", "pa-IN", "od-IN"}

_runtime_key: Optional[str] = None


def real_secret(value: Optional[str]) -> Optional[str]:
    """Treat empty values and .env.example placeholders (e.g. 'your_sarvam_api_key_here') as 'key not set',
    so a judge who copies .env.example unchanged still gets clean zero-key mode."""
    v = (value or "").strip()
    if not v or v.lower().startswith(("your_", "your-", "<", "changeme", "xxx")) or v.lower().endswith("_here"):
        return None
    return v


def set_runtime_key(key: Optional[str]) -> None:
    global _runtime_key
    _runtime_key = real_secret(key)


def api_key() -> Optional[str]:
    return _runtime_key or real_secret(os.environ.get("SARVAM_API_KEY"))


def key_source() -> Optional[str]:
    if _runtime_key:
        return "runtime"
    return "env" if real_secret(os.environ.get("SARVAM_API_KEY")) else None


def stt_model() -> str:
    return os.environ.get("SARVAM_STT_MODEL") or "saaras:v4"


def tts_model() -> str:
    return os.environ.get("SARVAM_TTS_MODEL") or "bulbul:v4-flash"


def translate_model() -> str:
    return os.environ.get("SARVAM_TRANSLATE_MODEL") or "sarvam-translate:v1"


def tts_lang(language: str) -> str:
    return "hi-IN" if language == "codemix" else language if language in SARVAM_LANGS else "en-IN"


def _headers(key: str) -> Dict[str, str]:
    return {"api-subscription-key": key}


def _err(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        msg = body.get("error", {}).get("message") if isinstance(body.get("error"), dict) else body.get("message") or body
    except Exception:
        msg = resp.text[:200]
    return f"HTTP {resp.status_code}: {msg}"


# Sarvam's real-time STT rejects audio longer than 30 s, so longer turns are cut into pieces.
STT_MAX_SECONDS = 25
STT_SEARCH_SECONDS = 5  # look for a pause in the last 5 s before each cut


def split_wav(audio: bytes, max_seconds: int = STT_MAX_SECONDS, search_seconds: int = STT_SEARCH_SECONDS) -> List[bytes]:
    """Split a 16-bit PCM WAV into pieces of at most max_seconds, cutting at the quietest
    100 ms in the search window so words are not chopped in half. Non-WAV audio and short
    clips are returned unchanged as a single piece."""
    try:
        with wave.open(io.BytesIO(audio)) as w:
            rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
            frames = w.readframes(w.getnframes())
    except (wave.Error, EOFError):
        return [audio]
    total = len(frames) // (ch * width)
    limit = rate * max_seconds
    if total <= limit or width != 2:
        return [audio]
    samples = array("h", frames)
    if ch > 1:
        samples = samples[::ch]
        ch = 1
    win = max(1, rate // 10)
    cuts, start = [], 0
    while total - start > limit:
        lo, hi = start + limit - rate * search_seconds, start + limit
        best, best_energy = hi, None
        for i in range(lo, hi - win + 1, win):
            e = sum(abs(x) for x in samples[i:i + win])
            if best_energy is None or e < best_energy:
                best, best_energy = i + win // 2, e
        cuts.append((start, best))
        start = best
    cuts.append((start, total))
    out = []
    for a, b in cuts:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(samples[a:b].tobytes())
        out.append(buf.getvalue())
    return out


async def speech_to_text(audio: bytes, filename: str, content_type: str, language: str) -> Dict:
    key = api_key()
    if not key:
        return dict(KEY_NOT_SET)
    pieces = split_wav(audio)
    texts, result = [], {}
    async with httpx.AsyncClient(timeout=30) as client:
        for piece in pieces:
            result = await _stt_one(client, key, piece, filename, content_type, language)
            if result["status"] != "ok":
                return result
            texts.append(result["transcript"].strip())
    result["transcript"] = " ".join(t for t in texts if t)
    result["pieces"] = len(pieces)
    return result


async def _stt_one(client: httpx.AsyncClient, key: str, audio: bytes, filename: str, content_type: str, language: str) -> Dict:
    models = list(dict.fromkeys([stt_model(), "saaras:v3"]))
    last = ""
    for model in models:
        # translate mode returns English whatever was spoken. Doctors code-mix, so let Sarvam
        # auto-detect ("unknown") unless a specific Indian language is selected in the UI.
        base = {"model": model, "mode": "translate",
                "language_code": language if language in SARVAM_LANGS and language != "en-IN" else "unknown"}
        # keyterms (saaras:v4 only) boosts clinical vocabulary; retry without it if the API rejects it.
        extras = [{"keyterms": json.dumps(STT_KEYTERMS)}, {}] if model.startswith("saaras:v4") else [{}]
        for extra in extras:
            r = await client.post(f"{BASE}/speech-to-text", headers=_headers(key),
                                  data={**base, **extra}, files={"file": (filename, audio, content_type)})
            if r.status_code == 200:
                j = r.json()
                return {"status": "ok", "transcript": j.get("transcript", ""), "model": model,
                        "detected_language": j.get("language_code")}
            last = _err(r)
            log.warning("Sarvam STT %s %s failed: %s", model, "with keyterms" if extra else "", last)
            if r.status_code in (401, 403, 429):
                return {"status": "error", "message": last}
    return {"status": "error", "message": last}


async def translate(text: str, target: str) -> Dict:
    key = api_key()
    if not key:
        return dict(KEY_NOT_SET)
    target = tts_lang(target)
    if target == "en-IN":
        return {"status": "ok", "translated_text": text}
    last = ""
    async with httpx.AsyncClient(timeout=30) as client:
        for model in dict.fromkeys([translate_model(), "mayura:v1"]):
            r = await client.post(f"{BASE}/translate", headers=_headers(key), json={
                "input": text[:1900], "source_language_code": "en-IN", "target_language_code": target, "model": model})
            if r.status_code == 200:
                return {"status": "ok", "translated_text": r.json().get("translated_text", text), "model": model}
            last = _err(r)
            log.warning("Sarvam Translate %s failed: %s", model, last)
            if r.status_code in (401, 403, 429):
                break
    return {"status": "error", "message": last}


async def text_to_speech(text: str, language: str) -> Dict:
    key = api_key()
    if not key:
        return dict(KEY_NOT_SET)
    lang = tts_lang(language)
    last = ""
    async with httpx.AsyncClient(timeout=30) as client:
        for model, speaker in tts_attempts(tts_model(), os.environ.get("SARVAM_TTS_SPEAKER")):
            body = tts_body(text, lang, model, speaker)
            r = await client.post(f"{BASE}/text-to-speech", headers=_headers(key), json=body)
            if r.status_code == 200:
                audios = r.json().get("audios") or []
                if audios:
                    return {"status": "ok", "audio_base64": audios[0], "format": "wav", "model": model,
                            "speaker": speaker, "language": lang}
                last = "empty audio"
                continue
            last = _err(r)
            log.warning("Sarvam TTS %s speaker=%s failed: %s", model, speaker, last)
            if r.status_code in (401, 403, 429):
                break
    return {"status": "error", "message": last}


def tts_attempts(model: str, speaker_env: Optional[str]) -> List[Tuple[str, Optional[str]]]:
    """Configured model + speaker first, then that model's documented default speaker, then bulbul:v3."""
    out: List[Tuple[str, Optional[str]]] = []
    if (speaker_env or "").strip():
        out.append((model, speaker_env.strip()))
    out.append((model, DEFAULT_SPEAKER.get(model)))
    out.append(("bulbul:v3", DEFAULT_SPEAKER["bulbul:v3"]))
    return list(dict.fromkeys(out))


def tts_body(text: str, lang: str, model: str, speaker: Optional[str]) -> Dict:
    """Request body as documented: text (<= 2500 chars), language_code (required), model, speaker."""
    body = {"text": text[:2500], "language_code": lang, "model": model}
    if speaker:
        body["speaker"] = speaker
    return body
