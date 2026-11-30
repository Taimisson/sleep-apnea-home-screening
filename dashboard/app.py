# dashboard do enfermeiro: fila de revisao e detalhe da noite, tudo lido do HAPI FHIR
# so agregados (o sinal bruto nao sai do edge); a decisao final eh humana e fica registrada
# rodar: streamlit run dashboard/app.py   |   teste rapido: python dashboard/app.py --self-test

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
                        + (f"Note: {note}. " if note else "")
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

def fmt_dt(iso):
    return datetime.fromisoformat(iso).strftime("%d/%m/%Y %H:%M")


def run_app():
    import pandas as pd
    import streamlit as st

    st.set_page_config(page_title="Sleep apnea screening - review", layout="wide")
    st.title("Home oximetry screening - nurse review")

    @st.cache_data(ttl=5)
    def cached_reports(status):
        return load_reports(status)

    view = st.sidebar.radio("List", ["Review queue (preliminary)", "Reviewed (final)"])
    status = "preliminary" if view.startswith("Review") else "final"
    st.sidebar.caption(f"FHIR server: {FHIR_BASE}")
    if st.sidebar.button("Refresh"):
        cached_reports.clear()

    try:
        nights = cached_reports(status)
    except requests.RequestException as e:
        st.error(f"Could not reach the FHIR server at {FHIR_BASE}: {e}")
        st.caption(FOOTER)
        return

    # mensagem da ultima revisao salva (mostrada depois do rerun)
    if "saved_msg" in st.session_state:
        st.success(st.session_state.pop("saved_msg"))

    # ---- tela 1: fila ----
    st.subheader("Review queue" if status == "preliminary" else "Reviewed nights")
    if not nights:
        st.info("No nights here yet.")
        st.caption(FOOTER)
        return

    now = datetime.now(timezone.utc)
    rows = []
    for n in nights:
        dl = deadline(n["night_end"])
        left_h = (dl - now).total_seconds() / 3600
        rows.append({
            "Patient": n["patient_id"],
            "Night": fmt_dt(n["night_start"]),
            "System suggestion": n["suggested_action"],
            "ODI3 (/h)": n.get("odi3"),
            "Valid hours": n.get("valid_hours"),
            "Review by (72 h)": fmt_dt(dl.isoformat()) + (" - OVERDUE" if left_h < 0 and status == "preliminary" else ""),
            "Nurse decision": n.get("nurse_decision") or "-",
            "Report": f"DiagnosticReport/{n['report_id']}",
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")

    labels = {f"{n['patient_id']} - {fmt_dt(n['night_start'])} - suggestion: {n['suggested_action']}": n for n in nights}
    n = labels[st.selectbox("Open night", list(labels))]

    # ---- tela 2: detalhe ----
    st.divider()
    st.subheader(f"{n['patient_id']} - night of {fmt_dt(n['night_start'])} to {fmt_dt(n['night_end'])}")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("ODI3", f"{n.get('odi3')} /h", odi_band(n.get("odi3")), delta_color="off")
    c2.metric("Valid signal", f"{n.get('valid_hours')} h",
              f"{(1 - (n.get('valid_fraction') or 0)) * 100:.1f}% discarded", delta_color="off")
    c3.metric("Mean SpO2 / nadir", f"{n.get('mean_spo2')}% / {n.get('nadir_spo2')}%")
    c4.metric("T90", f"{n.get('t90_min')} min")
    st.warning("ODI is not the polysomnography AHI. It counts oxygen desaturations from a home oximeter only.")

    if (n.get("valid_hours") or 0) < 4:
        st.error(f"Only {n.get('valid_hours')} h of valid signal (minimum 4 h). The night may need to be repeated.")
    elif (n.get("valid_fraction") or 1) < 0.8:
        st.warning(f"{(1 - n['valid_fraction']) * 100:.0f}% of the night was discarded by the quality gate.")
    if n.get("quality_note"):
        st.caption(n["quality_note"])

    left, right = st.columns([3, 2])
    with left:
        st.markdown("**Desaturations (>= 3%) per hour of recording**")
        if n["events_per_hour"]:
            start = datetime.fromisoformat(n["night_start"])
            # rotulo comeca pelo numero da hora (01, 02...) pq o grafico ordena em ordem alfabetica
            hours = [f"{i + 1:02d} ({(start + timedelta(hours=i)).strftime('%Hh')})" for i in range(len(n["events_per_hour"]))]
            st.bar_chart(pd.DataFrame({"hour": hours, "events": n["events_per_hour"]}), x="hour", y="events")
        st.caption(f"ODI4 {n.get('odi4')} /h · {n.get('n_desat')} desaturations · method: {n.get('method')}")
        st.caption("The full SpO2 curve stays on the patient's device (edge); only aggregates reach the server.")

    with right:
        risk = load_risk(n["night_id"]) if n["night_id"] else None
        st.markdown("**System suggestion**")
        txt = f"**{n['suggested_action']}**"
        if risk:
            txt += f" - {risk['prediction'][0].get('rationale', '')}  \n_{risk['method'].get('text', '')}_"
        st.info(txt)

        if status == "final":
            agree = "agreed" if n.get("nurse_agrees") else "disagreed"
            st.success(f"Reviewed: {DECISIONS.get(n['nurse_decision'], n['nurse_decision'])} (nurse {agree} with the suggestion)")
            st.caption(n["conclusion"])
        else:
            note = st.text_area("Nurse note (optional)", key=f"note-{n['report_id']}")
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
                            f"Saved: {n['patient_id']} - DiagnosticReport/{n['report_id']} is now '{new_status}'; "
                            f"nurse {agree} with the suggestion"
                            + (" - ServiceRequest for polysomnography created." if code == "refer" else "."))
                        cached_reports.clear()
                        st.rerun()

    st.divider()
    st.caption(FOOTER)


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

    print("tudo certo")


# streamlit roda o arquivo como script; o teste rapido so com --self-test
if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        run_app()
