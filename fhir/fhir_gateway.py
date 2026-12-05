# gateway fhir: recebe a decisao da noite por mqtt e grava no HAPI FHIR local
# a mensagem ja traz a sugestao e o resumo inteiro (contrato 4.4), nunca o sinal bruto

import argparse
import json
import math
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests

# pra conseguir importar ai/ e common/ rodando daqui
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# servidor fhir local (nunca o hapi publico: dado de saude, LGPD)
FHIR_BASE = os.environ.get("FHIR_BASE", "http://localhost:8080/fhir")
TIMEOUT_S = 15

# topico mqtt (contrato 4.4)
DECISION_TOPIC = "home/+/oximeter/decision"
BROKER_PORT = 1883

# sistemas de codigo (conferidos em fhir/codes.md)
LOINC = "http://loinc.org"
SNOMED = "http://snomed.info/sct"
UCUM = "http://unitsofmeasure.org"
OBS_CATEGORY = "http://terminology.hl7.org/CodeSystem/observation-category"
DR_CATEGORY = "http://terminology.hl7.org/CodeSystem/v2-0074"
ABSENT_CS = "http://terminology.hl7.org/CodeSystem/data-absent-reason"

# codigos locais do projeto (nao existe LOINC pra qualidade da noite)
LOCAL_CS = "http://example.org/fhir/CodeSystem/sleep-screening"
EXT_BASE = "http://example.org/fhir/StructureDefinition"
EXT_SUGGESTED_ACTION = f"{EXT_BASE}/suggested-action"
EXT_NURSE_DECISION = f"{EXT_BASE}/nurse-decision"
EXT_NURSE_AGREES = f"{EXT_BASE}/nurse-agrees-with-suggestion"

# identificadores (paciente sintetico, so o id do UCDDB)
PATIENT_ID_SYSTEM = "http://example.org/fhir/sid/ucddb-subject"
DEVICE_ID_SYSTEM = "http://example.org/fhir/sid/oximeter"
NIGHT_ID_SYSTEM = "http://example.org/fhir/sid/screening-night"

# codigo do laudo da noite (usado pelo dashboard pra montar a fila)
REPORT_CODE = "home-oximetry-screening"

# conceitos clinicos
ODI_CODE = ("90567-9", "Oxygen desaturation index")
SPO2_CODE = ("59408-5", "Oxygen saturation in Arterial blood by Pulse oximetry")
OSA_CODE = ("78275009", "Obstructive sleep apnea syndrome")
OXIMETER_CODE = ("448703006", "Pulse oximeter")

ACTION_TEXT = {
    "refer": "Suggest referral to polysomnography",
    "repeat": "Suggest repeating the night (not enough valid signal)",
    "discharge": "Suggest discharge from screening",
}

DISCLAIMER = "Screening suggestion, not a diagnosis. The decision belongs to the health professional."


# ---------- pedacinhos do fhir ----------

def new_urn():
    return f"urn:uuid:{uuid.uuid4()}"


def coding(system, code, display=None):
    c = {"system": system, "code": code}
    if display:
        c["display"] = display
    return c


def quantity(value, unit):
    return {"value": value, "unit": unit, "system": UCUM, "code": unit}


# valor ou motivo da ausencia (fhir nao aceita null; noite sem sinal nao tem ODI)
def value_or_absent(value, unit):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return {"dataAbsentReason": {"coding": [coding(ABSENT_CS, "not-performed", "Not Performed")],
                                     "text": "not enough valid signal"}}
    return {"valueQuantity": quantity(value, unit)}


def local(code, display):
    return {"coding": [coding(LOCAL_CS, code, display)], "text": display}


# id da noite: paciente + inicio (mesma noite reenviada nao duplica, QoS 1 pode repetir)
def night_id(msg):
    s = msg["summary"]
    start = s.get("night_start", "unknown").replace(":", "").replace("-", "")[:15]
    return f"{msg['patient_id']}-{start}"


