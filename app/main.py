"""WardGuard FastAPI application: REST API, voice proxy, PDF stream, static UI."""
from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from . import clinical_engine as engine
from . import database as db
from . import voice_service as voice
from .pdf_generator import build_discharge_pdf, payload_hash
from .schemas import RANGES, BedRequest, ClinicalFields, ConfirmRequest, KeyRequest, TTSRequest, TurnRequest

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="WardGuard", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

# In-progress rounds (turns 1-2) live in memory until the doctor says "confirm".
_drafts: Dict[str, Dict] = {}
_drafts_lock = threading.Lock()


# ------------------------------------------------------------------ pages

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/dashboard", include_in_schema=False)
def dashboard():
    return FileResponse(STATIC / "dashboard.html")


# ------------------------------------------------------------------ config

@app.get("/api/config/status")
def config_status():
    return {
        "sarvam_configured": voice.api_key() is not None,
        "gemini_configured": voice.real_secret(os.environ.get("GEMINI_API_KEY")) is not None,
        "sarvam_key_source": voice.key_source(),
        "stt_model": voice.stt_model(),
        "tts_model": voice.tts_model(),
        "translate_model": voice.translate_model(),
    }


@app.post("/api/config/sarvam-key")
def set_sarvam_key(req: KeyRequest):
    voice.set_runtime_key(req.api_key)
    return config_status()


@app.delete("/api/config/sarvam-key")
def clear_sarvam_key():
    voice.set_runtime_key(None)
    return config_status()


# ------------------------------------------------------------------ beds / board

@app.get("/api/beds")
def beds():
    return db.list_beds()


@app.get("/api/beds/{bed_id}")
def bed_detail(bed_id: str):
    bed = db.get_bed(bed_id)
    if not bed:
        raise HTTPException(404, "Unknown bed")
    entry = db.latest_entry(bed_id)
    return {"bed": bed, "latest_entry": entry, "draft": _public_draft(bed_id),
            "escalations": db.list_escalations(bed_id)[:5]}


@app.get("/api/escalations")
def escalations(bed_id: Optional[str] = None):
    return db.list_escalations(bed_id)


@app.post("/api/escalations/{escalation_id}/ack")
def ack(escalation_id: int):
    if not db.acknowledge(escalation_id):
        raise HTTPException(404, "Escalation not found or already acknowledged")
    return {"status": "acknowledged", "escalation_id": escalation_id}


@app.get("/api/audit")
def audit(limit: int = 50):
    return db.list_audit(min(max(limit, 1), 500))


@app.get("/api/db/version")
def version():
    return {"version": db.get_version()}


@app.get("/api/db/snapshot")
def snapshot(since: Optional[int] = None):
    v = db.get_version()
    if since is not None and since == v:
        return {"version": v, "changed": False}
    return {"version": v, "changed": True, "tables": db.snapshot()}


@app.post("/api/demo/reset")
def demo_reset():
    with _drafts_lock:
        _drafts.clear()
    db.reset_demo()
    return {"status": "reset", "beds": db.list_beds()}


@app.get("/api/demo/scripts")
def demo_scripts():
    return engine.DEMO_SCRIPTS


# ------------------------------------------------------------------ voice rounds

def _public_draft(bed_id: str) -> Optional[Dict]:
    d = _drafts.get(bed_id)
    if not d:
        return None
    return {k: d[k] for k in ("scenario", "fields", "transcripts", "status")}


def _rejection_talkback(err: ValidationError, merged: Dict) -> (str, List[Dict]):
    errors = []
    for e in err.errors():
        loc = e["loc"][0] if e["loc"] else None
        if loc in RANGES:
            label, lo, hi = RANGES[loc]
            errors.append({"field": loc, "value": merged.get(loc), "rule": f"must be {lo}–{hi}"})
        elif not loc and merged.get("systolic_bp") is not None:
            errors.append({"field": "blood_pressure", "value": f"{merged['systolic_bp']}/{merged.get('diastolic_bp')}",
                           "rule": "systolic must be greater than diastolic"})
        else:
            errors.append({"field": str(loc), "value": merged.get(loc) if loc else None, "rule": e["msg"]})
    first = errors[0]
    if first["field"] == "blood_pressure":
        s, d = first["value"].split("/")
        msg = (f"I heard blood pressure {s} by {d}. Systolic must be higher than diastolic, so this is not possible. "
               "Please repeat the blood pressure.")
    elif first["field"] in RANGES:
        label, lo, hi = RANGES[first["field"]]
        msg = (f"I heard {label} {first['value']}, which is not physiologically possible. "
               f"Please repeat the {label}.")
    else:
        msg = "One of the values was not valid. Please repeat that turn."
    return msg, errors


def _turn_response(status: str, bed_id: str, talkback: str, **extra) -> Dict:
    return {"status": status, "bed_id": bed_id, "talkback": talkback, **extra}


