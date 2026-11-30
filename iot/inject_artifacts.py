# injeta artefatos de casa numa noite limpa e compara o ODI3 sem mascara, com a mascara basica e com o portao
# sensor solto, movimento e perda de conexao; semente fixa pra reproduzir

import argparse
import json
import sys
import time
import warnings
from pathlib import Path

import matplotlib
matplotlib.use("Agg")  # salva a figura sem abrir janela
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

# pra conseguir importar ai/, common/ e iot/ rodando daqui
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ai.decision_service import decide
from ai.load_ucddb import list_subjects, load_spo2
from common.features import basic_invalid_mask, night_summary, to_1hz
from iot.quality_gate import quality_gate

RESULTS_DIR = ROOT / "docs" / "results"
FIGURES_DIR = ROOT / "docs" / "figures"

SEED = 2026

# artefatos (handoff G5)
SENSOR_OFF_S = (30, 180)   # SpO2 = 0
MOTION_S = (5, 20)         # picos de +-10 pontos
MOTION_PTS = 10
LOSS_S = (5, 120)          # segundos q nao chegam

# eventos por hora de gravacao de cada tipo (definidos antes de rodar, nao ajustados no resultado)
PROFILES = {
    "moderate": {"motion": 4, "sensor_off": 1, "loss": 2},
    "heavy": {"motion": 20, "sensor_off": 12, "loss": 6},
}
SCENARIOS = ["clean", *PROFILES]
MASKS = ["none", "basic", "gate"]   # sem mascara / basic_invalid_mask / quality_gate completo
KEEP = ["recorded_hours", "valid_hours", "odi3_per_h", "odi4_per_h", "n_desat_3pct",
        "mean_spo2", "nadir_spo2", "t90_min"]

# cores da figura (categorico na ordem fixa)
COLORS = {"none": "#257de0", "basic": "#f47230", "gate": "#00b894"}
LABELS = {"none": "no mask", "basic": "basic mask", "gate": "quality gate"}


# gerador proprio de cada noite e perfil: mesmo resultado em qualquer ordem
def rng_for(sid, scenario):
    return np.random.default_rng([SEED, int(sid), SCENARIOS.index(scenario)])


# noite sem artefato injetado (no formato do inject)
def clean_signal(rec):
    fs = int(rec["fs"])
    n = len(rec["spo2"]) // fs
    return {"spo2": rec["spo2"][:n * fs].astype(float), "pulse": rec["pulse"][:n * fs].astype(float),
            "missing": np.zeros(n, dtype=bool), "truth": np.full(n, "", dtype="<U10"),
            "fs": fs, "start": rec["start"]}


# injeta os artefatos; truth = o q foi injetado em cada segundo (o ultimo ganha)
def inject(rec, profile, rng):
    sig = clean_signal(rec)
    fs, n = sig["fs"], len(sig["missing"])
    spo2, pulse = sig["spo2"].copy(), sig["pulse"].copy()
    missing, truth = sig["missing"].copy(), sig["truth"].copy()
    hours = n / 3600

    def events(rate, lo, hi):
        for _ in range(round(rate * hours)):
            d = int(rng.integers(lo, hi + 1))
            a = int(rng.integers(0, n - d + 1))
            yield a, a + d

    # movimento: +-10 pontos sorteado a cada segundo (oximetro nao mostra mais q 100)
    for a, b in events(profile["motion"], *MOTION_S):
        jump = np.repeat(rng.choice([-MOTION_PTS, MOTION_PTS], size=b - a), fs)
        spo2[a * fs:b * fs] = np.clip(spo2[a * fs:b * fs] + jump, 0, 100)
        truth[a:b] = "motion"

    # sensor solto: SpO2 e pulso zerados
    for a, b in events(profile["sensor_off"], *SENSOR_OFF_S):
        spo2[a * fs:b * fs] = 0
        pulse[a * fs:b * fs] = 0
        truth[a:b] = "sensor_off"

    # perda de conexao: o segundo nao chega (NaN e missing)
    for a, b in events(profile["loss"], *LOSS_S):
        spo2[a * fs:b * fs] = np.nan
        pulse[a * fs:b * fs] = np.nan
        missing[a:b] = True
        truth[a:b] = "loss"

    return sig | {"spo2": spo2, "pulse": pulse, "missing": missing, "truth": truth}


