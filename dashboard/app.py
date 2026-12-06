# dashboard do enfermeiro: fila de revisao e detalhe da noite, tudo lido do HAPI FHIR
# so agregados (o sinal bruto nao sai do edge); a decisao final eh humana e fica registrada
# rodar: streamlit run dashboard/app.py   |   teste rapido: python dashboard/app.py --self-test

import html
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# pra conseguir importar fhir/ rodando daqui
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fhir.fhir_gateway import (EXT_NURSE_AGREES, EXT_NURSE_DECISION, EXT_SUGGESTED_ACTION, FHIR_BASE,
                               HEADERS, LOCAL_CS, NIGHT_ID_SYSTEM, PATIENT_ID_SYSTEM, REPORT_CODE, SNOMED,
                               TIMEOUT_S, coding)

# prazo pra revisar a noite depois que ela termina
REVIEW_DEADLINE_H = 72

# polissonografia (SNOMED, conferido em fhir/codes.md)
PSG_CODE = ("60554003", "Polysomnography")

# enfermeiro de demonstracao (sintetico)
NURSE_ID_SYSTEM = "http://example.org/fhir/sid/practitioner"
NURSE_ID = "nurse-demo-01"

# botoes: decisao do enfermeiro -> texto
DECISIONS = {
    "refer": "Refer to polysomnography",
    "repeat": "Repeat the night",
    "discharge": "Discharge from screening",
}

FOOTER = ("Research prototype. Screening suggestion, not a diagnosis. "
          "The decision belongs to the health professional.")


# ---------- leitura do fhir (sem streamlit, da pra testar) ----------

def fhir_get(path, params=None, base=FHIR_BASE):
    r = requests.get(f"{base}/{path}", params=params, headers=HEADERS, timeout=TIMEOUT_S)
    r.raise_for_status()
    return r.json()


def ext_value(res, url):
    for e in res.get("extension", []):
        if e["url"] == url:
            return next(v for k, v in e.items() if k.startswith("value"))
    return None


# codigo do primeiro coding de um CodeableConcept
def first_code(cc):
    return (cc.get("coding") or [{}])[0].get("code")


def by_ref(included, ref):
    return included.get(ref)


# fila: laudos da noite com status escolhido, com paciente e observacoes juntos
def load_reports(status="preliminary", base=FHIR_BASE):
    params = {"code": f"{LOCAL_CS}|{REPORT_CODE}", "status": status, "_sort": "-_lastUpdated", "_count": 100,
              "_include": ["DiagnosticReport:subject", "DiagnosticReport:result"]}
    bundle = fhir_get("DiagnosticReport", params, base)
    included, reports = {}, []
    for e in bundle.get("entry", []):
        res = e["resource"]
        if e.get("search", {}).get("mode") == "include":
            included[f"{res['resourceType']}/{res['id']}"] = res
        else:
            reports.append(res)
    return [night_view(dr, included) for dr in reports]