# entrada do bundle: POST condicional pelo identifier (ifNoneExist)
def entry(full_url, resource, if_none_exist=None):
    req = {"method": "POST", "url": resource["resourceType"]}
    if if_none_exist:
        req["ifNoneExist"] = if_none_exist
    return {"fullUrl": full_url, "resource": resource, "request": req}


# ---------- decisao -> bundle ----------

# monta o Bundle transaction da noite (7 recursos), sem rede: da pra testar sem mqtt nem hapi
def decision_to_bundle(msg):
    s = msg["summary"]
    pid = msg["patient_id"]
    dev_id = s.get("device_id") or f"oximeter-{pid}"
    nid = night_id(msg)
    period = {"start": s["night_start"], "end": s["night_end"]}
    issued = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    method_txt = f"{s.get('criteria', '')} ({s.get('algorithm_version', '')})".strip()

    u = {k: new_urn() for k in ["patient", "device", "odi", "spo2", "quality", "risk", "report"]}
    pat_ref = {"reference": u["patient"]}
    dev_ref = {"reference": u["device"]}

    def ident(suffix):
        return [{"system": NIGHT_ID_SYSTEM, "value": f"{nid}-{suffix}"}]

    def ine(rtype, suffix):
        return f"identifier={NIGHT_ID_SYSTEM}|{nid}-{suffix}"

    # paciente sintetico: so o id do UCDDB, sem nome
    patient = {
        "resourceType": "Patient",
        "identifier": [{"system": PATIENT_ID_SYSTEM, "value": pid}],
        "active": True,
    }

    # oximetro de consumo operado pelo paciente (proveniencia: quem mediu)
    device = {
        "resourceType": "Device",
        "identifier": [{"system": DEVICE_ID_SYSTEM, "value": dev_id}],
        "status": "active",
        "deviceName": [{"name": "Consumer fingertip pulse oximeter (patient-operated)", "type": "user-friendly-name"}],
        "type": {"coding": [coding(SNOMED, *OXIMETER_CODE)], "text": "Pulse oximeter (consumer, home use)"},
        "patient": pat_ref,
        "note": [{"text": "Patient-operated consumer device. Signal processed on the edge; raw signal is not sent."}],
    }

    vital = [{"coding": [coding(OBS_CATEGORY, "vital-signs", "Vital Signs")]}]

    # ODI3 da noite + ODI4, numero de quedas e eventos por hora
    per_hour = s.get("events_per_hour") or []
    odi = {
        "resourceType": "Observation",
        "identifier": ident("odi3"),
        "status": "final",
        "category": vital,
        "code": {"coding": [coding(LOINC, *ODI_CODE)], "text": "ODI 3% (home pulse oximetry)"},
        "subject": pat_ref,
        "device": dev_ref,
        "performer": [pat_ref],
        "effectivePeriod": period,
        "issued": issued,
        **value_or_absent(s.get("odi3_per_h"), "/h"),
        "method": {"text": method_txt},
        "component": [
            {"code": local("odi4", "ODI 4% (desaturations >= 4% per hour of valid signal)"),
             **value_or_absent(s.get("odi4_per_h"), "/h")},
            {"code": local("n-desat-3pct", "Number of desaturations >= 3%"),
             **value_or_absent(s.get("n_desat_3pct"), "{events}")},
            # um valor por hora de gravacao (pro grafico de barras do dashboard)
            {"code": local("desat-events-per-hour", "Desaturations >= 3% per hour of recording"),
             "valueSampledData": {"origin": quantity(0, "{events}"), "period": 3600000,
                                  "dimensions": 1, "data": " ".join(str(int(x)) for x in per_hour) or "E"}},
        ],
        "note": [{"text": "ODI from home pulse oximetry; not equivalent to the polysomnography AHI"}],
    }
    # saida do modelo de janela da IA (rodou no edge): informacao de apoio, a sugestao vem da regra
    if s.get("ml_model"):
        odi["component"] += [
            {"code": local("window-model-event-minutes",
                           f"Minutes with apnea/hypopnea per hour of valid signal ({s['ml_model']}, supporting information)"),
             **value_or_absent(s.get("ml_event_minutes_per_h"), "/h")},
            {"code": local("window-model-minutes-per-hour", "Minutes with apnea/hypopnea per hour of recording (window model)"),
             "valueSampledData": {"origin": quantity(0, "min"), "period": 3600000, "dimensions": 1,
                                  "data": " ".join(str(int(x)) for x in s.get("ml_minutes_per_hour") or []) or "E"}},
        ]

    # SpO2 da noite: media, nadir e T90
    spo2 = {
        "resourceType": "Observation",
        "identifier": ident("spo2"),
        "status": "final",
        "category": vital,
        "code": {"coding": [coding(LOINC, *SPO2_CODE)], "text": "Overnight SpO2 summary"},
        "subject": pat_ref,
        "device": dev_ref,
        "performer": [pat_ref],
        "effectivePeriod": period,
        "issued": issued,
        "method": {"text": method_txt},
        "component": [
            {"code": local("mean-spo2", "Mean SpO2 over valid signal"), **value_or_absent(s.get("mean_spo2"), "%")},
            {"code": local("nadir-spo2", "Lowest SpO2 (nadir)"), **value_or_absent(s.get("nadir_spo2"), "%")},
            {"code": local("t90", "Time with SpO2 below 90% (T90)"), **value_or_absent(s.get("t90_min"), "min")},
        ],
    }

    # qualidade do sinal da noite (codigo local, lacuna do padrao)
    flags = s.get("quality_flags") or []
    quality = {
        "resourceType": "Observation",
        "identifier": ident("quality"),
        "status": "final",
        "category": [{"coding": [coding(OBS_CATEGORY, "procedure", "Procedure")]}],
        "code": local("valid-hours", "Hours of valid oximetry signal"),
        "subject": pat_ref,
        "device": dev_ref,
        "performer": [pat_ref],
        "effectivePeriod": period,
        "issued": issued,
        **value_or_absent(s.get("valid_hours"), "h"),
        "method": {"text": "edge quality gate (out of range, jumps > 4 points, missing, pulse, 60 s windows < 80% valid)"},
        "component": [
            {"code": local("valid-fraction", "Fraction of recorded time with valid signal"),
             **value_or_absent(s.get("valid_fraction"), "1")},
            {"code": local("recorded-hours", "Hours recorded"), **value_or_absent(s.get("recorded_hours"), "h")},
            {"code": local("missing-seconds", "Seconds that never arrived from the device"),
             **value_or_absent(s.get("missing_seconds", 0), "s")},
        ],
    }
    if flags:
        quality["note"] = [{"text": "Discarded segments: " + "; ".join(flags)}]

    obs_refs = [{"reference": u["odi"]}, {"reference": u["spo2"]}, {"reference": u["quality"]}]
    action = msg["suggested_action"]

    # a sugestao do sistema (regra), so sugestao
    risk = {
        "resourceType": "RiskAssessment",
        "identifier": ident("risk"),
        "extension": [{"url": EXT_SUGGESTED_ACTION, "valueCode": action}],
        "status": "preliminary",
        "subject": pat_ref,
        "occurrenceDateTime": s["night_end"],
        "method": {"coding": [coding(LOCAL_CS, msg.get("model_version", "unknown"))],
                   "text": f"Rule {msg.get('model_version')}: valid_hours < 4 -> repeat; ODI3 >= 15/h -> refer; else discharge"},
        "code": local("osa-screening", "Obstructive sleep apnea screening"),
        "basis": obs_refs,
        "prediction": [{
            "outcome": {"coding": [coding(SNOMED, *OSA_CODE)], "text": "Obstructive sleep apnea (AHI >= 15/h)"},
            "rationale": msg.get("reason", ""),
        }],
        "mitigation": ACTION_TEXT.get(action, action),
        "note": [{"text": f"{msg.get('reason', '')}. {DISCLAIMER}"}],
    }

    # laudo da noite: preliminar ate o enfermeiro revisar
    report = {
        "resourceType": "DiagnosticReport",
        "identifier": [{"system": NIGHT_ID_SYSTEM, "value": nid}],
        "extension": [{"url": EXT_SUGGESTED_ACTION, "valueCode": action}],
        "status": "preliminary",
        "category": [{"coding": [coding(DR_CATEGORY, "PF", "Pulmonary Function")]}],
        "code": local(REPORT_CODE, "Home overnight pulse oximetry screening"),
        "subject": pat_ref,
        "effectivePeriod": period,
        "issued": issued,
        "result": obs_refs,
        "conclusion": f"{ACTION_TEXT.get(action, action)}: {msg.get('reason', '')}. {DISCLAIMER}",
    }

    entries = [
        entry(u["patient"], patient, f"identifier={PATIENT_ID_SYSTEM}|{pid}"),
        entry(u["device"], device, f"identifier={DEVICE_ID_SYSTEM}|{dev_id}"),
        entry(u["odi"], odi, ine("Observation", "odi3")),
        entry(u["spo2"], spo2, ine("Observation", "spo2")),
        entry(u["quality"], quality, ine("Observation", "quality")),
        entry(u["risk"], risk, ine("RiskAssessment", "risk")),
        entry(u["report"], report, f"identifier={NIGHT_ID_SYSTEM}|{nid}"),
    ]
    return {"resourceType": "Bundle", "type": "transaction", "entry": entries}


