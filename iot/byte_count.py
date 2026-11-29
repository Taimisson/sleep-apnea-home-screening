# conta de bytes: noite inteira pelo MQTT (publicador) x resumo q sai do edge (G6)
# payload eh medido (json igual ao q vai pro broker); cabecalho MQTT eh calculado; TCP/IP eh estimativa

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

# pra conseguir importar ai/ e iot/ rodando daqui
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ai.load_ucddb import load_spo2
from iot.edge_consumer import SUMMARY_TOPIC, Edge
from iot.publisher import build_end_message, build_message

RESULTS_DIR = ROOT / "docs" / "results"

# IPv4 (20) + TCP (20) sem opcoes, supondo 1 segmento por mensagem e sem contar os ACK do TCP
TCPIP_PER_PACKET = 40


# tamanho do PUBLISH no MQTT 3.1.1: cabecalho fixo + topico + packet id (qos > 0) + payload
# no qos 1 soma o PUBACK (4 bytes) q volta do broker
def mqtt_bytes(topic, payload_len, qos):
    remaining = 2 + len(topic.encode()) + (2 if qos else 0) + payload_len
    rl = 1 if remaining < 128 else 2 if remaining < 16384 else 3 if remaining < 2097152 else 4
    return 1 + rl + remaining + (4 if qos else 0)


# mede a noite: payloads do publicador e o resumo do edge feito a partir deles
def count(sid):
    rec = load_spo2(sid, with_pulse=True)
    fs = int(rec["fs"])
    n = len(rec["spo2"]) // fs
    pid = f"ucddb{sid}"
    raw_topic = f"home/{pid}/oximeter/raw"
    control_topic = f"home/{pid}/oximeter/control"

    edge = Edge(log=lambda s: None)
    raw_payload = raw_mqtt = 0
    for seq in range(n):
        payload = json.dumps(build_message(rec, sid, seq), allow_nan=False)   # igual ao publisher.py
        size = len(payload.encode())
        raw_payload += size
        raw_mqtt += mqtt_bytes(raw_topic, size, qos=0)
        edge.on_raw(pid, json.loads(payload))
    end = json.dumps(build_end_message(0, n - 1))
    end_size = len(end.encode())

    summary, _ = edge.on_end(pid, json.loads(end))
    summ = json.dumps(summary, allow_nan=False)   # igual ao edge_consumer.py
    summ_size = len(summ.encode())

    up_payload = raw_payload + end_size
    up_mqtt = raw_mqtt + mqtt_bytes(control_topic, end_size, qos=1)
    down_mqtt = mqtt_bytes(SUMMARY_TOPIC.format(patient_id=pid), summ_size, qos=1)
    return {
        "subject": sid,
        "raw_messages": n,
        "raw_payload_mean_bytes": round(raw_payload / n, 1),
        "stream_payload_bytes": up_payload,
        "stream_mqtt_bytes": up_mqtt,
        "stream_tcpip_est_bytes": up_mqtt + (n + 2) * TCPIP_PER_PACKET,
        "summary_payload_bytes": summ_size,
        "summary_mqtt_bytes": down_mqtt,
        "summary_tcpip_est_bytes": down_mqtt + 2 * TCPIP_PER_PACKET,
        "reduction_factor_payload": round(up_payload / summ_size),
        "reduction_pct_payload": round(100 * (1 - summ_size / up_payload), 3),
        "reduction_factor_mqtt": round(up_mqtt / down_mqtt),
        "odi3_per_h": summary["odi3_per_h"],
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="bytes da noite inteira x resumo do edge")
    p.add_argument("--subject", default="002")
    args = p.parse_args()

    # teste rapido do calculo do cabecalho
    assert mqtt_bytes("a", 10, qos=0) == 1 + 1 + (2 + 1 + 10)            # 15
    assert mqtt_bytes("a", 10, qos=1) == 1 + 1 + (2 + 1 + 2 + 10) + 4    # 21 com puback
    assert mqtt_bytes("a", 200, qos=0) == 1 + 2 + (2 + 1 + 200)          # remaining length em 2 bytes

    r = count(args.subject)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([r]).to_csv(RESULTS_DIR / "byte_count.csv", index=False)
    for k, v in r.items():
        print(f"{k}: {v}")
    print(f"noite inteira {r['stream_payload_bytes'] / 1e6:.2f} MB de payload x resumo {r['summary_payload_bytes']} bytes "
          f"-> {r['reduction_factor_payload']}x menos ({r['reduction_pct_payload']}% a menos)")
    print("tudo certo")