# junta o laudo e as observacoes num dict simples pra tela
def night_view(dr, included):
    pat = by_ref(included, dr["subject"]["reference"]) or {}
    pid = next((i["value"] for i in pat.get("identifier", []) if i["system"] == PATIENT_ID_SYSTEM), "?")
    v = {
        "report_id": dr["id"],
        "night_id": next((i["value"] for i in dr.get("identifier", []) if i["system"] == NIGHT_ID_SYSTEM), None),
        "patient_ref": dr["subject"]["reference"],
        "patient_id": pid,
        "status": dr["status"],
        "night_start": dr["effectivePeriod"]["start"],
        "night_end": dr["effectivePeriod"]["end"],
        "suggested_action": ext_value(dr, EXT_SUGGESTED_ACTION),
        "nurse_decision": ext_value(dr, EXT_NURSE_DECISION),
        "nurse_agrees": ext_value(dr, EXT_NURSE_AGREES),
        "conclusion": dr.get("conclusion", ""),
        "events_per_hour": [],
    }
    for ref in dr.get("result", []):
        obs = by_ref(included, ref["reference"])
        if not obs:
            continue
        code = first_code(obs["code"])
        comps = {first_code(c["code"]): c for c in obs.get("component", [])}
        if code == "90567-9":
            v["odi3"] = obs.get("valueQuantity", {}).get("value")
            v["odi4"] = comps.get("odi4", {}).get("valueQuantity", {}).get("value")
            v["n_desat"] = comps.get("n-desat-3pct", {}).get("valueQuantity", {}).get("value")
            sd = comps.get("desat-events-per-hour", {}).get("valueSampledData", {}).get("data", "")
            v["events_per_hour"] = [int(float(x)) for x in sd.split() if x not in ("E", "U", "L")]
            v["method"] = obs.get("method", {}).get("text", "")
            # modelo de janela da IA (rodou no edge), quando veio no resumo
            v["ml_per_h"] = comps.get("window-model-event-minutes", {}).get("valueQuantity", {}).get("value")
            sd2 = comps.get("window-model-minutes-per-hour", {}).get("valueSampledData", {}).get("data", "")
            v["ml_per_hour"] = [int(float(x)) for x in sd2.split() if x not in ("E", "U", "L")]
            v["device_ref"] = obs.get("device", {}).get("reference")
        elif code == "59408-5":
            v["mean_spo2"] = comps.get("mean-spo2", {}).get("valueQuantity", {}).get("value")
            v["nadir_spo2"] = comps.get("nadir-spo2", {}).get("valueQuantity", {}).get("value")
            v["t90_min"] = comps.get("t90", {}).get("valueQuantity", {}).get("value")
        elif code == "valid-hours":
            v["valid_hours"] = obs.get("valueQuantity", {}).get("value")
            v["valid_fraction"] = comps.get("valid-fraction", {}).get("valueQuantity", {}).get("value")
            v["recorded_hours"] = comps.get("recorded-hours", {}).get("valueQuantity", {}).get("value")
            v["quality_note"] = " ".join(n["text"] for n in obs.get("note", []))
    return v


# sugestao do sistema (RiskAssessment da mesma noite)
def load_risk(night_id, base=FHIR_BASE):
    b = fhir_get("RiskAssessment", {"identifier": f"{NIGHT_ID_SYSTEM}|{night_id}-risk"}, base)
    entries = b.get("entry", [])
    return entries[0]["resource"] if entries else None


# faixa do ODI (mesmos cortes usados pro AHI na clinica)
def odi_band(odi):
    if odi is None:
        return "n/a"
    if odi < 5:
        return "normal (< 5/h)"
    if odi < 15:
        return "mild (5-15/h)"
    if odi < 30:
        return "moderate (15-30/h)"
    return "severe (> 30/h)"


# prazo de revisao: fim da noite + 72 h
def deadline(night_end):
    return datetime.fromisoformat(night_end) + timedelta(hours=REVIEW_DEADLINE_H)


# ---------- gravacao da decisao do enfermeiro ----------

