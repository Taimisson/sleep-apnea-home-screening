# edge do "celular": recebe o oximetro por MQTT, monta a noite e publica so o resumo
# usa as mesmas funcoes da IA (common/features.py) e o portao (iot/quality_gate.py)

import argparse
import json
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import paho.mqtt.client as mqtt

# pra conseguir importar common/, ai/ e iot/ rodando daqui
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common.features import detect_desaturations, night_summary, to_1hz
from iot.quality_gate import quality_gate

# modelo de janela da IA roda aqui no edge (so sai a contagem de minutos, nunca o sinal)
# se o modelo nao estiver disponivel a noite segue so com a regra
try:
    from ai.window_model import score_night
except Exception as e:  # sklearn/joblib ou o arquivo do modelo faltando
    print(f"modelo de janela indisponivel ({e}), seguindo so com a regra", flush=True)
    score_night = None

# topicos e qos (contrato 4.1, 4.2 e 4.3)
RAW_TOPIC = "home/+/oximeter/raw"
CONTROL_TOPIC = "home/+/oximeter/control"
SUMMARY_TOPIC = "home/{patient_id}/oximeter/summary"
BROKER_PORT = 1883

ALGORITHM_VERSION = "features-1.0"
LOG_CONTEXT_S = 60      # segundos antes do minuto pra linha de base das quedas no log

# motivo do portao -> texto do log ao vivo
LOG_REASON = {
    "missing": "sem conexao", "no_signal": "sem sinal", "sensor_off": "sensor solto",
    "pulse_invalid": "pulso invalido", "artifact": "movimento", "frozen": "sensor travado",
    "low_quality_window": "janela ruim",
}


# lista do json pra vetor: null vira NaN; tamanho errado vira segundo todo NaN
def to_array(values, fs):
    if not isinstance(values, list) or len(values) != fs:
        return np.full(fs, np.nan)
    return np.array([np.nan if x is None else x for x in values], dtype=float)


# NaN vira null pro json continuar valido (noite sem nenhum segundo bom)
def json_safe(d):
    return {k: None if isinstance(v, float) and math.isnan(v) else v for k, v in d.items()}


# buffer de UM paciente, indexado por seq
class NightBuffer:
    def __init__(self, patient_id):
        self.patient_id = patient_id
        self.device_id = None
        self.fs = None
        self.t0 = None          # horario do seq 0 (ts - seq), serve pra qualquer seq
        self.samples = {}       # seq -> (spo2, hr) com fs amostras cada
        self.pulse_supplied = set()
        self.duplicates = 0
        self.rejected = 0
        self.next_log_min = None

    # guarda 1 segundo; devolve False se for duplicada ou invalida
    def add(self, msg):
        seq = int(msg["seq"])
        fs = int(msg["fs_hz"])
        if seq < 0 or fs <= 0 or (self.fs is not None and fs != self.fs):
            self.rejected += 1
            return False
        if seq in self.samples:
            self.duplicates += 1
            return False
        t0 = datetime.fromisoformat(msg["ts"]) - timedelta(seconds=seq)
        self.fs = fs
        self.t0 = self.t0 or t0
        self.device_id = self.device_id or msg.get("device_id")
        self.samples[seq] = (to_array(msg.get("spo2"), fs), to_array(msg.get("hr"), fs))
        if "hr" in msg:
            self.pulse_supplied.add(seq)
        return True

    # horario original de um seq, mesmo q o pacote dele nao tenha chegado
    def ts(self, seq):
        return self.t0 + timedelta(seconds=seq)

    # vetores de 8 Hz de first a last (NaN onde faltou) + mascara por segundo do q nao chegou
    def series(self, first, last):
        n, fs = last - first + 1, self.fs
        spo2, hr = np.full(n * fs, np.nan), np.full(n * fs, np.nan)
        missing = np.ones(n, dtype=bool)
        for i, seq in enumerate(range(first, last + 1)):
            got = self.samples.get(seq)
            if got is not None:
                spo2[i * fs:(i + 1) * fs], hr[i * fs:(i + 1) * fs] = got
                missing[i] = False
        return spo2, hr, missing


