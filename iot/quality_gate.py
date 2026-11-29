# portao de qualidade do edge: decide quais segundos entram no resumo da noite
# devolve so a mascara (janela ruim eh descartada, nunca interpolada - Class 6)

import sys
from pathlib import Path

import numpy as np

# pra conseguir importar common/ e ai/ rodando daqui
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ai.load_ucddb import SECONDS_PER_DAY, clock_to_seconds, load_spo2
from common.features import WIN_S, basic_invalid_mask, night_summary, to_1hz

# limites do portao
PULSE_MIN = 30          # bpm
PULSE_MAX = 200         # bpm
FLAT_MIN_S = 120        # SpO2 e pulso parados juntos por isso -> sensor travado
MIN_VALID_FRAC = 0.8    # janela de 60 s com menos q isso de segundos bons sai inteira
MAX_FLAGS = 20          # pro resumo continuar pequeno

# motivo de cada segundo descartado, na ordem de prioridade
REASONS = ["missing", "no_signal", "sensor_off", "pulse_invalid", "artifact", "frozen", "low_quality_window"]


# trechos seguidos de True: lista de (inicio, fim) com fim exclusivo
def true_runs(mask):
    edges = np.diff(np.r_[0, np.asarray(mask, dtype=int), 0])
    return list(zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)))


# SpO2 e pulso exatamente iguais ao segundo anterior por pelo menos min_s segundos
def frozen_mask(spo2_1hz, pulse_1hz, min_s=FLAT_MIN_S):
    same = np.r_[False, (np.diff(spo2_1hz) == 0) & (np.diff(pulse_1hz) == 0)]
    out = np.zeros(len(spo2_1hz), dtype=bool)
    for a, b in true_runs(same):
        # same[a] = segundo a igual ao a-1, entao o trecho parado comeca em a-1
        if b - a + 1 >= min_s:
            out[a - 1:b] = True
    return out


# janelas alinhadas de 60 s (a ultima pode ser menor) com pouco sinal bom saem inteiras
def low_quality_windows(invalid, win_s=WIN_S, min_valid_frac=MIN_VALID_FRAC):
    out = np.zeros(len(invalid), dtype=bool)
    for a in range(0, len(invalid), win_s):
        if (~invalid[a:a + win_s]).mean() < min_valid_frac:
            out[a:a + win_s] = True
    return out


# segundos desde o inicio pra "hh:mm:ss" do relogio (com virada da meia noite)
def clock(sec, start="00:00:00"):
    t = (clock_to_seconds(start) + int(sec)) % SECONDS_PER_DAY
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


# aplica as regras e devolve a mascara pro night_summary + os campos de qualidade do resumo
def quality_gate(spo2_1hz, out_of_range, missing=None, pulse_1hz=None, start="00:00:00"):
    spo2_1hz = np.asarray(spo2_1hz, dtype=float)
    out_of_range = np.asarray(out_of_range, dtype=bool)
    n = len(spo2_1hz)
    missing = np.zeros(n, dtype=bool) if missing is None else np.asarray(missing, dtype=bool)
    if len(out_of_range) != n or len(missing) != n or (pulse_1hz is not None and len(pulse_1hz) != n):
        raise ValueError("entradas com tamanhos diferentes")

    # regras por segundo
    basic = basic_invalid_mask(spo2_1hz, out_of_range)   # fora da faixa ou salto (funcao do Taimisson)
    no_signal = np.isnan(spo2_1hz) & ~missing            # chegou mas veio null (protege mesmo sem o T-fix)
    pulse_bad = np.zeros(n, dtype=bool)
    frozen = np.zeros(n, dtype=bool)
    if pulse_1hz is not None:
        pulse = np.asarray(pulse_1hz, dtype=float)
        pulse_bad = np.isnan(pulse) | (pulse < PULSE_MIN) | (pulse > PULSE_MAX)
        frozen = frozen_mask(spo2_1hz, pulse)   # SpO2 parada sozinha nunca eh descartada

    per_second = basic | missing | no_signal | pulse_bad | frozen
    window = low_quality_windows(per_second) & ~per_second
    invalid = per_second | window

    # motivo de cada segundo: o primeiro q bater na ordem de REASONS
    jump = basic & ~out_of_range
    reason = np.select([missing, no_signal, out_of_range, pulse_bad, jump, frozen, window], REASONS, default="")

    # trechos descartados em hh:mm:ss do relogio (fim exclusivo)
    runs = sorted((a, b, r) for r in REASONS for a, b in true_runs(reason == r))
    flags = [f"{r} {clock(a, start)}-{clock(b, start)}" for a, b, r in runs]
    if len(flags) > MAX_FLAGS:
        flags = flags[:MAX_FLAGS] + [f"+{len(flags) - MAX_FLAGS} more"]

    return {
        "invalid": invalid,
        "quality_flags": flags,
        "missing_seconds": int(missing.sum()),
        "seconds_by_reason": {r: int((reason == r).sum()) for r in REASONS},
    }