# monta o bundle da revisao: laudo final + quem decidiu + (se encaminhar) pedido de polissonografia
def review_bundle(dr, risk, decision, note=""):
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    suggested = ext_value(dr, EXT_SUGGESTED_ACTION)
    agrees = decision == suggested
    nurse_urn = f"urn:uuid:{uuid.uuid4()}"
    dr_ref = f"DiagnosticReport/{dr['id']}"

    # cada noite eh revisada uma vez so (evita pedido de polissonografia e proveniencia duplicados)
    if dr.get("status") != "preliminary":
        raise ValueError(f"{dr_ref} already reviewed (status {dr.get('status')})")

    # PUT so passa se ninguem mudou o laudo desde a leitura (duas abas ou dois cliques)
    put = {"method": "PUT", "url": dr_ref}
    version = dr.get("meta", {}).get("versionId")
    if version:
        put["ifMatch"] = f'W/"{version}"'

    # laudo vira final com a decisao humana registrada
    dr = dict(dr)
    dr.pop("meta", None)
    dr["status"] = "final"
    dr["extension"] = [e for e in dr.get("extension", []) if e["url"] not in (EXT_NURSE_DECISION, EXT_NURSE_AGREES)]
    dr["extension"] += [{"url": EXT_NURSE_DECISION, "valueCode": decision},
                        {"url": EXT_NURSE_AGREES, "valueBoolean": agrees}]
    dr["resultsInterpreter"] = [{"reference": nurse_urn}]
    dr["conclusionCode"] = [{"coding": [coding(LOCAL_CS, f"decision-{decision}", DECISIONS[decision])]}]
    agree_txt = "agrees with" if agrees else "disagrees with"
    dr["conclusion"] = (f"Nurse decision: {DECISIONS[decision]} ({agree_txt} the system suggestion '{suggested}'). "
                        + (f"Note: {note.rstrip('.')}. " if note else "")
                        + "Decision made by the health professional; system output was a screening suggestion.")

    entries = [
        # enfermeiro de demo (POST condicional, nao duplica)
        {"fullUrl": nurse_urn,
         "resource": {"resourceType": "Practitioner",
                      "identifier": [{"system": NURSE_ID_SYSTEM, "value": NURSE_ID}],
                      "name": [{"text": "Demo nurse (synthetic)"}]},
         "request": {"method": "POST", "url": "Practitioner",
                     "ifNoneExist": f"identifier={NURSE_ID_SYSTEM}|{NURSE_ID}"}},
        {"fullUrl": f"{FHIR_BASE}/{dr_ref}", "resource": dr, "request": put},
    ]
    targets = [{"reference": dr_ref}]

    # encaminhar -> pedido de polissonografia
    if decision == "refer":
        sr_urn = f"urn:uuid:{uuid.uuid4()}"
        # reasonReference so aceita Condition/Observation/DiagnosticReport; a sugestao vai no supportingInfo
        support = [{"reference": dr_ref}] + ([{"reference": f"RiskAssessment/{risk['id']}"}] if risk else [])
        entries.append({"fullUrl": sr_urn, "resource": {
            "resourceType": "ServiceRequest",
            "status": "active",
            "intent": "order",
            "priority": "routine",
            "code": {"coding": [coding(SNOMED, *PSG_CODE)], "text": "Polysomnography"},
            "subject": {"reference": dr["subject"]["reference"]},
            "authoredOn": now,
            "requester": {"reference": nurse_urn},
            "reasonReference": [{"reference": dr_ref}],
            "supportingInfo": support,
            "note": [{"text": "Referred after home oximetry screening (ODI is not the polysomnography AHI)."}],
        }, "request": {"method": "POST", "url": "ServiceRequest"}})
        targets.append({"reference": sr_urn})

    # proveniencia: registra o uso da IA e a revisao humana (CFM 2.454/2026, LGPD art. 20)
    entities = [{"role": "source", "what": {"reference": f"RiskAssessment/{risk['id']}"}}] if risk else []
    entries.append({"fullUrl": f"urn:uuid:{uuid.uuid4()}", "resource": {
        "resourceType": "Provenance",
        "target": targets,
        "recorded": now,
        "activity": {"coding": [coding("http://terminology.hl7.org/CodeSystem/v3-ParticipationType", "VRF", "verifier")]},
        "agent": [{"type": {"coding": [coding("http://terminology.hl7.org/CodeSystem/provenance-participant-type",
                                              "verifier", "Verifier")]},
                   "who": {"reference": nurse_urn}}],
        "entity": entities,
        "reason": [{"text": f"Human review of automated screening suggestion; nurse {agree_txt} suggestion"}],
    }, "request": {"method": "POST", "url": "Provenance"}})

    return {"resourceType": "Bundle", "type": "transaction", "entry": entries}