# ---------- conversa com o hapi ----------

# no-cache: o hapi guarda o resultado de buscas iguais por ~1 min, e a fila mostraria noite ja revisada
HEADERS = {"Content-Type": "application/fhir+json", "Accept": "application/fhir+json", "Cache-Control": "no-cache"}


# manda o bundle e devolve o transaction-response
def post_bundle(bundle, base=FHIR_BASE):
    r = requests.post(base, json=bundle, headers=HEADERS, timeout=TIMEOUT_S)
    if r.status_code >= 400:
        raise RuntimeError(f"HAPI recusou o bundle ({r.status_code}): {r.text[:500]}")
    return r.json()


# "DiagnosticReport/123/_history/1" -> "DiagnosticReport/123"
def location_of(resp, rtype):
    for e in resp.get("entry", []):
        loc = e.get("response", {}).get("location", "")
        if loc.startswith(rtype + "/"):
            return "/".join(loc.split("/")[:2])
    return None


# o recurso foi criado agora? 201 = criou; 200 = ja existia (ifNoneExist achou a mesma noite)
def created_now(resp, rtype):
    for e in resp.get("entry", []):
        r = e.get("response", {})
        if r.get("location", "").startswith(rtype + "/"):
            return r.get("status", "").startswith("201")
    return False


