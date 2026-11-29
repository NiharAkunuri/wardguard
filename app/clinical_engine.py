"""WardGuard deterministic clinical engine.

Every score and every risk decision in WardGuard is computed here, in plain
Python, with no LLM and no randomness. The same transcript always produces the
same fields, the same scores and the same escalation.

Contents
  1. Speech-to-fields parser (English / Hinglish / Sarvam-translated English)
  2. NEWS2 (RCP 2017, SpO2 scale 1), qSOFA, Wells DVT, AKI and post-op rules
  3. Risk decision tree with explicit reasons
  4. Talkback: missing-field question, numeric read-back, ISBAR, teaching pearl
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 1. Parser
# ---------------------------------------------------------------------------

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_NUMWORDS = set(_UNITS) | set(_TENS) | {"hundred"}


def words_to_digits(text: str) -> str:
    """'ninety two by sixty' -> '92 by 60'; 'thirty eight point nine' -> '38.9'."""
    toks = re.sub(r"(?<=[a-z])-(?=[a-z])", " ", text).split(" ")
    out: List[str] = []
    i = 0
    while i < len(toks):
        word = toks[i].lower().strip(",.;:")
        if word not in _NUMWORDS:
            out.append(toks[i])
            i += 1
            continue
        total, cur, j, trail = 0, 0, i, ""
        while j < len(toks):
            w = toks[j].lower()
            core = w.strip(",.;:")
            if core in _UNITS:
                cur += _UNITS[core]
            elif core in _TENS:
                cur += _TENS[core]
            elif core == "hundred":
                cur = (cur or 1) * 100
            elif core == "and" and cur >= 100 and j + 1 < len(toks) and toks[j + 1].lower().strip(",.;:") in _NUMWORDS:
                pass
            else:
                break
            trail = w[len(core):] if w.endswith(tuple(",.;:")) else ""
            j += 1
            if trail:
                break
        total = cur
        num = str(total)
        if not trail and j + 1 < len(toks) and toks[j].lower() == "point":
            digits = []
            k = j + 1
            while k < len(toks) and toks[k].lower().strip(",.;:") in _UNITS and _UNITS[toks[k].lower().strip(",.;:")] < 10:
                digits.append(str(_UNITS[toks[k].lower().strip(",.;:")]))
                k += 1
            if digits:
                num += "." + "".join(digits)
                j = k
        out.append(num + trail)
        i = j
    return " ".join(out)


_FILL = r"[\s:=\-,]*(?:(?:is|of|was|at|to|now|around|about|reading|are|were|it's|its)\s+)*"
_NUM = r"(\d{1,3}(?:\.\d+)?)"
_NUM4 = r"(\d{1,4})"


def _negated(text: str, start: int) -> bool:
    before = text[max(0, start - 22):start]
    return bool(re.search(r"\b(?:no|not|nil|without|denies|absent|koi)\s+(?:\w+\s+){0,2}$", before))


def _blank(text: str, span: Tuple[int, int]) -> str:
    return text[:span[0]] + " " * (span[1] - span[0]) + text[span[1]:]


_NUMERIC_PATTERNS = [
    ("spo2_percent", r"\b(?:spo2|sp\s*o2|sats?|saturations?|saturating|oxygen\s*saturation|o2\s*sat(?:uration)?s?|pulse\s*ox(?:imetry)?)\b" + _FILL + _NUM),
    ("ng_output_ml", r"\b(?:ng(?:\s*tube)?(?:\s*output)?|nasogastric(?:\s*(?:tube|output|aspirate))?|ryles?(?:\s*tube)?(?:\s*output)?)\b" + _FILL + _NUM4),
    ("drain_output_ml", r"\bdrains?(?:\s*output)?\b" + _FILL + _NUM4),
    ("urine_output_6h_ml", r"\b(?:urine(?:\s*output)?|u\.?o\.?p?|urine\s*was)\b" + _FILL + _NUM4),
    ("gcs_score", r"\bgcs\b" + _FILL + r"(\d{1,2})"),
    ("temperature_c", r"\b(?:temp(?:erature)?|fever(?:\s*of)?|bukhar)\b" + _FILL + _NUM),
    ("respiration_rate", r"\b(?:resp(?:iratory|iration)?(?:\s*rate)?|rr|breathing\s*rate|respirations?)\b" + _FILL + _NUM),
    ("pulse_rate", r"\b(?:pulse(?:\s*rate)?|heart\s*rate|hr|pr|heartbeat|nabz)\b" + _FILL + _NUM),
]

_ACVPU = [
    ("U", r"\b(?:unresponsive|unconscious|not\s*responding|behosh)\b"),
    ("P", r"\b(?:responds?\s*(?:only\s*)?to\s*pain|pain\s*responsive)\b"),
    ("V", r"\b(?:responds?\s*(?:only\s*)?to\s*voice|voice\s*responsive|drowsy)\b"),
    ("C", r"\b(?:new(?:ly)?\s*confus(?:ed|ion)|confused|disoriented|disorientated|delirious|altered\s*sensorium)\b"),
    ("A", r"\b(?:alert|conscious\s*(?:and\s*)?oriented|fully\s*conscious|oriented|hosh\s*mein)\b"),
]

_SKIN = [
    ("COLD_CLAMMY", r"\b(?:clammy|cold\s*(?:and\s*)?clammy|thand[aie]|cold\s*peripher(?:y|ies)|cool\s*peripher(?:y|ies))\b"),
    ("PALE", r"\b(?:pale|pallor)\b"),
    ("FEBRILE", r"\b(?:febrile|hot\s*to\s*touch|garam)\b"),
    ("WARM_DRY", r"\b(?:warm\s*(?:and\s*)?dry|well\s*perfused)\b"),
]

_HYDRATION = [
    ("DEHYDRATED", r"\b(?:dehydrat\w*|dry\s*tongue|dry\s*mucos\w*|sunken\s*eyes|poor\s*skin\s*turgor)\b"),
    ("OVERHYDRATED", r"\b(?:fluid\s*overload\w*|overload\w*|overhydrat\w*|positive\s*(?:fluid\s*)?balance)\b"),
    ("EUVOLEMIC", r"\b(?:euvol\w*|well\s*hydrated|hydration\s*(?:is\s*)?(?:fine|normal|ok|okay))\b"),
]

_ABDOMEN = [
    ("guarding", r"\bguarding\b"),
    ("rigidity", r"\b(?:rigidity|rigid|board[\s-]*like)\b"),
    ("distension", r"\b(?:distension|distention|distended|bloated|pet\s*phool\w*)\b"),
    ("free_fluid", r"\bfree\s*fluid\b"),
    ("rebound_tenderness", r"\brebound(?:\s*tenderness)?\b"),
]

_DVT = r"\b(?:calf\s*(?:swelling|swollen|tender(?:ness)?|pain)|swollen\s*calf|leg\s*swelling|swollen\s*leg|pindli\s*(?:mein\s*)?(?:sujan|dard))\b"

_O2_ON = r"\b(?:on\s*(?:oxygen|o2)|(?:on\s*)?\d+\s*(?:l|litres?|liters?)\s*(?:of\s*)?(?:oxygen|o2|per\s*min\w*|/min|via|nasal|mask)|on\s*\d+\s*(?:l|litres?|liters?)\b|nasal\s*(?:prongs?|cannula)|face\s*mask|venturi|nrbm|non[\s-]*rebreather|hfnc|high\s*flow)"
_O2_OFF = r"\b(?:room\s*air|on\s*ra|ra|on\s*air|no\s*oxygen|off\s*oxygen)\b"

_BED = r"\bbed\s*(?:number\s*|no\.?\s*)?([cp])\s*-?\s*(\d{1,3})\b"

_DISCHARGE_LABELS = [
    ("final_diagnosis", r"\b(?:final\s*)?diagnosis(?:\s*is)?\b"),
    ("procedures_performed", r"\b(?:procedures?(?:\s*(?:performed|done))?|surgery(?:\s*(?:performed|done))?|operation(?:\s*(?:performed|done))?)\b"),
    ("hospital_course", r"\b(?:(?:hospital\s*)?course(?:\s*in\s*(?:the\s*)?hospital)?)\b"),
    ("discharge_medications", r"\b(?:discharge\s*med(?:ication)?s|medications|meds|medicines)\b"),
    ("_vitals", r"\bvitals?\b"),
]


@dataclass
class ParseResult:
    fields: Dict[str, object] = field(default_factory=dict)
    negated_abdomen: List[str] = field(default_factory=list)
    mentioned_bed: Optional[str] = None
    evidence: Dict[str, str] = field(default_factory=dict)


def normalise(text: str) -> str:
    t = text.lower().replace("’", "'")
    t = t.replace("%", " percent ")
    t = words_to_digits(t)
    t = re.sub(r"(\d)\s*(?:ml|mls|milliliters?|millilitres?)\b", r"\1 ml", t)
    return re.sub(r"\s+", " ", t).strip()


def is_confirm(text: str) -> bool:
    t = re.sub(r"[^a-z\s]", " ", text.lower()).split()
    return 0 < len(t) <= 6 and any(w in ("confirm", "confirmed", "confirming") for w in t) and not any(w in ("dont", "don", "not", "no", "cancel") for w in t)


def is_cancel(text: str) -> bool:
    t = re.sub(r"[^a-z\s]", " ", text.lower())
    return bool(re.fullmatch(r"\s*(?:cancel|start over|clear(?: draft)?|reset round)\s*", t))


def parse_transcript(text: str, scenario: str = "CASUALTY") -> ParseResult:
    """Extract clinical fields from one spoken turn. Deterministic regex rules only."""
    res = ParseResult()
    t = normalise(text)
    work = t

    m = re.search(_BED, work)
    if m:
        res.mentioned_bed = f"{m.group(1).upper()}-{int(m.group(2))}"
        work = _blank(work, m.span())

    if scenario == "DISCHARGE":
        work = _parse_discharge(text, res, work)

    # Blood pressure first so "92 by 60" is not read as two other vitals.
    m = re.search(r"\b(?:bp|blood\s*pressure|b\.p\.)" + _FILL + r"(\d{2,3})\s*(?:/|by|over|upon|on)\s*(\d{2,3})\b", work)
    if not m:
        m = re.search(r"\b(\d{2,3})\s*/\s*(\d{2,3})\b", work)
    if m:
        res.fields["systolic_bp"], res.fields["diastolic_bp"] = int(m.group(1)), int(m.group(2))
        res.evidence["blood_pressure"] = m.group(0).strip()
        work = _blank(work, m.span())
    else:
        m = re.search(r"\bsystolic(?:\s*bp)?" + _FILL + r"(\d{2,3})\b", work)
        if m:
            res.fields["systolic_bp"] = int(m.group(1))
            work = _blank(work, m.span())

    for name, pat in _NUMERIC_PATTERNS:
        m = re.search(pat, work)
        if not m:
            continue
        raw = float(m.group(1))
        if name == "temperature_c":
            if raw > 45:  # spoken in Fahrenheit
                raw = (raw - 32) * 5 / 9
            res.fields[name] = round(raw, 1)
        else:
            res.fields[name] = int(round(raw))
        res.evidence[name] = m.group(0).strip()
        work = _blank(work, m.span())

    if "spo2_percent" not in res.fields:
        m = re.search(r"\b(\d{2,3})\s*percent\b", work)
        if m:
            res.fields["spo2_percent"] = int(m.group(1))
            res.evidence["spo2_percent"] = m.group(0)

    if re.search(_O2_ON, t):
        res.fields["on_supplemental_o2"] = True
    elif re.search(_O2_OFF, t):
        res.fields["on_supplemental_o2"] = False

    for code, pat in _ACVPU:
        m = re.search(pat, t)
        if m and not _negated(t, m.start()):
            res.fields["consciousness_acvpu"] = code
            break
        if m and code == "C":  # "not confused" -> alert
            res.fields["consciousness_acvpu"] = "A"
            break
    if "consciousness_acvpu" not in res.fields and "gcs_score" in res.fields:
        g = res.fields["gcs_score"]
        res.fields["consciousness_acvpu"] = "A" if g == 15 else "C" if g >= 13 else "V" if g >= 9 else "P"

    for code, pat in _SKIN:
        m = re.search(pat, t)
        if m and not _negated(t, m.start()):
            res.fields["skin_status"] = code
            break
    for code, pat in _HYDRATION:
        m = re.search(pat, t)
        if m and not _negated(t, m.start()):
            res.fields["hydration_status"] = code
            break

    flags = []
    for flag, pat in _ABDOMEN:
        m = re.search(pat, t)
        if m:
            (res.negated_abdomen if _negated(t, m.start()) else flags).append(flag)
    if flags:
        res.fields["abdomen_flags"] = flags

    m = re.search(_DVT, t)
    if m:
        res.fields["dvt_signs"] = not _negated(t, m.start())
    return res


def _parse_discharge(original: str, res: ParseResult, work: str) -> str:
    text = re.sub(r"\s+", " ", original).strip()
    hits = []
    for name, pat in _DISCHARGE_LABELS:
        for m in re.finditer(pat, text, flags=re.I):
            if name == "final_diagnosis" and re.search(r"admitting\s*$", text[:m.start()], re.I):
                continue
            hits.append((m.start(), m.end(), name))
    hits.sort()
    kept = []
    for h in hits:  # drop labels nested inside an earlier label
        if kept and h[0] < kept[-1][1]:
            continue
        kept.append(h)
    for i, (s, e, name) in enumerate(kept):
        end = kept[i + 1][0] if i + 1 < len(kept) else len(text)
        if name == "_vitals":
            continue
        value = text[e:end].strip(" .,:;-")
        value = re.sub(r"^(?:is|was|were|are|:)\s+", "", value, flags=re.I).strip(" .,:;-")
        if len(value) >= 3:
            res.fields[name] = value[0].upper() + value[1:]
            # keep numbers inside medication text from being read as vitals
            seg = normalise(text[s:end])
            idx = work.find(seg[: min(len(seg), 25)])
            if idx >= 0:
                work = _blank(work, (idx, min(len(work), idx + len(seg))))
    return work


# ---------------------------------------------------------------------------
# 2. Scores
# ---------------------------------------------------------------------------

NEWS2_INPUTS = ["respiration_rate", "spo2_percent", "on_supplemental_o2", "systolic_bp",
                "pulse_rate", "consciousness_acvpu", "temperature_c"]


def news2_rr(x: int) -> int:
    return 3 if x <= 8 else 1 if x <= 11 else 0 if x <= 20 else 2 if x <= 24 else 3


def news2_spo2(x: int) -> int:
    return 3 if x <= 91 else 2 if x <= 93 else 1 if x <= 95 else 0


def news2_sbp(x: int) -> int:
    return 3 if x <= 90 else 2 if x <= 100 else 1 if x <= 110 else 0 if x <= 219 else 3


def news2_pulse(x: int) -> int:
    return 3 if x <= 40 else 1 if x <= 50 else 0 if x <= 90 else 1 if x <= 110 else 2 if x <= 130 else 3


def news2_temp(x: float) -> int:
    return 3 if x <= 35.0 else 1 if x <= 36.0 else 0 if x <= 38.0 else 1 if x <= 39.0 else 2


def compute_news2(f: Dict) -> Optional[Tuple[int, Dict[str, int]]]:
    """Royal College of Physicians NEWS2, SpO2 scale 1. None if any input is missing."""
    if any(f.get(k) is None for k in NEWS2_INPUTS):
        return None
    b = {
        "respiration_rate": news2_rr(f["respiration_rate"]),
        "spo2_percent": news2_spo2(f["spo2_percent"]),
        "on_supplemental_o2": 2 if f["on_supplemental_o2"] else 0,
        "systolic_bp": news2_sbp(f["systolic_bp"]),
        "pulse_rate": news2_pulse(f["pulse_rate"]),
        "consciousness_acvpu": 0 if f["consciousness_acvpu"] == "A" else 3,
        "temperature_c": news2_temp(f["temperature_c"]),
    }
    return sum(b.values()), b


def compute_qsofa(f: Dict) -> Optional[int]:
    if f.get("respiration_rate") is None or f.get("systolic_bp") is None:
        return None
    altered = (f.get("consciousness_acvpu") not in (None, "A")) or (f.get("gcs_score") is not None and f["gcs_score"] < 15)
    return int(f["respiration_rate"] >= 22) + int(f["systolic_bp"] <= 100) + int(altered)


def compute_wells(f: Dict, recent_surgery: bool) -> Optional[str]:
    """Simplified Wells DVT. Recent surgery +1; calf swelling with tenderness +2.
    0 = LOW, 1-2 = MODERATE, >=3 = HIGH. Not assessed for casualty beds without leg signs."""
    signs = bool(f.get("dvt_signs"))
    if not recent_surgery and not signs:
        return None
    pts = int(recent_surgery) + (2 if signs else 0)
    return "HIGH" if pts >= 3 else "MODERATE" if pts >= 1 else "LOW"


def compute_aki(f: Dict) -> bool:
    """Oliguria proxy: < 200 ml in 6 h is about < 0.5 ml/kg/h for a 70 kg adult (KDIGO stage 1)."""
    return f.get("urine_output_6h_ml") is not None and f["urine_output_6h_ml"] < 200


# ---------------------------------------------------------------------------
# 3. Assessment and risk decision tree
# ---------------------------------------------------------------------------

REQUIRED = {
    "CASUALTY": NEWS2_INPUTS,
    "POST_OP": NEWS2_INPUTS + ["urine_output_6h_ml"],
    "DISCHARGE": ["final_diagnosis", "procedures_performed", "hospital_course", "discharge_medications"] + NEWS2_INPUTS,
}

SPOKEN_NAMES = {
    "respiration_rate": "respiratory rate", "spo2_percent": "SpO2", "on_supplemental_o2": "room air or oxygen",
    "systolic_bp": "blood pressure", "pulse_rate": "pulse", "consciousness_acvpu": "consciousness level",
    "temperature_c": "temperature", "urine_output_6h_ml": "6-hour urine output",
    "final_diagnosis": "final diagnosis", "procedures_performed": "procedure performed",
    "hospital_course": "course in hospital", "discharge_medications": "discharge medications",
}


@dataclass
class Assessment:
    news2: Optional[int]
    news2_breakdown: Dict[str, int]
    any_single_3: bool
    qsofa: Optional[int]
    sepsis_alert: bool
    gcs: Optional[int]
    wells_dvt_risk: Optional[str]
    aki_flag: bool
    acute_abdomen: bool
    postop_flags: List[str]
    risk: str
    reasons: List[str]
    teaching_pearl: str
    pending_labs: List[str]

    def to_dict(self) -> Dict:
        return asdict(self)


def missing_fields(scenario: str, f: Dict) -> List[str]:
    return [k for k in REQUIRED[scenario] if f.get(k) in (None, "")]


def assess(f: Dict, scenario: str, bed: Dict) -> Assessment:
    recent_surgery = bed.get("ward_type") == "POST_OP"
    n = compute_news2(f)
    news2, breakdown = (n if n else (None, {}))
    any3 = any(v == 3 for v in breakdown.values())
    q = compute_qsofa(f)
    wells = compute_wells(f, recent_surgery)
    aki = compute_aki(f)
    abd = bool(set(f.get("abdomen_flags") or []) & {"guarding", "rigidity", "rebound_tenderness"})
    clammy = f.get("skin_status") == "COLD_CLAMMY"

    postop: List[str] = []
    if wells == "HIGH":
        postop.append("Wells DVT HIGH")
    if aki:
        postop.append(f"AKI / oliguria ({f['urine_output_6h_ml']} ml in 6 h)")
    if (f.get("drain_output_ml") or 0) >= 200:
        postop.append(f"High drain output {f['drain_output_ml']} ml")
    if (f.get("ng_output_ml") or 0) >= 400:
        postop.append(f"High NG output {f['ng_output_ml']} ml")
    if f.get("hydration_status") in ("DEHYDRATED", "OVERHYDRATED"):
        postop.append(f"Fluid balance: {f['hydration_status'].lower()}")

    reasons: List[str] = []
    risk = "GREEN"
    if news2 is not None and news2 >= 7:
        risk = "RED"; reasons.append(f"NEWS2 {news2} (≥ 7)")
    elif news2 is not None and news2 >= 5 and (abd or clammy or aki):
        risk = "RED"; reasons.append(f"NEWS2 {news2} with " + ", ".join(
            x for x, on in (("acute abdomen", abd), ("cold clammy skin", clammy), ("oliguria", aki)) if on))
    elif len(postop) >= 2:
        risk = "RED"; reasons.append(f"{len(postop)} post-op red flags")
    elif news2 is not None and news2 >= 5:
        risk = "AMBER"; reasons.append(f"NEWS2 {news2} (5–6)")
    elif any3:
        risk = "AMBER"; reasons.append("Single NEWS2 parameter scoring 3")
    elif postop:
        risk = "AMBER"; reasons.append("Post-op red flag")

    sepsis = q is not None and q >= 2
    if sepsis:
        reasons.append(f"qSOFA {q} (sepsis alert)")
        if risk == "GREEN":
            risk = "AMBER"
    if abd:
        reasons.append("Acute abdomen (" + ", ".join(sorted(set(f["abdomen_flags"]) & {"guarding", "rigidity", "rebound_tenderness"})).replace("_", " ") + ")")
    if clammy:
        reasons.append("Cold clammy skin (shock)")
    reasons.extend(p for p in postop if p not in reasons)
    if not reasons:
        reasons.append(f"NEWS2 {news2}: low risk" if news2 is not None else "Incomplete data")

    a = Assessment(news2, breakdown, any3, q, sepsis, f.get("gcs_score"), wells, aki, abd,
                   postop, risk, reasons, "", [])
    a.teaching_pearl = teaching_pearl(a, f, scenario, bed)
    a.pending_labs = pending_labs(a, f)
    return a


# ---------------------------------------------------------------------------
# 4. Talkback, ISBAR, pearls
# ---------------------------------------------------------------------------

def _join(items: List[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def missing_question(bed_id: str, missing: List[str]) -> str:
    names = []
    for k in missing:
        if k == "on_supplemental_o2" and "spo2_percent" in missing:
            continue
        if k == "spo2_percent" and "on_supplemental_o2" in missing:
            names.append("SpO2 with oxygen status")
        else:
            names.append(SPOKEN_NAMES[k])
    return f"Bed {bed_id}: I still need {_join(names)}."


def fmt_vitals(f: Dict) -> str:
    parts = []
    if f.get("systolic_bp") is not None:
        parts.append(f"BP {f['systolic_bp']}" + (f" by {f['diastolic_bp']}" if f.get("diastolic_bp") is not None else ""))
    if f.get("pulse_rate") is not None:
        parts.append(f"pulse {f['pulse_rate']}")
    if f.get("temperature_c") is not None:
        parts.append(f"temp {f['temperature_c']:g}")
    if f.get("respiration_rate") is not None:
        parts.append(f"RR {f['respiration_rate']}")
    if f.get("spo2_percent") is not None:
        o2 = f.get("on_supplemental_o2")
        parts.append(f"SpO2 {f['spo2_percent']}" + (" on oxygen" if o2 else " on room air" if o2 is False else ""))
    acvpu = {"A": "alert", "C": "new confusion", "V": "responds to voice", "P": "responds to pain", "U": "unresponsive"}
    if f.get("consciousness_acvpu"):
        parts.append(acvpu[f["consciousness_acvpu"]])
    if f.get("gcs_score") is not None:
        parts.append(f"GCS {f['gcs_score']}")
    return ", ".join(parts)


def fmt_findings(f: Dict) -> str:
    parts = []
    skin = {"COLD_CLAMMY": "cold clammy skin", "PALE": "pale skin", "FEBRILE": "febrile skin", "WARM_DRY": "warm dry skin"}
    if f.get("skin_status"):
        parts.append(skin[f["skin_status"]])
    if f.get("abdomen_flags"):
        parts.append(_join([x.replace("_", " ") for x in f["abdomen_flags"]]))
    if f.get("dvt_signs"):
        parts.append("calf swelling")
    if f.get("urine_output_6h_ml") is not None:
        parts.append(f"urine {f['urine_output_6h_ml']} ml in 6 hours")
    if f.get("drain_output_ml") is not None:
        parts.append(f"drain {f['drain_output_ml']} ml")
    if f.get("ng_output_ml") is not None:
        parts.append(f"NG {f['ng_output_ml']} ml")
    if f.get("hydration_status"):
        parts.append(f["hydration_status"].lower())
    return ", ".join(parts)


def readback(bed_id: str, f: Dict, a: Assessment, scenario: str) -> str:
    body = ", ".join(x for x in (fmt_vitals(f), fmt_findings(f)) if x)
    scores = f"NEWS2 is {a.news2}"
    if a.qsofa is not None and (a.qsofa >= 1 or scenario == "CASUALTY"):
        scores += f", qSOFA {a.qsofa}"
    if a.wells_dvt_risk == "HIGH":
        scores += ", Wells DVT high"
    if a.aki_flag:
        scores += ", AKI flag on"
    if scenario == "DISCHARGE":
        meds = (f.get("discharge_medications") or "").count(",") + (f.get("discharge_medications") or "").count(";") + 1
        return (f"Confirming discharge for Bed {bed_id}: {f.get('procedures_performed')}. {body}. {scores}. "
                f"{meds} discharge medication{'s' if meds != 1 else ''} recorded. Say confirm to generate the discharge summary.")
    action = "escalate and log to HIS" if a.risk in ("AMBER", "RED") else "log to HIS"
    return f"Confirming Bed {bed_id}: {body}. {scores}. Risk {a.risk}. Say confirm to {action}."


def confirm_message(bed_id: str, a: Assessment, scenario: str) -> str:
    if scenario == "DISCHARGE":
        return f"Discharge confirmed for Bed {bed_id} and logged to HIS. The discharge summary and family audio are ready."
    if a.risk in ("AMBER", "RED"):
        return f"Logged to HIS. {a.risk} escalation sent to the senior resident for Bed {bed_id}."
    return f"Logged to HIS for Bed {bed_id}. No escalation needed."


def build_isbar(bed: Dict, f: Dict, a: Assessment) -> Dict[str, str]:
    ward = "Casualty" if bed["ward_type"] == "CASUALTY" else "Post-op ward"
    rec = {
        "RED": "Senior review now (within 30 min). ",
        "AMBER": "Urgent review within 1 hour; hourly observations. ",
    }.get(a.risk, "")
    if a.sepsis_alert:
        rec += "Start sepsis bundle within 1 hour. "
    if a.acute_abdomen:
        rec += "Keep nil by mouth; urgent surgical consult. "
    if a.wells_dvt_risk == "HIGH":
        rec += "Venous Doppler of the affected leg. "
    if a.aki_flag:
        rec += "Fluid challenge if dry; strict input/output chart. "
    return {
        "I": f"Intern, {ward}: Bed {bed['bed_id']}, {bed['patient_name']}, {bed['age']}{bed['sex']}",
        "S": "; ".join(a.reasons),
        "B": f"Admitted with {bed['admitting_diagnosis'].lower()}. Allergy: {bed['allergies']}",
        "A": f"{fmt_vitals(f)}. {fmt_findings(f)}. NEWS2 {a.news2}, qSOFA {a.qsofa}".replace(". .", "."),
        "R": rec.strip() or "Routine review.",
    }


def pending_labs(a: Assessment, f: Dict) -> List[str]:
    labs: List[str] = []
    if a.sepsis_alert or f.get("skin_status") == "COLD_CLAMMY":
        labs += ["Serum lactate", "Blood cultures x2", "CBC", "CRP"]
    if a.acute_abdomen:
        labs += ["Serum amylase / lipase", "Erect chest X-ray", "USG abdomen"]
    if a.aki_flag:
        labs += ["Creatinine / urea", "Serum K+"]
    if a.wells_dvt_risk == "HIGH":
        labs += ["Venous Doppler (lower limb)", "D-dimer"]
    if (f.get("drain_output_ml") or 0) >= 200:
        labs += ["Hb (repeat)", "Coagulation profile"]
    if (f.get("ng_output_ml") or 0) >= 400:
        labs += ["Serum electrolytes"]
    if not labs and a.risk != "GREEN":
        labs = ["CBC", "Renal function tests"]
    return list(dict.fromkeys(labs))


def teaching_pearl(a: Assessment, f: Dict, scenario: str, bed: Dict) -> str:
    drain_high = (f.get("drain_output_ml") or 0) >= 200
    if scenario == "DISCHARGE":
        if "hip" in (f.get("procedures_performed") or "").lower():
            p = "After hip replacement, teach hip precautions and DVT prophylaxis. Calf pain or breathlessness at home means return the same day."
        else:
            p = "Use teach-back before discharge: ask the family to repeat the red-flag symptoms in their own words."
        if a.risk != "GREEN":
            p = "Discharge with abnormal observations is unsafe. Repeat obs and get senior sign-off first."
    elif a.sepsis_alert and a.acute_abdomen:
        p = "qSOFA ≥ 2 with a rigid abdomen: think perforation. Start the sepsis bundle within 1 h and get an early surgical review."
    elif a.sepsis_alert:
        p = "qSOFA ≥ 2: run the Sepsis Six within the hour: oxygen, cultures, IV antibiotics, fluids, lactate, urine output."
    elif a.aki_flag and drain_high:
        p = "Post-op oliguria with high drain output: rule out bleeding or hypovolaemia before blaming the kidneys. Repeat Hb."
    elif a.wells_dvt_risk == "HIGH":
        p = "Calf swelling after surgery is a DVT until proven otherwise. Get a Doppler and check prophylaxis was actually given."
    elif a.aki_flag:
        p = "Urine < 0.5 ml/kg/h for 6 h is KDIGO AKI stage 1. Flush or replace the catheter first, then assess volume status."
    elif (f.get("ng_output_ml") or 0) >= 400:
        p = "High NG output suggests ileus or obstruction. Replace losses ml for ml and watch potassium."
    elif f.get("skin_status") == "COLD_CLAMMY":
        p = "Cold clammy peripheries with tachycardia are early shock, even before the BP falls."
    elif a.any_single_3:
        p = "One parameter scoring 3 needs an urgent bedside review even when the total NEWS2 is low."
    elif a.news2 is not None and a.news2 >= 1:
        p = "NEWS2 1–4: minimum 4–6 hourly observations, and the ward nurse decides if a review is needed."
    else:
        p = "NEWS2 0: continue 12-hourly observations. Trends matter more than a single reading."
    allergy = (bed.get("allergies") or "None").strip()
    if allergy.lower() != "none":
        if "penicillin" in allergy.lower() and (a.sepsis_alert or a.acute_abdomen):
            p += " ⚠ Penicillin allergy: avoid piperacillin-tazobactam and other beta-lactams without senior advice."
        elif "sulfa" in allergy.lower():
            p += " ⚠ Sulfa allergy: avoid co-trimoxazole; double-check before any sulfonamide."
        else:
            p += f" ⚠ Allergy: {allergy}."
    return p


# ---------------------------------------------------------------------------
# Demo scripts and offline family audio
# ---------------------------------------------------------------------------

DEMO_SCRIPTS = {
    "C-14": {"scenario": "CASUALTY", "turns": [
        "Bed C-14, BP 92 by 60, pulse 118, temp 38.9, pet mein guarding aur rigidity hai, skin thandi aur clammy",
        "Resp rate 22, sats 96 on room air, patient is alert",
        "Confirm"]},
    "P-22": {"scenario": "POST_OP", "turns": [
        "Bed P-22, left calf swelling and tenderness, urine output 90 ml in 6 hours, drain output 250 ml",
        "BP 108 by 70, pulse 104, resp rate 20, sats 95 on room air, temp 37.8, alert",
        "Confirm"]},
    "P-15": {"scenario": "DISCHARGE", "turns": [
        "Discharge Bed P-15. Final diagnosis right hip osteoarthritis. Procedure right total hip replacement. Course uneventful, mobilising with walker.",
        "Discharge medications paracetamol 650 mg thrice daily for 5 days, enoxaparin 40 mg once daily for 14 days, calcium and vitamin D once daily. Vitals BP 128 by 78, pulse 80, resp rate 16, sats 98 on room air, temp 36.8, alert.",
        "Confirm"]},
}

FAMILY_SCRIPTS = {
    "en-IN": ("{name}'s treatment in hospital is complete and it is safe to go home. "
              "Give every medicine exactly as written on the discharge summary, and finish the full course of the blood-thinning injection. "
              "Walk a little several times a day, with support. "
              "Come back to the hospital at once if there is leg swelling or calf pain, chest pain or breathlessness, fever, or redness or discharge from the wound. "
              "Bring the discharge summary to the follow-up visit."),
    "hi-IN": ("{name} का अस्पताल में इलाज पूरा हो गया है और अब घर जाना सुरक्षित है। "
              "डिस्चार्ज पर्चे में लिखी हर दवा ठीक वैसे ही दें, और खून पतला करने वाले इंजेक्शन का पूरा कोर्स पूरा करें। "
              "दिन में कई बार सहारे के साथ थोड़ा चलें। "
              "अगर पैर में सूजन या पिंडली में दर्द हो, सीने में दर्द या साँस फूले, बुखार आए, या घाव लाल हो या उससे पानी निकले, तो तुरंत अस्पताल आएँ। "
              "फॉलो-अप के समय डिस्चार्ज पर्चा साथ लाएँ।"),
    "kn-IN": ("{name} ಅವರ ಆಸ್ಪತ್ರೆ ಚಿಕಿತ್ಸೆ ಪೂರ್ಣಗೊಂಡಿದೆ, ಈಗ ಮನೆಗೆ ಹೋಗುವುದು ಸುರಕ್ಷಿತ. "
              "ಡಿಸ್ಚಾರ್ಜ್ ಪತ್ರದಲ್ಲಿ ಬರೆದಂತೆಯೇ ಪ್ರತಿಯೊಂದು ಔಷಧಿಯನ್ನು ನೀಡಿ, ರಕ್ತ ತೆಳುಗೊಳಿಸುವ ಇಂಜೆಕ್ಷನ್ ಕೋರ್ಸ್ ಪೂರ್ತಿ ಮುಗಿಸಿ. "
              "ದಿನಕ್ಕೆ ಹಲವು ಬಾರಿ ಆಸರೆಯೊಂದಿಗೆ ಸ್ವಲ್ಪ ನಡೆಯಿರಿ. "
              "ಕಾಲು ಊತ ಅಥವಾ ಮೀನಖಂಡದ ನೋವು, ಎದೆ ನೋವು ಅಥವಾ ಉಸಿರಾಟದ ತೊಂದರೆ, ಜ್ವರ, ಅಥವಾ ಗಾಯ ಕೆಂಪಾದರೆ ತಕ್ಷಣ ಆಸ್ಪತ್ರೆಗೆ ಬನ್ನಿ. "
              "ಫಾಲೋ-ಅಪ್ ಭೇಟಿಗೆ ಡಿಸ್ಚಾರ್ಜ್ ಪತ್ರವನ್ನು ತನ್ನಿ."),
    "ta-IN": ("{name} அவர்களின் மருத்துவமனை சிகிச்சை முடிந்துவிட்டது, இப்போது வீட்டுக்குச் செல்வது பாதுகாப்பானது. "
              "டிஸ்சார்ஜ் சீட்டில் எழுதியபடியே ஒவ்வொரு மருந்தையும் கொடுங்கள், இரத்தம் உறைவதைத் தடுக்கும் ஊசியின் முழு அளவையும் முடியுங்கள். "
              "நாளுக்குப் பலமுறை துணையுடன் சிறிது நடக்கவும். "
              "கால் வீக்கம் அல்லது கெண்டைக்கால் வலி, நெஞ்சு வலி அல்லது மூச்சுத் திணறல், காய்ச்சல், அல்லது காயம் சிவந்தால் உடனே மருத்துவமனைக்கு வாருங்கள். "
              "பின்தொடர் வருகைக்கு டிஸ்சார்ஜ் சீட்டைக் கொண்டு வாருங்கள்."),
    "te-IN": ("{name} గారి ఆసుపత్రి చికిత్స పూర్తయింది, ఇప్పుడు ఇంటికి వెళ్లడం సురక్షితం. "
              "డిశ్చార్జ్ పత్రంలో రాసినట్టే ప్రతి మందు ఇవ్వండి, రక్తం పలుచబరిచే ఇంజెక్షన్ కోర్సు పూర్తిగా ముగించండి. "
              "రోజుకు చాలాసార్లు సహాయంతో కొద్దిగా నడవండి. "
              "కాలు వాపు లేదా పిక్క నొప్పి, ఛాతి నొప్పి లేదా ఊపిరి ఆడకపోవడం, జ్వరం, లేదా గాయం ఎర్రబడితే వెంటనే ఆసుపత్రికి రండి. "
              "ఫాలో-అప్ సందర్శనకు డిశ్చార్జ్ పత్రం తీసుకురండి."),
}


def family_script(lang: str, name: str) -> Tuple[str, str]:
    """Returns (text, language actually used). Hinglish uses the Hindi script."""
    use = "hi-IN" if lang == "codemix" else lang
    if use in FAMILY_SCRIPTS:
        return FAMILY_SCRIPTS[use].format(name=name), use
    return FAMILY_SCRIPTS["en-IN"].format(name=name), "en-IN"