def save_review(dr_id, decision, note="", base=FHIR_BASE):
    dr = fhir_get(f"DiagnosticReport/{dr_id}", base=base)
    night_id = next((i["value"] for i in dr.get("identifier", []) if i["system"] == NIGHT_ID_SYSTEM), None)
    risk = load_risk(night_id, base) if night_id else None
    try:
        bundle = review_bundle(dr, risk, decision, note)
    except ValueError as e:
        raise RuntimeError(str(e)) from e
    r = requests.post(base, json=bundle, headers=HEADERS, timeout=TIMEOUT_S)
    if r.status_code in (409, 412):
        raise RuntimeError(f"DiagnosticReport/{dr_id} was changed by someone else; refresh and check")
    if r.status_code >= 400:
        raise RuntimeError(f"HAPI recusou a revisao ({r.status_code}): {r.text[:300]}")
    # GET de volta pra confirmar
    return fhir_get(f"DiagnosticReport/{dr_id}", base=base)["status"]


# ---------- tela (streamlit) ----------

# paleta da tela (a mesma dos graficos do relatorio)
BLUE = "#257de0"
MODEL_COLOR = "#f47230"
INK, MUTED, LINE = "#1f2933", "#5b6675", "#e3e8ef"

# cor de cada acao: (fundo do selo, texto do selo, borda do cartao)
# o selo sempre tem o nome escrito, entao a cor nunca eh a unica pista
ACTION_COLORS = {
    "refer": ("#fde8dd", "#b34712", "#f47230"),
    "repeat": ("#fdf3d0", "#8a6400", "#e0a100"),
    "discharge": ("#d6f5ee", "#00775f", "#00b894"),
}
NEUTRAL = ("#eef1f5", "#3e4c59", "#9aa5b1")
SHORT = {"refer": "Refer", "repeat": "Repeat", "discharge": "Discharge"}

CSS = f"""
<style>
.block-container {{padding-top: 2.2rem; padding-bottom: 2rem; max-width: 1380px;}}
[data-testid="stMetric"] {{background: #fff; border: 1px solid {LINE}; border-radius: 12px;
    padding: 14px 18px; box-shadow: 0 1px 2px rgba(16, 24, 40, .05);}}
[data-testid="stMetricLabel"] p {{color: {MUTED}; font-size: .85rem;}}
.app-header {{display: flex; justify-content: space-between; align-items: flex-end; gap: 1rem;
    border-bottom: 1px solid {LINE}; padding-bottom: .9rem; margin-bottom: 1.3rem;}}
.app-header .title {{font-size: 1.75rem; font-weight: 700; color: {INK}; line-height: 1.2;}}
.app-header .sub {{color: {MUTED}; font-size: .95rem; margin-top: .25rem;}}
.app-header .server {{color: {MUTED}; font-size: .85rem; text-align: right;}}
.section {{font-size: 1.1rem; font-weight: 700; color: {INK}; margin: .4rem 0 .6rem;}}
.pill {{display: inline-block; padding: 2px 11px; border-radius: 999px; font-weight: 600; font-size: .82rem;
    vertical-align: middle;}}
.card {{background: #fff; border: 1px solid {LINE}; border-radius: 12px; padding: 16px 18px; margin-bottom: 12px;}}
.suggest {{border-left: 6px solid var(--c);}}
.suggest .label {{font-size: 1.15rem; font-weight: 700; color: var(--fg); margin-bottom: 4px;}}
.suggest .why {{color: {INK};}}
.suggest .rule {{color: {MUTED}; font-size: .82rem; margin-top: 8px;}}
.night-title {{font-size: 1.3rem; font-weight: 700; color: {INK}; margin: .2rem 0 .8rem;}}
.night-title .when {{font-weight: 400; color: {MUTED}; font-size: 1rem; margin-left: .4rem;}}
.note-odi {{background: #f1f6fd; border: 1px solid #cfe0f6; color: #1d4f8c; border-radius: 10px;
    padding: 9px 14px; font-size: .88rem; margin: .8rem 0;}}
.footer {{color: #7b8794; font-size: .8rem; border-top: 1px solid {LINE}; padding-top: .8rem; margin-top: 1.6rem;}}
.brand {{font-weight: 700; font-size: 1.05rem; color: {INK};}}
.brand-sub {{color: {MUTED}; font-size: .82rem; margin-bottom: .8rem;}}
</style>
"""