# resumo da noite com uma das tres mascaras
def evaluate(sig, mask):
    s1, oor = to_1hz(sig["spo2"], sig["fs"])
    p1, _ = to_1hz(sig["pulse"], sig["fs"])
    if mask == "none":
        invalid = np.zeros(len(s1), dtype=bool)
    elif mask == "basic":
        invalid = basic_invalid_mask(s1, oor)
    else:
        invalid = quality_gate(s1, oor, sig["missing"], p1, start=sig["start"])["invalid"]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)   # nanmean de noite toda NaN
        return night_summary(s1, invalid), invalid


# todas as combinacoes de cenario e mascara de uma noite
def run_subject(sid):
    rec = load_spo2(sid, with_pulse=True)
    rows = []
    for scen in SCENARIOS:
        sig = clean_signal(rec) if scen == "clean" else inject(rec, PROFILES[scen], rng_for(sid, scen))
        art = sig["truth"] != ""
        for mask in MASKS:
            summ, inv = evaluate(sig, mask)
            rows.append({
                "subject": sid, "scenario": scen, "mask": mask,
                **{k: summ[k] for k in KEEP},
                "artifact_s": int(art.sum()),
                "artifact_caught": round(float((inv & art).sum() / art.sum()), 3) if art.any() else None,
                "other_s_discarded": int((inv & ~art).sum()),
                "suggested_action": decide(summ)["suggested_action"],
            })
    return rows


# figura: (a) noite 002, (b) ODI3 com artefato moderado x limpo, (c) horas validas com o portao
def plot(df, path, sid="002"):
    fig, axes = plt.subplots(1, 3, figsize=(15, 4.6))

    ax = axes[0]
    one = df[df["subject"] == sid]
    x = np.arange(len(SCENARIOS))
    for i, mask in enumerate(MASKS):
        vals = [one[(one["scenario"] == s) & (one["mask"] == mask)]["odi3_per_h"].iloc[0] for s in SCENARIOS]
        vals = [np.nan if v is None else v for v in vals]
        bars = ax.bar(x + (i - 1) * 0.27, vals, 0.25, color=COLORS[mask], label=LABELS[mask],
                      edgecolor="white", linewidth=1)
        ax.bar_label(bars, fmt="%.1f", fontsize=8, color="#191919")
    ax.axhline(15, color="#666666", lw=1, ls="--", label="cutoff 15/h")
    ax.set_xticks(x, SCENARIOS)
    ax.set_ylabel("ODI3 (/h)")
    ax.set_title(f"(a) night {sid}: ODI3 by scenario and mask", fontsize=10)
    ax.legend(frameon=False, fontsize=8)

    ax = axes[1]
    ref = df[(df["scenario"] == "clean") & (df["mask"] == "gate")].set_index("subject")["odi3_per_h"]
    for mask in ["none", "gate"]:
        y = df[(df["scenario"] == "moderate") & (df["mask"] == mask)].set_index("subject")["odi3_per_h"]
        ax.scatter(ref, y.loc[ref.index], s=36, color=COLORS[mask], label=f"moderate, {LABELS[mask]}",
                   edgecolor="white", linewidth=1, zorder=3)
    lim = [0, max(ref.max(), 1) * 1.1]
    ax.plot(lim, lim, color="#666666", lw=1, zorder=1)
    ax.set_xlabel("ODI3 clean night, quality gate (/h)")
    ax.set_ylabel("ODI3 with artifacts (/h)")
    ax.set_title("(b) 25 nights, moderate artifacts", fontsize=10)
    ax.legend(frameon=False, fontsize=8)

    ax = axes[2]
    for i, scen in enumerate(SCENARIOS):
        v = df[(df["scenario"] == scen) & (df["mask"] == "gate")]["valid_hours"]
        jitter = np.random.default_rng(SEED).uniform(-0.12, 0.12, len(v))
        ax.scatter(np.full(len(v), i) + jitter, v, s=30, color=COLORS["gate"], edgecolor="white", linewidth=1)
    ax.axhline(4, color="#666666", lw=1, ls="--")
    ax.text(len(SCENARIOS) - 0.5, 4, "4 h -> repeat", ha="right", va="bottom", fontsize=8, color="#666666")
    ax.set_xticks(range(len(SCENARIOS)), SCENARIOS)
    ax.set_ylabel("valid hours (quality gate)")
    ax.set_title("(c) 25 nights, valid signal after the gate", fontsize=10)

    for ax in axes:
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(axis="y", color="#e5e5e5", lw=0.8)
        ax.set_axisbelow(True)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


