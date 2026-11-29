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

import os
from typing import Dict, List, Optional, Tuple

import httpx

BASE = "https://api.sarvam.ai"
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


async def speech_to_text(audio: bytes, filename: str, content_type: str, language: str) -> Dict:
    key = api_key()
    if not key:
        return dict(KEY_NOT_SET)
    models = list(dict.fromkeys([stt_model(), "saaras:v3"]))
    last = ""
    async with httpx.AsyncClient(timeout=30) as client:
        for model in models:
            base = {"model": model, "mode": "translate"}
            if language in SARVAM_LANGS:
                base["language_code"] = language
            # First try with clinical vocabulary hints; retry plain if the API rejects the extra field.
            for extra in ({"prompt": "Clinical ward round. Terms: " + ", ".join(STT_KEYTERMS)}, {}):
                r = await client.post(f"{BASE}/speech-to-text", headers=_headers(key),
                                      data={**base, **extra}, files={"file": (filename, audio, content_type)})
                if r.status_code == 200:
                    j = r.json()
                    return {"status": "ok", "transcript": j.get("transcript", ""), "model": model,
                            "detected_language": j.get("language_code")}
                last = _err(r)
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
            if r.status_code in (401, 403, 429):
                break
    return {"status": "error", "message": last}


async def text_to_speech(text: str, language: str) -> Dict:
    key = api_key()
    if not key:
        return dict(KEY_NOT_SET)
    lang = tts_lang(language)
    speaker = os.environ.get("SARVAM_TTS_SPEAKER") or None
    attempts: List[Tuple[str, str]] = [(tts_model(), "target_language_code"), (tts_model(), "language_code"),
                                      ("bulbul:v3", "target_language_code")]
    last = ""
    async with httpx.AsyncClient(timeout=30) as client:
        for model, lang_field in dict.fromkeys(attempts):
            body = {"text": text[:1500], lang_field: lang, "model": model}
            if speaker:
                body["speaker"] = speaker
            r = await client.post(f"{BASE}/text-to-speech", headers=_headers(key), json=body)
            if r.status_code == 200:
                audios = r.json().get("audios") or []
                if audios:
                    return {"status": "ok", "audio_base64": audios[0], "format": "wav", "model": model, "language": lang}
                last = "empty audio"
                continue
            last = _err(r)
            if r.status_code in (401, 403, 429):
                break
    return {"status": "error", "message": last}