# selo colorido com o nome da acao
def pill(action):
    bg, fg, _ = ACTION_COLORS.get(action, NEUTRAL)
    return f'<span class="pill" style="background:{bg};color:{fg}">{SHORT.get(action, action or "-")}</span>'


# cartao da sugestao do sistema (borda na cor da acao)
def suggestion_html(action, rationale="", method=""):
    _, fg, border = ACTION_COLORS.get(action, NEUTRAL)
    return (f'<div class="card suggest" style="--c:{border};--fg:{fg}">'
            f'<div class="label">{html.escape(DECISIONS.get(action, str(action)))}</div>'
            f'<div class="why">{html.escape(rationale)}</div>'
            f'<div class="rule">{html.escape(method)}</div></div>')


def fmt_dt(iso):
    return datetime.fromisoformat(iso).strftime("%d/%m/%Y %H:%M")


def run_app():
    import altair as alt
    import pandas as pd
    import streamlit as st

    st.set_page_config(page_title="Sleep apnea screening - review", page_icon=":material/monitor_heart:",
                       layout="wide")
    st.markdown(CSS, unsafe_allow_html=True)

    @st.cache_data(ttl=5)
    def cached_reports(status):
        return load_reports(status)

    # ---- barra lateral ----
    st.sidebar.markdown('<div class="brand">OSA home screening</div>'
                        '<div class="brand-sub">Overnight pulse oximetry · nurse review</div>', unsafe_allow_html=True)
    view = st.sidebar.radio("Show", ["Review queue", "Reviewed nights"])
    status = "preliminary" if view == "Review queue" else "final"
    if st.sidebar.button("Refresh", width="stretch"):
        cached_reports.clear()
    st.sidebar.caption("Nights replayed from UCDDB as a home oximeter. Patients are synthetic and identified "
                       "only by the dataset ID.")

    st.markdown(f'<div class="app-header"><div><div class="title">Home oximetry screening</div>'
                f'<div class="sub">Nurse review at the primary care unit · each night reviewed within '
                f'{REVIEW_DEADLINE_H} h</div></div>'
                f'<div class="server">FHIR server<br><code>{FHIR_BASE}</code></div></div>', unsafe_allow_html=True)

    try:
        nights = cached_reports(status)
    except requests.RequestException as e:
        st.error(f"Could not reach the FHIR server at {FHIR_BASE}: {e}")
        st.markdown(f'<div class="footer">{FOOTER}</div>', unsafe_allow_html=True)
        return

    # mensagem da ultima revisao salva (mostrada depois do rerun)
    if "saved_msg" in st.session_state:
        st.success(st.session_state.pop("saved_msg"))

    # ---- tela 1: fila ----
    now = datetime.now(timezone.utc)
    overdue = [n for n in nights if deadline(n["night_end"]) < now] if status == "preliminary" else []
    k = st.columns(4)
    if status == "preliminary":
        k[0].metric("Waiting for review", len(nights))
        k[1].metric("Suggested referral", sum(n["suggested_action"] == "refer" for n in nights))
        k[2].metric("Suggested repeat", sum(n["suggested_action"] == "repeat" for n in nights))
        k[3].metric("Overdue (> 72 h)", len(overdue))
    else:
        agreed = sum(bool(n.get("nurse_agrees")) for n in nights)
        k[0].metric("Reviewed nights", len(nights))
        k[1].metric("Referred to polysomnography", sum(n.get("nurse_decision") == "refer" for n in nights))
        k[2].metric("Nurse agreed with suggestion", f"{agreed}/{len(nights)}" if nights else "-")
        k[3].metric("Repeated or discharged", sum(n.get("nurse_decision") in ("repeat", "discharge") for n in nights))

    st.markdown(f'<div class="section">{"Review queue" if status == "preliminary" else "Reviewed nights"}</div>',
                unsafe_allow_html=True)
    if not nights:
        st.info("No nights here yet. Play a night with iot/publisher.py and press Refresh.")
        st.markdown(f'<div class="footer">{FOOTER}</div>', unsafe_allow_html=True)
        return

    rows = []
    for n in nights:
        dl = deadline(n["night_end"])
        late = dl < now and status == "preliminary"
        rows.append({
            "Patient": n["patient_id"],
            "Night": fmt_dt(n["night_start"]),
            "Suggestion": SHORT.get(n["suggested_action"], n["suggested_action"]),
            "ODI3 (/h)": n.get("odi3"),
            "Valid hours": n.get("valid_hours"),
            "Review by": fmt_dt(dl.isoformat()) + (" (overdue)" if late else ""),
            "Nurse decision": SHORT.get(n.get("nurse_decision"), "-"),
            "Report": f"DiagnosticReport/{n['report_id']}",
        })
    def color_action(v):
        code = next((c for c, t in SHORT.items() if t == v), None)
        if code is None:
            return ""
        bg, fg, _ = ACTION_COLORS[code]
        return f"background-color: {bg}; color: {fg}; font-weight: 600"

    table = pd.DataFrame(rows).style.map(color_action, subset=["Suggestion", "Nurse decision"])
    st.dataframe(table, hide_index=True, width="stretch", column_config={
        "ODI3 (/h)": st.column_config.NumberColumn(format="%.1f"),
        "Valid hours": st.column_config.ProgressColumn(min_value=0, max_value=8, format="%.2f h"),
    })

    labels = {f"{n['patient_id']} · {fmt_dt(n['night_start'])} · suggestion: {SHORT.get(n['suggested_action'])}": n
              for n in nights}
    n = labels[st.selectbox("Open night", list(labels))]

    # ---- tela 2: detalhe ----
    st.divider()
    st.markdown(f'<div class="night-title">{n["patient_id"]} {pill(n["suggested_action"])}'
                f'<span class="when">night of {fmt_dt(n["night_start"])} to {fmt_dt(n["night_end"])}</span></div>',
                unsafe_allow_html=True)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("ODI3", f"{n.get('odi3')} /h", odi_band(n.get("odi3")), delta_color="off", delta_arrow="off")
    c2.metric("Valid signal", f"{n.get('valid_hours')} h",
              f"{(1 - (n.get('valid_fraction') or 0)) * 100:.1f}% discarded", delta_color="off", delta_arrow="off")
    c3.metric("Mean SpO2", f"{n.get('mean_spo2')}%", f"nadir {n.get('nadir_spo2')}%", delta_color="off",
              delta_arrow="off")
    t90_share = (n.get("t90_min") or 0) / (n["valid_hours"] * 60) * 100 if n.get("valid_hours") else 0
    c4.metric("Time below 90%", f"{n.get('t90_min')} min", f"{t90_share:.1f}% of valid signal", delta_color="off",
              delta_arrow="off")

    if (n.get("valid_hours") or 0) < 4:
        st.error(f"Only {n.get('valid_hours')} h of valid signal (minimum 4 h). The night may need to be repeated.")
    elif (n.get("valid_fraction") or 1) < 0.8:
        st.warning(f"{(1 - n['valid_fraction']) * 100:.0f}% of the night was discarded by the quality gate.")
    st.markdown('<div class="note-odi">ODI is not the polysomnography AHI. It counts oxygen desaturations '
                'from a home oximeter only.</div>', unsafe_allow_html=True)

    left, right = st.columns([3, 2], gap="large")
    with left:
        st.markdown('<div class="section">Desaturations (≥ 3%) per hour of recording</div>', unsafe_allow_html=True)
        if n["events_per_hour"]:
            start = datetime.fromisoformat(n["night_start"])
            hours = [(start + timedelta(hours=i)).strftime("%Hh") for i in range(len(n["events_per_hour"]))]
            df = pd.DataFrame({"hour": hours, "events": n["events_per_hour"]})
            # sort=None mantem a ordem da noite (23h, 00h, 01h...)
            bars = alt.Chart(df).mark_bar(color=BLUE, cornerRadiusTopLeft=4, cornerRadiusTopRight=4).encode(
                x=alt.X("hour:N", sort=None, title=None, axis=alt.Axis(labelAngle=0)),
                y=alt.Y("events:Q", title="per hour"),
                tooltip=[alt.Tooltip("hour", title="hour"), alt.Tooltip("events", title="desaturations")])
            cut = alt.Chart(pd.DataFrame({"y": [15]})).mark_rule(color="#7b8794", strokeDash=[4, 4]).encode(y="y:Q")
            chart = bars + cut
            if n.get("ml_per_hour") and len(n["ml_per_hour"]) == len(hours):
                dm = pd.DataFrame({"hour": hours, "minutes": n["ml_per_hour"]})
                line = alt.Chart(dm).mark_line(color=MODEL_COLOR, strokeWidth=2.5,
                                               point=alt.OverlayMarkDef(color=MODEL_COLOR, size=70)).encode(
                    x=alt.X("hour:N", sort=None), y=alt.Y("minutes:Q"),
                    tooltip=[alt.Tooltip("hour", title="hour"), alt.Tooltip("minutes", title="minutes with event (model)")])
                chart = bars + line + cut
            st.altair_chart(chart.properties(height=270), width="stretch")
            st.caption("Blue bars: desaturations counted by the rule. Orange line: minutes with an apnea or hypopnea "
                       "according to the window model. Dashed line: 15 per hour (the referral cut-off).")
        st.caption(f"ODI4 {n.get('odi4')} /h · {n.get('n_desat')} desaturations · method: {n.get('method')}")
        if n.get("quality_note"):
            with st.expander("Segments discarded by the quality gate"):
                st.caption(n["quality_note"])
        st.caption("The full SpO2 curve stays on the patient's device (edge). Only aggregates reach the server.")

    with right:
        risk = load_risk(n["night_id"]) if n["night_id"] else None
        st.markdown('<div class="section">System suggestion</div>', unsafe_allow_html=True)
        rationale = risk["prediction"][0].get("rationale", "") if risk else ""
        method = risk["method"].get("text", "") if risk else ""
        st.markdown(suggestion_html(n["suggested_action"], rationale, method), unsafe_allow_html=True)
        if n.get("ml_per_h") is not None:
            st.markdown(f'<div class="section">Machine-learning model</div>'
                        f'<div class="card"><div style="font-size:1.6rem;font-weight:700;color:{INK};line-height:1.2">'
                        f'{n["ml_per_h"]} /h</div><div style="color:{INK};margin-top:2px">minutes with apnea or '
                        f'hypopnea per valid hour</div>'
                        f'<div class="rule" style="color:{MUTED};margin-top:6px;font-size:.85rem">Logistic regression on 60 s '
                        f'windows, run on the patient\'s device (AUC 0.86, leave-one-subject-out). Supporting information: '
                        f'the suggestion above comes from the rule.</div></div>', unsafe_allow_html=True)

        if status == "final":
            agree = "agreed" if n.get("nurse_agrees") else "disagreed"
            st.markdown('<div class="section">Nurse decision</div>', unsafe_allow_html=True)
            st.markdown(f'<div class="card">{pill(n.get("nurse_decision"))} '
                        f'<b>{html.escape(DECISIONS.get(n.get("nurse_decision"), str(n.get("nurse_decision"))))}</b>'
                        f'<div class="rule" style="color:{MUTED};margin-top:6px">Nurse {agree} with the suggestion.</div>'
                        f'<div style="margin-top:8px">{html.escape(n.get("conclusion", ""))}</div></div>',
                        unsafe_allow_html=True)
        else:
            st.markdown('<div class="section">Your decision</div>', unsafe_allow_html=True)
            note = st.text_area("Nurse note (optional)", key=f"note-{n['report_id']}", height=90)
            # botoes com o mesmo peso: a tela nao empurra a sugestao do sistema
            for code, label in DECISIONS.items():
                if st.button(label, key=f"{code}-{n['report_id']}", width="stretch"):
                    try:
                        new_status = save_review(n["report_id"], code, note.strip())
                    except (requests.RequestException, RuntimeError) as e:
                        cached_reports.clear()
                        st.error(f"Could not save: {e}")
                    else:
                        agree = "agrees" if code == n["suggested_action"] else "disagrees"
                        st.session_state["saved_msg"] = (
                            f"Saved: {n['patient_id']} - DiagnosticReport/{n['report_id']} is now '{new_status}'. "
                            f"Nurse {agree} with the suggestion"
                            + (", and a ServiceRequest for polysomnography was created." if code == "refer" else "."))
                        cached_reports.clear()
                        st.rerun()

    st.markdown(f'<div class="footer">{FOOTER}</div>', unsafe_allow_html=True)