# teste rapido: python iot/quality_gate.py
if __name__ == "__main__":
    # sinal sintetico limpo: 20 janelas cheias + 1 de 30 s no fim
    n = 1230
    t = np.arange(n)
    spo2 = 96 + 0.5 * np.sin(t / 7)
    pulse = 62 + 3 * np.sin(t / 11)
    oor = np.zeros(n, dtype=bool)

    def run(s=spo2, o=oor, miss=None, p=pulse, start="00:00:00"):
        return quality_gate(s, o, miss, p, start)

    # 1. sinal limpo: nada descartado
    r = run()
    assert not r["invalid"].any() and r["quality_flags"] == [] and r["missing_seconds"] == 0

    # 2. sensor solto: 12 s ruins na janela 60-119 -> 48/60 = 80%, a janela fica
    o = oor.copy(); o[60:72] = True
    r = run(o=o)
    assert r["invalid"].sum() == 12 and r["quality_flags"] == ["sensor_off 00:01:00-00:01:12"]
    # 13 s ruins -> 47/60 < 80%, a janela inteira sai
    o[72] = True
    r = run(o=o)
    assert r["invalid"][60:120].all() and r["invalid"].sum() == 60
    assert r["seconds_by_reason"]["sensor_off"] == 13 and r["seconds_by_reason"]["low_quality_window"] == 47

    # 3. movimento: pico de 10 pontos em 1 s -> salto na subida e na descida
    s = spo2.copy(); s[200] += 10
    r = run(s=s)
    assert r["invalid"].sum() == 2 and r["seconds_by_reason"]["artifact"] == 2

    # 4. segundos q nao chegaram: invalidos, contados e o sinal de entrada nao muda (sem interpolar)
    s = spo2.copy(); miss = np.zeros(n, dtype=bool)
    s[300:305] = np.nan; miss[300:305] = True
    before = s.copy()
    r = run(s=s, miss=miss)
    assert r["missing_seconds"] == 5 and r["invalid"].sum() == 5
    assert r["quality_flags"] == ["missing 00:05:00-00:05:05"]
    assert np.array_equal(s, before, equal_nan=True)

    # 5. chegou mas veio null: invalido mesmo sem o T-fix
    s = spo2.copy(); s[350] = np.nan
    r = run(s=s)
    assert r["invalid"][350] and r["invalid"].sum() == 1 and r["seconds_by_reason"]["no_signal"] == 1

    # 6. pulso acima de 200, abaixo de 30 e ausente; sem canal de pulso a regra nao se aplica
    p = pulse.copy(); p[400], p[401], p[402] = 250, 20, np.nan
    r = run(p=p)
    assert r["invalid"].sum() == 3 and r["seconds_by_reason"]["pulse_invalid"] == 3
    assert not run(p=None)["invalid"].any()

    # 7. SpO2 e pulso parados por FLAT_MIN_S s -> travado
    s, p = spo2.copy(), pulse.copy()
    s[600:600 + FLAT_MIN_S] = 97.0; p[600:600 + FLAT_MIN_S] = 60.0
    r = run(s=s, p=p)
    assert r["seconds_by_reason"]["frozen"] == FLAT_MIN_S and r["invalid"].sum() == FLAT_MIN_S
    # 1 s a menos -> fica
    s2, p2 = spo2.copy(), pulse.copy()
    s2[600:599 + FLAT_MIN_S] = 97.0; p2[600:599 + FLAT_MIN_S] = 60.0
    assert not run(s=s2, p=p2)["invalid"].any()
    # so a SpO2 parada (pulso variando ou sem pulso) nunca sai
    assert not run(s=s)["invalid"].any() and not run(s=s, p=None)["invalid"].any()

    # 8. ultima janela so tem 30 s: 7 ruins -> 23/30 < 80%, sai inteira
    o = oor.copy(); o[1200:1207] = True
    r = run(o=o)
    assert r["invalid"][1200:].all() and r["invalid"].sum() == 30

    # 9. horario dos flags vira a meia noite
    o = oor.copy(); o[5:15] = True
    assert run(o=o, start="23:59:50")["quality_flags"] == ["sensor_off 23:59:55-00:00:05"]

    # 10. muitos trechos: lista cortada em MAX_FLAGS
    o = oor.copy(); o[10:1200:40] = True
    flags = run(o=o)["quality_flags"]
    assert len(flags) == MAX_FLAGS + 1 and flags[-1] == "+10 more", flags[-1]

    # 11. tamanhos diferentes dao erro
    try:
        quality_gate(spo2, oor[:-1])
        raise AssertionError("tamanho diferente devia dar erro")
    except ValueError:
        pass

    # noite real 002: a mascara basica tem q dar o 19.9 de referencia
    rec = load_spo2("002", with_pulse=True)
    s1, oor1 = to_1hz(rec["spo2"], rec["fs"])
    pulse1, _ = to_1hz(rec["pulse"], rec["fs"])
    basic = basic_invalid_mask(s1, oor1)
    ref = night_summary(s1, basic)
    assert ref["odi3_per_h"] == 19.9, f"esperava ODI3 19.9 com a mascara basica, veio {ref['odi3_per_h']}"
    print(f"noite 002 mascara basica: ODI3 {ref['odi3_per_h']}/h, {ref['valid_hours']} h validas")

    # portao sem e com pulso: so pode descartar mais, nunca menos que a basica
    for label, p in [("portao sem pulso", None), ("portao completo", pulse1)]:
        r = quality_gate(s1, oor1, pulse_1hz=p, start=rec["start"])
        assert not (basic & ~r["invalid"]).any(), "portao revalidou segundo q a basica descartou"
        summ = night_summary(s1, r["invalid"])
        lost = {k: v for k, v in r["seconds_by_reason"].items() if v}
        print(f"noite 002 {label}: ODI3 {summ['odi3_per_h']}/h, {summ['valid_hours']} h validas, descartes {lost}")
        print(f"  flags: {r['quality_flags'][:5]}{' ...' if len(r['quality_flags']) > 5 else ''}")

    print("tudo certo")