# GET de volta: prova que gravou (busca encadeada pelo identifier do paciente)
def fetch_back(patient_id, base=FHIR_BASE):
    params = {"subject:Patient.identifier": f"{PATIENT_ID_SYSTEM}|{patient_id}",
              "_include": "DiagnosticReport:result", "_sort": "-_lastUpdated", "_count": 50}
    r = requests.get(f"{base}/DiagnosticReport", params=params, headers=HEADERS, timeout=TIMEOUT_S)
    r.raise_for_status()
    return r.json()


# resumo legivel do GET de volta (pra demo)
def print_fetch_back(bundle):
    for e in bundle.get("entry", []):
        res = e["resource"]
        rid = f"{res['resourceType']}/{res['id']}"
        if res["resourceType"] == "DiagnosticReport":
            print(f"  {rid} status={res['status']} periodo={res['effectivePeriod']['start']}", flush=True)
        elif res["resourceType"] == "Observation":
            code = res["code"]["coding"][0]
            val = res.get("valueQuantity")
            txt = f"{val['value']} {val['unit']}" if val else ", ".join(
                f"{c['code']['coding'][0]['code']}={c['valueQuantity']['value']}"
                for c in res.get("component", []) if "valueQuantity" in c)
            print(f"    {rid} {code['code']} ({res['code'].get('text')}): {txt}", flush=True)