# ---------- teste rapido (sem streamlit nem rede) ----------

def self_test():
    from fhir.fhir_gateway import EXAMPLE_DECISION, decision_to_bundle

    # simula o que o hapi devolve: ids no lugar dos urn
    b = decision_to_bundle(EXAMPLE_DECISION)
    ids = {e["fullUrl"]: f"{e['resource']['resourceType']}/{i + 1}" for i, e in enumerate(b["entry"])}
    included, dr, risk = {}, None, None
    for e in b["entry"]:
        res = dict(e["resource"])
        res["id"] = ids[e["fullUrl"]].split("/")[1]
        txt = json.dumps(res)
        for urn, rid in ids.items():
            txt = txt.replace(urn, rid)
        res = json.loads(txt)
        if res["resourceType"] == "DiagnosticReport":
            dr = res
        elif res["resourceType"] == "RiskAssessment":
            risk = res
        else:
            included[f"{res['resourceType']}/{res['id']}"] = res

    v = night_view(dr, included)
    assert v["patient_id"] == "ucddb002" and v["suggested_action"] == "refer"
    assert v["odi3"] == 19.9 and v["valid_hours"] == 6.23 and v["nadir_spo2"] == 85.0
    assert v["events_per_hour"] == [4, 34, 0, 32, 46, 7, 1]
    assert v["ml_per_h"] == 19.3 and v["ml_per_hour"] == [4, 36, 1, 33, 42, 3, 1]
    assert odi_band(19.9).startswith("moderate") and odi_band(3.1).startswith("normal")
    assert deadline(v["night_end"]).isoformat() == "2026-12-10T06:25:34-03:00"

    # enfermeiro concorda e encaminha: laudo final + pedido de polissonografia + proveniencia
    rb = review_bundle(dr, risk, "refer", "patient snores")
    types = [e["resource"]["resourceType"] for e in rb["entry"]]
    assert types == ["Practitioner", "DiagnosticReport", "ServiceRequest", "Provenance"]
    new_dr = rb["entry"][1]["resource"]
    assert new_dr["status"] == "final" and ext_value(new_dr, EXT_NURSE_AGREES) is True

    # PUT com ifMatch quando o laudo veio do servidor com versao
    rb = review_bundle({**dr, "meta": {"versionId": "3"}}, risk, "discharge")
    assert rb["entry"][1]["request"]["ifMatch"] == 'W/"3"'

    # laudo ja revisado nao pode ser revisado de novo
    try:
        review_bundle(new_dr, risk, "discharge")
        raise AssertionError("revisou duas vezes")
    except ValueError:
        pass

    # enfermeiro discorda: sem pedido de polissonografia, discordancia registrada
    rb = review_bundle(dr, risk, "repeat")
    assert "ServiceRequest" not in [e["resource"]["resourceType"] for e in rb["entry"]]
    assert ext_value(rb["entry"][1]["resource"], EXT_NURSE_AGREES) is False

    # selos e cartao da tela sempre com o nome escrito
    assert "Refer" in pill("refer") and "-" in pill(None)
    assert "Repeat the night" in suggestion_html("repeat", "only 2.5 h", "rule")

    print("tudo certo")


# streamlit roda o arquivo como script; o teste rapido so com --self-test
if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        run_app()