# mesma conta do processamento local: to_1hz -> quality_gate -> night_summary
def gate_span(buf, first, last):
    spo2, hr, missing = buf.series(first, last)
    spo2_1hz, out_of_range = to_1hz(spo2, buf.fs)
    pulse_1hz, _ = to_1hz(hr, buf.fs)
    if not any(seq in buf.pulse_supplied for seq in range(first, last + 1)):
        pulse_1hz = None   # canal de pulso nao veio: regra do pulso nao se aplica
    gate = quality_gate(spo2_1hz, out_of_range, missing, pulse_1hz, start=buf.ts(first).strftime("%H:%M:%S"))
    return spo2_1hz, gate


# resumo da noite no formato 4.3 (sem sinal bruto)
def build_summary(buf, first, last):
    spo2_1hz, gate = gate_span(buf, first, last)
    summ = night_summary(spo2_1hz, gate["invalid"])
    ml = {}
    if score_night is not None:
        try:
            ml = score_night(spo2_1hz, gate["invalid"])
        except Exception as e:
            print(f"{buf.patient_id}: modelo de janela falhou ({e}), resumo sai so com a regra", flush=True)
    return json_safe({
        "patient_id": buf.patient_id,
        "device_id": buf.device_id,
        "night_start": buf.ts(first).isoformat(),
        "night_end": buf.ts(last + 1).isoformat(),
        "quality_flags": gate["quality_flags"],
        "missing_seconds": gate["missing_seconds"],
        "algorithm_version": ALGORITHM_VERSION,
        **summ,
        **ml,
    })


# linha do log ao vivo de 1 minuto de sinal (so visao do dispositivo, o resumo final eh o q vale)
def minute_line(buf, a, b):
    hhmm = buf.ts(a).strftime("%H:%M")
    s1, g = gate_span(buf, a, b - 1)
    bad = int(g["invalid"].sum())
    if bad == len(s1):
        reason = max(g["seconds_by_reason"], key=g["seconds_by_reason"].get)
        return f"{buf.patient_id} [{hhmm}] descartado ({LOG_REASON[reason]})"

    # quedas q comecam neste minuto, com ate 60 s antes pra linha de base
    lo = max(a - LOG_CONTEXT_S, min(buf.samples))
    ctx, gc = gate_span(buf, lo, b - 1)
    v = np.where(gc["invalid"], np.nan, ctx)
    ev = detect_desaturations(v)
    n_ev = int((ev["start_s"] >= a - lo).sum())
    low = np.nanmin(np.where(g["invalid"], np.nan, s1))
    extra = f" - {bad} s descartados" if bad else ""
    return f"{buf.patient_id} [{hhmm}] ok - SpO2 min {low:.0f} - {n_ev} quedas{extra}"


