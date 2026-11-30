# WardGuard — voice-first bedside co-pilot for junior doctors

WardGuard helps a junior doctor on an Indian hospital ward turn a spoken bedside note into a safe, audited clinical record. You speak in English, Hinglish, or (with a Sarvam key) any of 11 Indian languages. WardGuard then:

1. pulls out the vitals and findings,
2. asks for whatever is missing,
3. reads every number back before saving,
4. computes **NEWS2, qSOFA, GCS, Wells DVT and AKI deterministically in Python**,
5. escalates AMBER/RED beds to the senior with an **ISBAR** card, and
6. writes everything to SQLite in a single transaction, with an audit trail.

It covers two ward settings: **Casualty / General** and **Post-Op**. A discharge workflow is planned for a later version.

> Built for Scaler × Wispr Flow "India Runs on Voice", Round 2: Healthcare Access.

---

## Run it (zero keys needed)

```bash
docker compose up --build
```

Then open **http://localhost:8000**. The live database dashboard is at **http://localhost:8000/dashboard**, and the interactive API docs are at `/docs`.

- **No `.env` and no API keys are needed.** The top bar shows *"Sarvam Voice API: Key not set (Zero-Key Browser Voice Mode Active)"*, and the browser's own speech recognition and speech synthesis are used.
- The first build installs the Python packages, which takes about a minute. After that the container starts in about 2 seconds: `docker compose up`.
- Run the test suite inside the container:

  ```bash
  docker compose run --rm wardguard pytest -q
  ```

- Stop and wipe the database: `docker compose down -v`. You can also press **↺ Reset Demo** in the app.

Use Chrome or Edge for live mic input; Firefox has no Web Speech recognition. You don't need a mic at all: every scenario has **▶ Simulate Turn** buttons, and you can also type a turn.

### Round 2 API-key guideline checklist
| Guideline | How WardGuard meets it |
|---|---|
| No working keys needed; never commit real keys | No keys in the repo or its history. `.env` is in `.gitignore` and `.dockerignore` |
| `.env.example` lists every env variable with placeholders | All 7 variables the code reads are listed. A test (`test_env_example_lists_every_variable_the_code_reads`) fails if one is ever missing |
| Starts with `docker compose up` and shows the main screen without `.env` or real keys | Compose defaults every variable (`${SARVAM_API_KEY:-}`), and the ward board loads with all 6 beds |
| A feature that needs a key shows "key not set" | Top-bar badge reads *"Sarvam Voice API: Key not set"*. `/api/voice/*` returns HTTP 200 `{"status":"key_not_set"}`. Placeholder values copied from `.env.example` are also treated as *not set* |

## Optional: Sarvam AI voice (better Indian-language STT and TTS)

1. Create a key at **dashboard.sarvam.ai → API Keys**.
2. `cp .env.example .env` and set `SARVAM_API_KEY=...`, then run `docker compose up` again.
   Alternatively, paste the key into **⚙ Settings** in the app. It is held in server memory only and is lost on restart.
3. The pill turns green: *Sarvam saaras:v4 + bulbul:v4-flash Active*.

| What changes | Zero-key mode | Sarvam mode |
|---|---|---|
| Speech → text | Browser `webkitSpeechRecognition` (en-IN) | Mic audio is converted to 16 kHz WAV, sent to `POST /api/voice/stt`, then to Sarvam `saaras:v4` with `mode=translate` (any Indian language comes back as English) |
| Talkback voice | Browser `speechSynthesis` | Sarvam `bulbul:v4-flash`. For a non-English language, the talkback is translated with Sarvam Translate first |

The key never reaches the browser. If any Sarvam call fails, the app falls back to the browser voice and the ward round carries on. Every Sarvam endpoint returns HTTP 200 with `{"status":"key_not_set"}` when no key is set.

### Environment variables (all optional)

