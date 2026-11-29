"""Clinical Discharge Summary PDF (ReportLab)."""
from __future__ import annotations

import hashlib
import io
import json
from datetime import datetime
from typing import Dict, Optional

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

NAVY = colors.HexColor("#0b1a2e")
RED = colors.HexColor("#c62828")
GREY = colors.HexColor("#5a6577")
LIGHT = colors.HexColor("#eef1f5")

RED_FLAGS = [
    "Swelling, pain or redness in the calf or leg",
    "Chest pain, breathlessness or coughing blood",
    "Fever above 38 °C, or chills",
    "Redness, swelling or discharge from the wound",
    "Severe pain not relieved by the prescribed medicines",
    "Drowsiness, confusion or fainting",
]


def _v(e: Optional[Dict], k: str, unit: str = "") -> str:
    if not e or e.get(k) is None:
        return "—"
    val = e[k]
    if isinstance(val, float):
        val = f"{val:g}"
    return f"{val}{unit}"


def _bp(e: Optional[Dict]) -> str:
    if not e or e.get("systolic_bp") is None:
        return "—"
    return f"{e['systolic_bp']}/{e.get('diastolic_bp') or '—'} mmHg"


def payload_hash(bed: Dict, entry: Dict) -> str:
    keys = ["entry_id", "bed_id", "created_at", "final_diagnosis", "procedures_performed", "discharge_medications",
            "news2_score", "systolic_bp", "diastolic_bp", "pulse_rate", "respiration_rate", "spo2_percent", "temperature_c"]
    blob = json.dumps({k: entry.get(k) for k in keys} | {"patient": bed["patient_name"]}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def build_discharge_pdf(bed: Dict, admission: Optional[Dict], discharge: Dict, writeback: Optional[Dict],
                        pdf_log_id: int) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=10 * mm,
                            bottomMargin=10 * mm, title=f"Discharge Summary {bed['bed_id']}", author="WardGuard")
    ss = getSampleStyleSheet()
    h = ParagraphStyle("h", parent=ss["Heading2"], textColor=NAVY, fontSize=10.5, leading=13, spaceBefore=5, spaceAfter=2)
    body = ParagraphStyle("b", parent=ss["BodyText"], fontSize=9, leading=11.6)
    small = ParagraphStyle("s", parent=body, fontSize=7.8, leading=10, textColor=GREY)
    story = []

    head = Table([[Paragraph("<font size=15 color='white'><b>WardGuard Smart Hospital — Bengaluru</b></font><br/>"
                             "<font size=9 color='#c9d6e6'>Clinical Discharge Summary · Department of Surgery / Orthopaedics</font>", body),
                   Paragraph(f"<font size=8.5 color='white'>Bed <b>{bed['bed_id']}</b><br/>Generated {datetime.now():%d %b %Y %H:%M}</font>", body)]],
                 colWidths=[130 * mm, 48 * mm])
    head.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), NAVY), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                              ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 7),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
    story += [head, Spacer(1, 6)]

    demo = [["Patient", bed["patient_name"], "Age / Sex", f"{bed['age']} / {bed['sex']}"],
            ["Admission date", bed["admission_date"], "Discharge date", (discharge.get("created_at") or "")[:10]],
            ["Admitting diagnosis", bed["admitting_diagnosis"], "Ward", "Post-Op" if bed["ward_type"] == "POST_OP" else "Casualty"]]
    t = Table(demo, colWidths=[32 * mm, 62 * mm, 30 * mm, 54 * mm])
    t.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 9), ("TEXTCOLOR", (0, 0), (0, -1), GREY),
                           ("TEXTCOLOR", (2, 0), (2, -1), GREY), ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d9dee6")),
                           ("BACKGROUND", (0, 0), (0, -1), LIGHT), ("BACKGROUND", (2, 0), (2, -1), LIGHT)]))
    story.append(t)
    allergy = bed.get("allergies") or "None"
    story.append(Spacer(1, 4))
    story.append(Paragraph(f"<font color='{'#c62828' if allergy.lower() != 'none' else '#5a6577'}'><b>Allergies:</b> {allergy}</font>", body))

    story.append(Paragraph("Observations: admission vs discharge", h))
    vit = [["", "Admission", "Discharge"],
           ["Blood pressure", _bp(admission), _bp(discharge)],
           ["Pulse", _v(admission, "pulse_rate", " /min"), _v(discharge, "pulse_rate", " /min")],
           ["Respiratory rate", _v(admission, "respiration_rate", " /min"), _v(discharge, "respiration_rate", " /min")],
           ["SpO2", _v(admission, "spo2_percent", " %"), _v(discharge, "spo2_percent", " %")],
           ["Temperature", _v(admission, "temperature_c", " °C"), _v(discharge, "temperature_c", " °C")],
           ["Consciousness (ACVPU)", _v(admission, "consciousness_acvpu"), _v(discharge, "consciousness_acvpu")]]
    t = Table(vit, colWidths=[60 * mm, 59 * mm, 59 * mm])
    t.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 9), ("BACKGROUND", (0, 0), (-1, 0), LIGHT),
                           ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                           ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d9dee6"))]))
    story.append(t)

    story.append(Paragraph("Deterministic risk summary (computed by WardGuard clinical engine)", h))
    risk = [["NEWS2", "qSOFA", "Wells DVT", "AKI flag", "Risk at discharge"],
            [_v(discharge, "news2_score"), _v(discharge, "qsofa_score"), _v(discharge, "wells_dvt_risk"),
             "Yes" if discharge.get("aki_flag") else "No", bed.get("risk_level", "—")]]
    t = Table(risk, colWidths=[35.6 * mm] * 5)
    t.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 9), ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                           ("BACKGROUND", (0, 0), (-1, 0), LIGHT), ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
                           ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d9dee6"))]))
    story.append(t)

    for title, key in (("Final diagnosis", "final_diagnosis"), ("Procedure / surgery performed", "procedures_performed"),
                       ("Course in hospital", "hospital_course")):
        story.append(Paragraph(title, h))
        story.append(Paragraph(discharge.get(key) or "—", body))

    story.append(Paragraph("Discharge medications", h))
    meds = [m.strip() for m in (discharge.get("discharge_medications") or "").replace(";", ",").split(",") if m.strip()]
    story.append(Paragraph("<br/>".join(f"{i}. {m[0].upper() + m[1:]}" for i, m in enumerate(meds, 1)) or "—", body))

    story.append(Paragraph("<font color='#c62828'>Red-flag warning signs: return to hospital immediately if</font>", h))
    story.append(Paragraph("<br/>".join("• " + r for r in RED_FLAGS), body))

    story.append(Paragraph("Follow-up plan", h))
    story.append(Paragraph("Review in the surgical / orthopaedic OPD in 10–14 days for wound check and suture removal. "
                           "Continue physiotherapy and mobilise with support. Bring this summary to every visit.", body))
    if discharge.get("teaching_pearl"):
        story.append(Paragraph("Clinical note for the treating team", h))
        story.append(Paragraph(discharge["teaching_pearl"].replace("≥", ">=").replace("⚠", "Note:"), body))

    story.append(Spacer(1, 10))
    digest = payload_hash(bed, discharge)
    voice = "Voice-confirmed" if discharge.get("confirmed_by_voice") else "Confirmed by button"
    foot = Table([[Paragraph(
        f"<b>Tamper-evident audit footer</b><br/>{voice} at {discharge.get('created_at')} UTC · clinical_entries #{discharge.get('entry_id')}<br/>"
        f"HIS/EMR write-back log ID: <b>{writeback['log_id'] if writeback else '—'}</b> · PDF generation log ID: <b>{pdf_log_id}</b><br/>"
        f"SHA-256 of record: {digest}<br/>"
        "Scores computed deterministically in Python (no LLM). Verify against wardguard.db his_audit_log.", small)]],
        colWidths=[178 * mm])
    foot.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.6, GREY), ("BACKGROUND", (0, 0), (-1, -1), LIGHT),
                              ("LEFTPADDING", (0, 0), (-1, -1), 6), ("TOPPADDING", (0, 0), (-1, -1), 5)]))
    story.append(foot)
    doc.build(story)
    return buf.getvalue()