# experimento completo: csv + figura
def run_all():
    rows = []
    for sid in list_subjects():
        rows += run_subject(sid)
        print(f"noite {sid} ok", flush=True)
    df = pd.DataFrame(rows)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    FIGURES_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(RESULTS_DIR / "artifact_test.csv", index=False)
    plot(df, FIGURES_DIR / "artifact_test.png")

    # resumo pro relatorio
    piv = df.pivot_table(index=["scenario", "mask"], values=["odi3_per_h", "valid_hours"], aggfunc="median")
    print(piv.round(2).to_string())
    ref = df[(df["scenario"] == "clean") & (df["mask"] == "gate")].set_index("subject")
    for scen in PROFILES:
        for mask in MASKS:
            d = df[(df["scenario"] == scen) & (df["mask"] == mask)].set_index("subject")
            err = (d["odi3_per_h"].astype(float) - ref["odi3_per_h"]).abs()
            same = (d["suggested_action"] == ref["suggested_action"]).sum()
            print(f"{scen:8s} {mask:5s}: |ODI3 - limpo| mediana {err.median():.1f}/h, max {err.max():.1f}/h, "
                  f"mesma sugestao {same}/{len(d)}, repeat {(d['suggested_action'] == 'repeat').sum()}")
    print(f"salvo {RESULTS_DIR / 'artifact_test.csv'} e {FIGURES_DIR / 'artifact_test.png'}")


# demo: toca a noite com artefatos pelo MQTT no mesmo formato do publicador
def publish(sid, scenario, speed, broker):
    from iot.publisher import build_end_message, build_message, connect

    rec = load_spo2(sid, with_pulse=True)
    sig = inject(rec, PROFILES[scenario], rng_for(sid, scenario))
    fake = rec | {"spo2": sig["spo2"], "pulse": sig["pulse"]}
    n = len(sig["missing"])
    pid = f"ucddb{sid}"
    print(f"tocando {pid} com artefatos '{scenario}' a {speed:g}x, {int(sig['missing'].sum())} s sem enviar", flush=True)

    client = connect(broker, f"artifacts-{pid}")
    try:
        t0 = time.monotonic()
        for seq in range(n):
            delay = t0 + seq / speed - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            if sig["missing"][seq]:
                continue   # perda de conexao: o pacote nao sai
            client.publish(f"home/{pid}/oximeter/raw", json.dumps(build_message(fake, sid, seq), allow_nan=False), qos=0)
        info = client.publish(f"home/{pid}/oximeter/control", json.dumps(build_end_message(0, n - 1)), qos=1)
        info.wait_for_publish(5)
        if not info.is_published():
            raise RuntimeError("broker nao confirmou o end_of_night")
        print(f"fim: end_of_night (first_seq 0, last_seq {n - 1})", flush=True)
    finally:
        client.disconnect()
        client.loop_stop()