# decisao -> bundle -> hapi -> GET de volta (usado pelo servico e pelo --send-example)
def handle_decision(msg, base=FHIR_BASE, verbose=True):
    bundle = decision_to_bundle(msg)
    resp = post_bundle(bundle, base)
    dr = location_of(resp, "DiagnosticReport")
    n = len(bundle["entry"])
    if created_now(resp, "DiagnosticReport"):
        print(f"{msg['patient_id']}: bundle ok ({n} recursos) -> {dr} preliminary "
              f"(sugestao: {msg['suggested_action']})", flush=True)
    else:
        # mesma noite reentregue: o hapi devolve o que ja tinha e nada muda (sem duplicar)
        print(f"{msg['patient_id']}: noite ja registrada em {dr}, nada gravado de novo "
              f"(sugestao recebida: {msg['suggested_action']})", flush=True)
    if verbose:
        print_fetch_back(fetch_back(msg["patient_id"], base))
    return dr


# ---------- servico mqtt ----------

def serve(broker="localhost", base=FHIR_BASE):
    import paho.mqtt.client as mqtt  # so precisa do paho quando roda o servico

    # inscreve toda vez q conecta (se o broker cair e voltar, inscreve de novo)
    def on_connect(client, userdata, flags, reason, props):
        if reason.is_failure:
            print(f"broker recusou a conexao: {reason}", flush=True)
            return
        client.subscribe(DECISION_TOPIC, qos=1)
        print(f"conectado em {broker}:{BROKER_PORT}, esperando decisoes em {DECISION_TOPIC}; fhir em {base}", flush=True)

    def on_message(client, userdata, msg):
        try:
            data = json.loads(msg.payload)
            data.setdefault("patient_id", msg.topic.split("/")[1])
            handle_decision(data, base)
        except json.JSONDecodeError:
            print(f"decisao invalida em {msg.topic}, ignorada", flush=True)
        except (requests.RequestException, RuntimeError, KeyError) as e:
            # nao derruba o servico se o hapi estiver fora
            print(f"erro ao gravar no fhir ({msg.topic}): {e}", flush=True)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="fhir-gateway")
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(broker, BROKER_PORT)
    try:
        client.loop_forever()
    except KeyboardInterrupt:
        print("parando o gateway", flush=True)
    finally:
        client.disconnect()


# ---------- teste rapido ----------

# decisao da noite 002 (numeros da secao 3.2 do handoff)
EXAMPLE_DECISION = {
    "patient_id": "ucddb002",
    "suggested_action": "refer",
    "reason": "ODI3 19.9/h >= 15/h with 6.2 h of valid signal",
    "rule_odi3_per_h": 19.9,
    "valid_hours": 6.23,
    "model_version": "rule-odi3-15-v1",
    "summary": {
        "patient_id": "ucddb002", "device_id": "oximeter-ucddb002",
        "night_start": "2026-12-07T00:11:04-03:00", "night_end": "2026-12-07T06:25:34-03:00",
        "quality_flags": ["sensor_off 00:11:04-00:11:20"], "missing_seconds": 0,
        "algorithm_version": "features-1.0",
        "recorded_hours": 6.24, "valid_hours": 6.23, "valid_fraction": 0.998,
        "n_desat_3pct": 124, "odi3_per_h": 19.9, "odi4_per_h": 6.4,
        "mean_spo2": 93.8, "nadir_spo2": 85.0, "t90_min": 2.1,
        "events_per_hour": [4, 34, 0, 32, 46, 7, 1],
        "criteria": "desat >= 3% vs max of previous 60 s, duration >= 10 s",
        "ml_model": "window-logistic-v1", "ml_event_minutes_per_h": 19.3,
        "ml_minutes_per_hour": [4, 36, 1, 33, 42, 3, 1],
    },
}