# logica do edge sem MQTT (pra testar sem broker)
class Edge:
    def __init__(self, log=print):
        self.buffers = {}
        self.log = log

    # 1 mensagem de amostras: guarda e loga os minutos q ja passaram
    def on_raw(self, patient_id, msg):
        buf = self.buffers.setdefault(patient_id, NightBuffer(patient_id))
        if not buf.add(msg):
            return
        minute = int(msg["seq"]) // 60
        if buf.next_log_min is None:
            buf.next_log_min = minute
        while buf.next_log_min < minute:
            self.log_minute(buf, buf.next_log_min)
            buf.next_log_min += 1

    def log_minute(self, buf, m, first=None, last=None):
        a = max(m * 60, min(buf.samples) if first is None else first)
        b = (m + 1) * 60 if last is None else min((m + 1) * 60, last + 1)
        if a < b:
            self.log(minute_line(buf, a, b))

    # fim da noite: devolve o resumo (ou None) e o buffer q ele fecha
    def on_end(self, patient_id, msg):
        buf = self.buffers.get(patient_id)
        if buf is None or not buf.samples:
            self.log(f"{patient_id}: end_of_night sem amostras, ignorado")
            return None, None
        last = int(msg["last_seq"])
        first = msg.get("first_seq")
        if first is None:   # publicador antigo: usa o menor seq recebido
            first = min(buf.samples)
            self.log(f"{patient_id}: end_of_night sem first_seq, usando {first}")
        first = int(first)
        if first > last:
            self.log(f"{patient_id}: end_of_night com first_seq > last_seq, ignorado")
            return None, None

        # loga os minutos q ainda faltavam
        for m in range(max(buf.next_log_min or 0, first // 60), last // 60 + 1):
            self.log_minute(buf, m, first, last)
        summary = build_summary(buf, first, last)
        self.log(f"{patient_id}: noite {first}-{last}, {summary['missing_seconds']} s faltando, "
                 f"{buf.duplicates} duplicadas -> ODI3 {summary['odi3_per_h']}/h, "
                 f"{summary['valid_hours']} h validas"
                 + (f", modelo: {summary['ml_event_minutes_per_h']} min com evento/h" if "ml_model" in summary else ""))
        return summary, buf

    # buffer so sai depois q o broker confirmou o resumo (puback do qos 1)
    def clear(self, patient_id, buf):
        if self.buffers.get(patient_id) is buf:
            del self.buffers[patient_id]


# servico mqtt
def serve(broker="localhost"):
    edge = Edge(log=lambda s: print(s, flush=True))
    pending = {}   # mid -> (patient_id, buffer)

    def on_connect(client, userdata, flags, reason, props):
        if reason.is_failure:
            print(f"broker recusou a conexao: {reason}", flush=True)
            return
        client.subscribe([(RAW_TOPIC, 0), (CONTROL_TOPIC, 1)])
        print(f"conectado em {broker}:{BROKER_PORT}, ouvindo {RAW_TOPIC} e {CONTROL_TOPIC}", flush=True)

    def on_message(client, userdata, msg):
        patient_id = msg.topic.split("/")[1]
        try:
            data = json.loads(msg.payload)
            if msg.topic.endswith("/raw"):
                edge.on_raw(patient_id, data)
            elif data.get("event") == "end_of_night":
                summary, buf = edge.on_end(patient_id, data)
                if summary is not None:
                    topic = SUMMARY_TOPIC.format(patient_id=patient_id)
                    info = client.publish(topic, json.dumps(summary, allow_nan=False), qos=1)
                    if info.rc == mqtt.MQTT_ERR_SUCCESS:
                        pending[info.mid] = (patient_id, buf)
                    else:
                        print(f"{patient_id}: falha ao publicar o resumo (rc {info.rc}), buffer mantido", flush=True)
        except (ValueError, KeyError, TypeError) as e:
            print(f"mensagem invalida em {msg.topic} ({e}), ignorada", flush=True)

    def on_publish(client, userdata, mid, reason, props):
        if mid in pending:
            patient_id, buf = pending.pop(mid)
            edge.clear(patient_id, buf)
            print(f"{patient_id}: resumo confirmado -> {SUMMARY_TOPIC.format(patient_id=patient_id)}", flush=True)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="edge-consumer")
    client.on_connect = on_connect
    client.on_message = on_message
    client.on_publish = on_publish
    client.connect(broker, BROKER_PORT)
    try:
        client.loop_forever()
    except KeyboardInterrupt:
        print("parando o edge", flush=True)
    finally:
        client.disconnect()


# teste rapido sem broker: python iot/edge_consumer.py --self-test
def self_test():
    import random
    from ai.decision_service import decide
    from ai.load_ucddb import load_spo2
    from iot.publisher import build_end_message, build_message

    contract = {"patient_id", "device_id", "night_start", "night_end", "quality_flags",
                "missing_seconds", "algorithm_version", "recorded_hours", "valid_hours",
                "valid_fraction", "n_desat_3pct", "odi3_per_h", "odi4_per_h", "mean_spo2",
                "nadir_spo2", "t90_min", "events_per_hour", "criteria"}
    # saida do modelo de janela (so quando o modelo esta disponivel)
    if score_night is not None:
        contract |= {"ml_model", "ml_event_minutes_per_h", "ml_minutes_per_hour"}

    # mensagens como chegam do broker (passa pelo json)
    def msgs(rec, sid, seqs):
        return [json.loads(json.dumps(build_message(rec, sid, s), allow_nan=False)) for s in seqs]

    def run(messages, first, last, pid, edge=None):
        edge = edge or Edge(log=lambda s: None)
        for m in messages:
            edge.on_raw(pid, m)
        summ, buf = edge.on_end(pid, build_end_message(first, last))
        if summ is not None:
            edge.clear(pid, buf)
        return summ, edge

    # referencia local: mesmas funcoes, direto no vetor (NaN e missing onde nao chegou)
    def local(rec, first, last, lost=()):
        fs = int(rec["fs"])
        s = rec["spo2"][first * fs:(last + 1) * fs].astype(float)
        p = rec["pulse"][first * fs:(last + 1) * fs].astype(float)
        miss = np.zeros(last - first + 1, dtype=bool)
        for seq in lost:
            s[(seq - first) * fs:(seq - first + 1) * fs] = np.nan
            p[(seq - first) * fs:(seq - first + 1) * fs] = np.nan
            miss[seq - first] = True
        s1, oor = to_1hz(s, fs)
        p1, _ = to_1hz(p, fs)
        t0 = (datetime.strptime(rec["start"], "%H:%M:%S") + timedelta(seconds=first)).strftime("%H:%M:%S")
        g = quality_gate(s1, oor, miss, p1, start=t0)
        return {**night_summary(s1, g["invalid"]), "quality_flags": g["quality_flags"], "missing_seconds": g["missing_seconds"]}

    def same(summ, ref):
        return all(summ[k] == v for k, v in ref.items())

    # sinal sintetico de 10 min com 3 quedas de 4 pontos por 20 s
    n = 600
    spo2 = np.full(n * 8, 96.0)
    for a in (120, 300, 480):
        spo2[a * 8:(a + 20) * 8] = 92.0
    fake = {"spo2": spo2, "pulse": np.full(n * 8, 62.0) + np.arange(n * 8) % 3, "fs": 8.0, "start": "23:55:00"}
    all_msgs = msgs(fake, "900", range(n))

    # 1. noite limpa: campos do contrato e igual ao local
    clean, _ = run(all_msgs, 0, n - 1, "ucddb900")
    assert set(clean) == contract, set(clean) ^ contract
    assert clean["n_desat_3pct"] == 3 and clean["missing_seconds"] == 0
    assert same(clean, local(fake, 0, n - 1))
    assert clean["night_start"] == "2026-12-07T23:55:00-03:00"
    assert clean["night_end"] == "2026-12-08T00:05:00-03:00"   # virada da meia noite
    json.dumps(clean, allow_nan=False)

    # 2. duplicadas: ignoradas, resumo igual
    edge = Edge(log=lambda s: None)
    for m in all_msgs[:50]:
        edge.on_raw("ucddb900", m)
    assert edge.buffers["ucddb900"].duplicates == 0
    summ, _ = run(all_msgs + all_msgs[100:150], 0, n - 1, "ucddb900", edge)
    assert summ == clean and "ucddb900" not in edge.buffers   # buffer limpo

    # 3. fora de ordem: mesmo resumo
    shuffled = all_msgs[:]
    random.Random(1).shuffle(shuffled)
    assert run(shuffled, 0, n - 1, "ucddb900")[0] == clean

    # 4. perdas no meio: segundos NaN, contados, igual ao local com a mesma mascara
    lost = set(range(200, 215)) | {400}
    summ, _ = run([m for m in all_msgs if m["seq"] not in lost], 0, n - 1, "ucddb900")
    assert summ["missing_seconds"] == 16 and summ["valid_hours"] < clean["valid_hours"]
    assert "missing 23:58:20-23:58:35" in summ["quality_flags"]
    assert same(summ, local(fake, 0, n - 1, lost))

    # 5. recorte com o primeiro e o ultimo pacote perdidos: horarios reconstruidos pelo seq
    first, last = 60, 179
    cut = [m for m in all_msgs if first < m["seq"] < last]
    summ, _ = run(cut, first, last, "ucddb900")
    assert summ["night_start"] == "2026-12-07T23:56:00-03:00"   # ts do seq 60, q nao chegou
    assert summ["night_end"] == "2026-12-07T23:58:00-03:00"     # ts do seq 179 + 1 s
    assert summ["missing_seconds"] == 2 and summ["recorded_hours"] == round(120 / 3600, 2)
    assert same(summ, local(fake, first, last, {first, last}))

    # 6. dois pacientes intercalados: buffers separados
    other = fake | {"spo2": np.full(n * 8, 97.0)}
    other_msgs = msgs(other, "901", range(n))
    edge = Edge(log=lambda s: None)
    for a, b in zip(all_msgs, other_msgs):
        edge.on_raw("ucddb900", a)
        edge.on_raw("ucddb901", b)
    s901, buf901 = edge.on_end("ucddb901", build_end_message(0, n - 1))
    edge.clear("ucddb901", buf901)
    assert s901["n_desat_3pct"] == 0 and s901["device_id"] == "oximeter-ucddb901"
    assert "ucddb900" in edge.buffers and "ucddb901" not in edge.buffers
    s900, _ = edge.on_end("ucddb900", build_end_message(0, n - 1))
    assert s900 == clean

    # 7. noite toda com null: json valido e a decisao pede pra repetir
    empty = fake | {"spo2": np.full(n * 8, np.nan)}
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)   # nanmean de tudo NaN
        summ, _ = run(msgs(empty, "902", range(n)), 0, n - 1, "ucddb902")
    assert summ["odi3_per_h"] is None and summ["mean_spo2"] is None
    json.dumps(summ, allow_nan=False)
    assert decide(summ)["suggested_action"] == "repeat"

    # canal ausente x canal presente com pulso invalido
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        no_pulse = [{k: v for k, v in m.items() if k != "hr"} for m in all_msgs]
        summ, _ = run(no_pulse, 0, n - 1, "ucddb900")
        assert summ == clean

        invalid_pulse = [dict(m, hr=[None] * 8) for m in all_msgs]
        summ, _ = run(invalid_pulse, 0, n - 1, "ucddb900")
        assert summ["valid_hours"] == 0
        assert summ["missing_seconds"] == 0
        assert decide(summ)["suggested_action"] == "repeat"

    # 8. fim sem amostras ou com first > last: nada publicado
    assert Edge(log=lambda s: None).on_end("ucddb903", build_end_message(0, 10)) == (None, None)

    # 9. log ao vivo: 1 linha por minuto + linha final, minuto sem conexao aparece
    lines = []
    run([m for m in all_msgs if not 180 <= m["seq"] < 240], 0, n - 1, "ucddb900", Edge(log=lines.append))
    assert len(lines) == 11, len(lines)
    assert lines[2] == "ucddb900 [23:57] ok - SpO2 min 92 - 1 quedas", lines[2]
    assert lines[3] == "ucddb900 [23:58] descartado (sem conexao)", lines[3]

    # 10. noite 002 inteira, embaralhada, com duplicadas: igual ao processamento local
    rec = load_spo2("002", with_pulse=True)
    n2 = len(rec["spo2"]) // int(rec["fs"])
    night = msgs(rec, "002", range(n2))
    random.Random(2).shuffle(night)
    summ, _ = run(night + night[:500], 0, n2 - 1, "ucddb002")
    ref = local(rec, 0, n2 - 1)
    assert same(summ, ref), {k: (summ[k], v) for k, v in ref.items() if summ[k] != v}
    assert summ["odi3_per_h"] == 19.9 and summ["night_start"] == "2026-12-07T00:11:04-03:00"
    s1, oor = to_1hz(rec["spo2"], rec["fs"])
    from common.features import basic_invalid_mask
    basic = night_summary(s1, basic_invalid_mask(s1, oor))
    print(f"noite 002 edge: ODI3 {summ['odi3_per_h']}/h, {summ['valid_hours']} h validas "
          f"(local com o portao: {ref['odi3_per_h']}/h, {ref['valid_hours']} h; "
          f"mascara basica: {basic['odi3_per_h']}/h, {basic['valid_hours']} h)")
    print(f"decisao: {decide(summ)['suggested_action']}, resumo com {len(json.dumps(summ))} bytes")
    print("tudo certo")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="edge: recebe o oximetro por MQTT e publica o resumo da noite")
    p.add_argument("--broker", default="localhost")
    p.add_argument("--self-test", action="store_true", help="roda o teste rapido sem broker")
    args = p.parse_args()

    if args.self_test:
        self_test()
    else:
        serve(args.broker)