| Variable | Default | Purpose |
|---|---|---|
| `SARVAM_API_KEY` | *(empty)* | Turns on Sarvam voice |
| `SARVAM_STT_MODEL` | `saaras:v4` | STT model (falls back to `saaras:v3`) |
| `SARVAM_TTS_MODEL` | `bulbul:v4-flash` | TTS model (falls back to `bulbul:v3`) |
| `SARVAM_TTS_SPEAKER` | *(model default)* | Voice persona |
| `SARVAM_TRANSLATE_MODEL` | `sarvam-translate:v1` | Translation model (falls back to `mayura:v1`) |
| `GEMINI_API_KEY` | *(empty)* | Reported in `/api/config/status` only. **No LLM is used anywhere in scoring.** |
| `DATABASE_PATH` | `/app/data/wardguard.db` | SQLite file (kept on a Docker volume) |

---

## The 4 spoken demo scripts

You can read these aloud with the mic, type them, or play them with **▶ Simulate Turn 1 → 2 → 3**.

### Scenario 1: Casualty, Bed C-14 (Ramesh Kumar, 58M, penicillin allergy). Ends RED.
1. *"Bed C-14, BP 92 by 60, pulse 118, temp 102, pet mein guarding aur rigidity hai, skin thandi aur clammy"*
   → WardGuard: *"Bed C-14: I still need respiratory rate, SpO2 with oxygen status and consciousness level."*
2. *"Resp rate 22, sats 96 on room air, patient is alert"*
   → *"Confirming Bed C-14: BP 92 by 60, pulse 118, temp 102 F, RR 22, SpO2 96 on room air, alert, cold clammy skin, guarding and rigidity. NEWS2 is 7, qSOFA 2. Risk RED. Say confirm to escalate and log to HIS."*
3. *"Confirm"* → C-14 jumps to the top of the board with a pulsing RED badge. An ISBAR card appears with pending labs (lactate, cultures, amylase, erect CXR), plus a teaching tip that warns against piperacillin-tazobactam because of the penicillin allergy.

### Scenario 2: Post-Op, Bed P-22 (Kavita Devi, 62F, Day 2 post-laparotomy). Ends RED.
1. *"Bed P-22, left calf swelling and tenderness, urine output 90 ml in 6 hours, drain output 250 ml"*
2. *"BP 108 by 70, pulse 104, resp rate 20, sats 95 on room air, temp 100, alert"*
   → NEWS2 is only **3**, but **Wells DVT HIGH + AKI oliguria + high drain** makes 3 post-op red flags, so the bed is **RED**.
3. *"Confirm"*

### Scenario 3: General medical, Bed C-08 (Suresh Gowda, 67M, pneumonia). Ends AMBER.
1. *"Bed C-08, resp rate 22, sats 94 on 2 litres oxygen, pulse 96"*
2. *"BP 118 by 74, temp 100.2, patient is alert"* → NEWS2 **6** (supplemental oxygen alone adds 2), qSOFA 1, so the bed is **AMBER**: review within 1 hour.
3. *"Confirm"*

### Scenario 4: Post-Op, Bed P-15 (Lakshmi Narayanan, 71F, Day 3 post hip replacement). Stays GREEN.
1. *"Bed P-15, BP 130 by 80, pulse 82, resp rate 16, sats 97 on room air"*
2. *"Temp 98.4, patient is alert, urine output 400 ml in 6 hours, no calf swelling, drain output 40 ml"* → NEWS2 **0**, **GREEN**.
3. *"Confirm"* → logged to HIS with **no escalation**.

A printable pack of all four scenarios, the safety checks and Hindi/Telugu walkthroughs is in [`docs/scenario_pack.html`](docs/scenario_pack.html).

**Temperature is in Fahrenheit**, as charted on Indian wards ("temp 102"). Celsius still works if you say "C" or give a value of 45 or below. Values are stored in Celsius, because NEWS2 bands are defined in Celsius, and read back exactly as spoken. An impossible value gets a specific re-check: *"temp 1014"* → "Did you mean 101.4 Fahrenheit?", and *"temp 38.9 F"* → "If you meant Celsius, say 38.9 C".