def self_test():
    b = decision_to_bundle(EXAMPLE_DECISION)
    res = {e["resource"]["resourceType"]: e["resource"] for e in b["entry"]}
    assert b["type"] == "transaction" and len(b["entry"]) == 7

    # toda referencia interna aponta pra um fullUrl do bundle
    urls = {e["fullUrl"] for e in b["entry"]}
    refs = []

    def walk(x):
        if isinstance(x, dict):
            if "reference" in x:
                refs.append(x["reference"])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(b)
    assert refs and all(r in urls for r in refs), "referencia solta no bundle"

    # codigos e valores
    obs = [e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == "Observation"]
    odi = next(o for o in obs if o["code"]["coding"][0]["code"] == "90567-9")
    assert odi["valueQuantity"]["value"] == 19.9 and odi["valueQuantity"]["code"] == "/h"
    assert odi["component"][2]["valueSampledData"]["data"] == "4 34 0 32 46 7 1"
    # saida do modelo de janela vem junto, como componente de apoio
    assert odi["component"][3]["valueQuantity"]["value"] == 19.3
    assert odi["component"][4]["valueSampledData"]["data"] == "4 36 1 33 42 3 1"
    spo2 = next(o for o in obs if o["code"]["coding"][0]["code"] == "59408-5")
    assert [c["valueQuantity"]["value"] for c in spo2["component"]] == [93.8, 85.0, 2.1]
    assert res["RiskAssessment"]["prediction"][0]["outcome"]["coding"][0]["code"] == "78275009"
    assert res["RiskAssessment"]["extension"][0]["valueCode"] == "refer"
    assert res["DiagnosticReport"]["status"] == "preliminary"
    assert "name" not in res["Patient"]   # paciente sem nome

    # todos os POST sao condicionais (QoS 1 pode reentregar a mesma decisao)
    assert all("ifNoneExist" in e["request"] for e in b["entry"])

    # nenhum sinal bruto no bundle (minimizacao)
    txt = json.dumps(b)
    assert '"spo2": [' not in txt and '"hr"' not in txt

    # noite sem sinal (repeat): sem null no json, ODI vira dataAbsentReason
    bad = json.loads(json.dumps(EXAMPLE_DECISION))
    bad.update(suggested_action="repeat", reason="only 0.0 h of valid signal (minimum 4 h)")
    bad["summary"].update(valid_hours=0.0, odi3_per_h=None, odi4_per_h=None, mean_spo2=float("nan"))
    bb = decision_to_bundle(bad)
    assert "null" not in json.dumps(bb) and "NaN" not in json.dumps(bb)
    bodi = next(e["resource"] for e in bb["entry"] if e["resource"].get("code", {}).get("coding", [{}])[0].get("code") == "90567-9")
    assert "dataAbsentReason" in bodi and "valueQuantity" not in bodi

    # resposta do hapi: 201 = noite nova, 200 = noite ja registrada (log diferente)
    nova = {"entry": [{"response": {"status": "201 Created", "location": "DiagnosticReport/7/_history/1"}}]}
    repetida = {"entry": [{"response": {"status": "200 OK", "location": "DiagnosticReport/7/_history/1"}}]}
    assert created_now(nova, "DiagnosticReport") and not created_now(repetida, "DiagnosticReport")
    assert location_of(repetida, "DiagnosticReport") == "DiagnosticReport/7"

    print(json.dumps(odi, indent=2))
    print("tudo certo")


# python fhir/fhir_gateway.py                -> servico mqtt
# python fhir/fhir_gateway.py --self-test    -> teste rapido (sem rede)
# python fhir/fhir_gateway.py --send-example -> manda a noite 002 de exemplo pro hapi e faz o GET
if __name__ == "__main__":
    p = argparse.ArgumentParser(description="gateway fhir: decisao da noite -> HAPI FHIR")
    p.add_argument("--self-test", action="store_true", help="roda o teste rapido sem rede")
    p.add_argument("--send-example", action="store_true", help="manda a decisao de exemplo da noite 002 pro hapi")
    p.add_argument("--broker", default="localhost")
    p.add_argument("--fhir", default=FHIR_BASE, help="url base do servidor fhir")
    args = p.parse_args()

    if args.self_test:
        self_test()
    elif args.send_example:
        handle_decision(EXAMPLE_DECISION, args.fhir)
    else:
        serve(args.broker, args.fhir)