# teste rapido: python iot/inject_artifacts.py --self-test
def self_test():
    # noite sintetica de 2 h, sem queda nenhuma
    n, fs = 7200, 8
    t = np.arange(n * fs) / fs
    rec = {"spo2": 96 + 0.5 * np.sin(t / 40), "pulse": 62 + 3 * np.sin(t / 30), "fs": 8.0, "start": "23:00:00"}

    # 1. mesma semente -> mesmo resultado; perfis diferentes -> resultados diferentes
    a = inject(rec, PROFILES["heavy"], rng_for("900", "heavy"))
    b = inject(rec, PROFILES["heavy"], rng_for("900", "heavy"))
    assert all(np.array_equal(a[k], b[k], equal_nan=True) for k in ["spo2", "pulse"])
    assert all(np.array_equal(a[k], b[k]) for k in ["missing", "truth"])
    m = inject(rec, PROFILES["moderate"], rng_for("900", "moderate"))
    assert not np.array_equal(a["truth"], m["truth"])

    # 2. cada artefato tem a cara certa e a noite original nao muda
    s1, _ = to_1hz(a["spo2"], fs)
    assert (s1[a["truth"] == "sensor_off"] == 0).all()
    assert np.isnan(s1[a["truth"] == "loss"]).all() and (a["missing"] == (a["truth"] == "loss")).all()
    mo = a["truth"] == "motion"
    assert mo.any() and (np.abs(s1[mo] - to_1hz(rec["spo2"], fs)[0][mo]) > 3).all() and s1[mo].max() <= 100
    assert np.array_equal(rec["spo2"], 96 + 0.5 * np.sin(t / 40))

    # 3. sem mascara aparecem quedas falsas; o portao pega todo sensor solto e toda perda
    clean, _ = evaluate(clean_signal(rec), "gate")
    none, _ = evaluate(m, "none")
    gate, inv = evaluate(m, "gate")
    assert clean["n_desat_3pct"] == 0 and none["n_desat_3pct"] > 0
    assert inv[m["truth"] == "sensor_off"].all() and inv[m["truth"] == "loss"].all()
    assert gate["valid_hours"] < clean["valid_hours"]
    print(f"sintetico moderado: quedas falsas sem mascara {none['n_desat_3pct']}, com portao {gate['n_desat_3pct']}")

    # 4. o edge chega no mesmo resumo q o processamento local quando os segundos perdidos nao sao enviados
    from iot.edge_consumer import Edge
    from iot.publisher import build_end_message, build_message
    fake = rec | {"spo2": m["spo2"], "pulse": m["pulse"]}
    edge = Edge(log=lambda s: None)
    for seq in range(n):
        if not m["missing"][seq]:
            edge.on_raw("ucddb900", json.loads(json.dumps(build_message(fake, "900", seq), allow_nan=False)))
    summ, _ = edge.on_end("ucddb900", build_end_message(0, n - 1))
    assert all(summ[k] == gate[k] for k in gate), {k: (summ[k], v) for k, v in gate.items() if summ[k] != v}

    # 5. noite 002 real: todas as combinacoes rodam e a limpa com portao bate com o G3
    rows = {(r["scenario"], r["mask"]): r for r in run_subject("002")}
    assert rows["clean", "basic"]["odi3_per_h"] == 19.9 and rows["clean", "basic"]["valid_hours"] == 6.23
    assert rows["clean", "gate"]["odi3_per_h"] == 19.9 and rows["clean", "gate"]["valid_hours"] == 6.22
    for (scen, mask), r in rows.items():
        print(f"002 {scen:8s} {mask:5s}: ODI3 {r['odi3_per_h']}/h, {r['valid_hours']} h validas, "
              f"artefato pego {r['artifact_caught']}, {r['suggested_action']}")
    assert rows["heavy", "gate"]["suggested_action"] == "repeat", "perfil heavy nao gerou o cenario repeat na 002"
    print("tudo certo")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="teste de artefatos: limpa x com artefato sem portao x com portao")
    p.add_argument("--self-test", action="store_true", help="roda o teste rapido")
    p.add_argument("--publish", action="store_true", help="toca a noite com artefatos pelo MQTT (demo)")
    p.add_argument("--subject", default="002")
    p.add_argument("--profile", default="heavy", choices=list(PROFILES))
    p.add_argument("--speed", type=float, default=120)
    p.add_argument("--broker", default="localhost")
    args = p.parse_args()

    if args.self_test:
        self_test()
    elif args.publish:
        publish(args.subject, args.profile, args.speed, args.broker)
    else:
        run_all()