**Teaching pearls** are produced by deterministic rules in `clinical_engine.teaching_pearl()`. No LLM is involved, and no patient data leaves the server. They appear only after **Confirm**, when they are also read aloud in English after the confirmation. Untick *Read teaching pearl after confirm* if the patient or family can hear.

**Reply language follows the speaker.** With the top bar on *Auto* (the default), WardGuard replies in the language the doctor last spoke. Sarvam STT reports the language it heard, and typed or Wispr text is recognised by its script. Saying "Confirm" keeps the round's language. Pick a fixed language in the top bar to override this.

**Safety demo:** press **⚠ Misheard vital** (*"sats 9 on room air"*). It is rejected with a spoken re-check, nothing enters `clinical_entries`, and a `VALIDATION_REJECTED` row appears in the audit log and on the dashboard.

---

## How it works

```
Mic ─▶ STT (browser or Sarvam saaras:v4 translate) ─▶ text
   ─▶ POST /api/rounds/turn
        clinical_engine.parse_transcript()   regex/keyword rules, Hinglish-aware, no LLM
        schemas.ClinicalFields               Pydantic range checks  ✗ → spoken re-check + VALIDATION_REJECTED
        missing_fields()                     → one short talkback question
        assess()                             NEWS2 · qSOFA · Wells · AKI · post-op rules · risk tree · pearl
        readback()                           mandatory numeric read-back
   ─▶ "Confirm"  → database.confirm_round()   ONE transaction:
        clinical_entries + escalations (AMBER/RED) + beds.risk_level + his_audit_log(HIS_WRITEBACK)
```

**Risk tree** (`clinical_engine.assess`), evaluated top to bottom:
- RED if NEWS2 ≥ 7
- RED if NEWS2 ≥ 5 together with acute abdomen, cold clammy skin or oliguria
- RED if there are ≥ 2 post-op red flags (Wells HIGH, AKI, drain ≥ 200 ml, NG ≥ 400 ml, fluid imbalance)
- AMBER if NEWS2 is 5–6, any single parameter scores 3, or there is 1 post-op flag
- qSOFA ≥ 2 always raises a sepsis alert, and the bed is at least AMBER
- Otherwise GREEN

**Data sanctity has two layers.** Pydantic v2 (`app/schemas.py`) enforces the same physiological ranges as the SQLite `CHECK` constraints (`app/database.py`), including `systolic_bp > diastolic_bp`. `PRAGMA foreign_keys = ON` is set on every connection. The tests write corrupt rows straight to SQLite to prove the database layer rejects them on its own.

## Repository layout

```
app/main.py             FastAPI routes, voice proxy, static pages
app/clinical_engine.py  parser, NEWS2/qSOFA/Wells/AKI, risk tree, talkback, ISBAR, pearls, demo scripts
app/schemas.py          Pydantic v2 models + physiological ranges
app/database.py         SQLite schema (CHECK/FK), seed, reset, atomic confirm transaction
app/voice_service.py    Sarvam STT / TTS / Translate with key_not_set handling and model fallbacks
app/static/index.html   ward UI: bed board, voice panel, scores, ISBAR, audit log
app/static/dashboard.html  live view of all 4 tables with row/cell change highlighting
tests/                  pytest: scoring maths, DB sanctity, zero-key boot, all 4 scenarios
docs/scenario_pack.html printable scenario pack for judges
```

## Limitations (honest notes for judges)
- The parser is rule-based, by design: the same input always gives the same output. It covers common Indian ward phrasing, not every possible sentence. Anything it can't parse is asked for again, never guessed.
- The Wells score is simplified: recent surgery counts +1 and calf swelling with tenderness counts +2. The AKI flag is a 6-hour oliguria proxy (< 200 ml ≈ < 0.5 ml/kg/h at 70 kg).
- The runtime-key Settings endpoint has no authentication. It is meant for a local demo, not a hospital network.
- This is a decision-support prototype, not a certified medical device.