@app.post("/api/rounds/turn")
def round_turn(req: TurnRequest):
    bed = db.get_bed(req.bed_id)
    if not bed:
        raise HTTPException(404, "Unknown bed")
    text = req.transcript.strip()
    if bed["status"] == "DISCHARGED":
        return _turn_response("error", req.bed_id, f"Bed {req.bed_id} has already been discharged. Press Reset Demo to run it again.")

    with _drafts_lock:
        draft = _drafts.get(req.bed_id)
        if draft and draft["scenario"] != req.scenario_mode:
            draft = None
        if draft is None:
            draft = {"scenario": req.scenario_mode, "fields": {}, "transcripts": [], "status": "collecting", "assessment": None}

        if engine.is_cancel(text):
            _drafts.pop(req.bed_id, None)
            return _turn_response("cancelled", req.bed_id, f"Draft cleared for Bed {req.bed_id}. Start the round again.")

        if engine.is_confirm(text):
            if draft["status"] == "awaiting_confirm":
                return _do_confirm(bed, draft, voice_confirmed=True)
            return _turn_response("need_more", req.bed_id, f"Nothing to confirm yet for Bed {req.bed_id}. Please finish the round first.",
                                  missing=engine.missing_fields(req.scenario_mode, draft["fields"]), fields=draft["fields"])

        parsed = engine.parse_transcript(text, req.scenario_mode)
        if parsed.mentioned_bed and parsed.mentioned_bed != req.bed_id:
            msg = f"You said Bed {parsed.mentioned_bed}, but Bed {req.bed_id} is open. Nothing was recorded. Please select the right bed."
            db.log_rejection(req.bed_id, {"reason": "bed_mismatch", "heard_bed": parsed.mentioned_bed, "transcript": text})
            return _turn_response("rejected", req.bed_id, msg, errors=[{"field": "bed_id", "value": parsed.mentioned_bed, "rule": "must match open bed"}])

        if not parsed.fields and not parsed.negated_abdomen:
            return _turn_response("no_fields", req.bed_id, f"I didn't catch any clinical values for Bed {req.bed_id}. Please repeat.",
                                  fields=draft["fields"], missing=engine.missing_fields(req.scenario_mode, draft["fields"]))

        merged = {**draft["fields"], **{k: v for k, v in parsed.fields.items() if k != "abdomen_flags"}}
        flags = (set(draft["fields"].get("abdomen_flags", [])) | set(parsed.fields.get("abdomen_flags", []))) - set(parsed.negated_abdomen)
        merged["abdomen_flags"] = sorted(flags)
        try:
            valid = ClinicalFields.model_validate(merged).model_dump()
        except ValidationError as err:
            msg, errors = _rejection_talkback(err, merged)
            log_id = db.log_rejection(req.bed_id, {"scenario": req.scenario_mode, "transcript": text, "errors": errors,
                                                   "parsed": parsed.fields})
            return _turn_response("rejected", req.bed_id, msg, errors=errors, parsed=parsed.fields, log_id=log_id,
                                  fields=draft["fields"])

        draft["fields"] = {k: v for k, v in valid.items() if v not in (None, [])} | {"abdomen_flags": valid["abdomen_flags"]}
        draft["transcripts"].append(text)
        missing = engine.missing_fields(req.scenario_mode, draft["fields"])
        if missing:
            draft["status"] = "collecting"
            draft["assessment"] = None
            _drafts[req.bed_id] = draft
            return _turn_response("need_more", req.bed_id, engine.missing_question(req.bed_id, missing),
                                  parsed=parsed.fields, fields=draft["fields"], missing=missing)

        a = engine.assess(draft["fields"], req.scenario_mode, bed)
        draft["assessment"] = a
        _drafts[req.bed_id] = draft
        if req.scenario_mode == "DISCHARGE" and a.risk != "GREEN":
            draft["status"] = "blocked"
            return _turn_response("discharge_blocked", req.bed_id,
                                  f"Bed {req.bed_id} is {a.risk} with NEWS2 {a.news2}. Discharge is not safe. Repeat the observations or get senior sign-off.",
                                  parsed=parsed.fields, fields=draft["fields"], missing=[], assessment=a.to_dict())
        draft["status"] = "awaiting_confirm"
        return _turn_response("awaiting_confirm", req.bed_id, engine.readback(req.bed_id, draft["fields"], a, req.scenario_mode),
                              parsed=parsed.fields, fields=draft["fields"], missing=[], assessment=a.to_dict())


def _do_confirm(bed: Dict, draft: Dict, voice_confirmed: bool) -> Dict:
    scenario = draft["scenario"]
    a = engine.assess(draft["fields"], scenario, bed)  # recompute: never trust a stale score
    ids = db.confirm_round(bed, scenario, " | ".join(draft["transcripts"]), draft["fields"], a, voice_confirmed)
    _drafts.pop(bed["bed_id"], None)
    return _turn_response("confirmed", bed["bed_id"], engine.confirm_message(bed["bed_id"], a, scenario),
                          assessment=a.to_dict(), fields=draft["fields"], scenario=scenario, **ids)


@app.post("/api/rounds/confirm")
def round_confirm(req: ConfirmRequest):
    bed = db.get_bed(req.bed_id)
    if not bed:
        raise HTTPException(404, "Unknown bed")
    with _drafts_lock:
        draft = _drafts.get(req.bed_id)
        if not draft or draft["status"] != "awaiting_confirm":
            return _turn_response("need_more", req.bed_id, f"Nothing to confirm yet for Bed {req.bed_id}.")
        return _do_confirm(bed, draft, voice_confirmed=req.voice_confirmed)


@app.post("/api/rounds/cancel")
def round_cancel(req: BedRequest):
    with _drafts_lock:
        _drafts.pop(req.bed_id, None)
    return {"status": "cancelled", "bed_id": req.bed_id}


@app.get("/api/rounds/{bed_id}/draft")
def round_draft(bed_id: str):
    d = _drafts.get(bed_id)
    if not d:
        return {"draft": None}
    return {"draft": _public_draft(bed_id), "assessment": d["assessment"].to_dict() if d.get("assessment") else None}


# ------------------------------------------------------------------ discharge outputs

@app.get("/api/beds/{bed_id}/discharge-pdf")
def discharge_pdf(bed_id: str):
    bed = db.get_bed(bed_id)
    if not bed:
        raise HTTPException(404, "Unknown bed")
    entry = db.latest_entry(bed_id, "DISCHARGE")
    if not entry:
        return JSONResponse({"status": "not_ready", "message": "Confirm the discharge round first (Discharge mode, 3 turns)."}, status_code=409)
    writeback = db.audit_for(bed_id, "HIS_WRITEBACK")
    with db.transaction() as conn:
        log_id = db.insert_audit(conn, bed_id, "DISCHARGE_PDF_GENERATED",
                                 {"entry_id": entry["entry_id"], "sha256": payload_hash(bed, entry)},
                                 voice=bool(entry["confirmed_by_voice"]))
    db.bump_version()
    pdf = build_discharge_pdf(bed, db.first_entry(bed_id), entry, writeback, log_id)
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="WardGuard_Discharge_{bed_id}.pdf"'})


@app.get("/api/beds/{bed_id}/family-script")
async def family_script(bed_id: str, lang: str = "en-IN"):
    bed = db.get_bed(bed_id)
    if not bed:
        raise HTTPException(404, "Unknown bed")
    text, used = engine.family_script(lang, bed["patient_name"])
    want = voice.tts_lang(lang)
    if used == want:
        return {"text": text, "language": used, "source": "offline_pretranslated"}
    if voice.api_key():
        tr = await voice.translate(text, want)
        if tr.get("status") == "ok":
            return {"text": tr["translated_text"], "language": want, "source": "sarvam_translate"}
    return {"text": text, "language": "en-IN", "source": "english_fallback",
            "note": f"No offline script for {lang}; add a Sarvam key to translate it."}


# ------------------------------------------------------------------ voice proxy

@app.post("/api/voice/stt")
async def stt(audio: UploadFile = File(...), language: str = Form("en-IN")):
    if not voice.api_key():
        return voice.KEY_NOT_SET
    data = await audio.read()
    if len(data) > 8 * 1024 * 1024:
        return {"status": "error", "message": "Audio too long. Keep each push-to-talk turn under 30 seconds."}
    try:
        return await voice.speech_to_text(data, audio.filename or "turn.wav", audio.content_type or "audio/wav", language)
    except Exception as exc:  # network errors must not break the ward round
        return {"status": "error", "message": f"Sarvam STT unreachable: {exc.__class__.__name__}"}


@app.post("/api/voice/tts")
async def tts(req: TTSRequest):
    if not voice.api_key():
        return voice.KEY_NOT_SET
    try:
        text = req.text
        if req.translate and voice.tts_lang(req.language) != "en-IN":
            tr = await voice.translate(text, req.language)
            if tr.get("status") == "ok":
                text = tr["translated_text"]
        out = await voice.text_to_speech(text, req.language)
        out["spoken_text"] = text
        return out
    except Exception as exc:
        return {"status": "error", "message": f"Sarvam TTS unreachable: {exc.__class__.__name__}"}


@app.post("/api/voice/translate")
async def translate(req: TTSRequest):
    if not voice.api_key():
        return voice.KEY_NOT_SET
    try:
        return await voice.translate(req.text, req.language)
    except Exception as exc:
        return {"status": "error", "message": f"Sarvam Translate unreachable: {exc.__class__.__name__}"}
