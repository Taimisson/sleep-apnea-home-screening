# modelo de janela (60 s) rodando ao vivo no edge, como informacao de apoio
# a decisao da noite continua sendo a regra (ai/decision_service.py): isso so conta quantos minutos o modelo viu com evento
# o modelo vem do ai/train_window_model.py (regressao logistica, treinada nas 25 noites)

import sys
from pathlib import Path

import numpy as np
import joblib

# pra conseguir importar common/ rodando daqui
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from common.features import night_windows

MODEL_PATH = ROOT / "ai" / "models" / "window_logistic.joblib"
MODEL_VERSION = "window-logistic-v1"
MIN_VALID_FRAC = 0.8    # mesmo portao das janelas no treino
THRESHOLD = 0.5         # mesmo corte de probabilidade do leave-one-subject-out

_cache = {}


# carrega o modelo uma vez so
def load_model(path=MODEL_PATH):
    if path not in _cache:
        _cache[path] = joblib.load(path)
    return _cache[path]


# roda o modelo nas janelas da noite e devolve so numeros (o sinal continua no edge)
def score_night(spo2_1hz, invalid, path=MODEL_PATH):
    pack = load_model(path)
    invalid = np.asarray(invalid, dtype=bool)
    n_hours = int(np.ceil(len(invalid) / 3600))
    valid_h = (~invalid).sum() / 3600

    win = night_windows(spo2_1hz, invalid)
    ok = (win["valid_frac"] >= MIN_VALID_FRAC).to_numpy() if len(win) else np.zeros(0, dtype=bool)
    if not ok.any() or valid_h == 0:
        return {"ml_model": MODEL_VERSION, "ml_event_minutes_per_h": None, "ml_minutes_per_hour": [0] * n_hours}

    X = win.loc[ok, pack["features"]].to_numpy()
    positive = pack["model"].predict_proba(X)[:, 1] >= THRESHOLD
    starts = win.loc[ok, "start_s"].to_numpy()[positive]
    per_hour = np.bincount((starts // 3600).astype(int), minlength=n_hours)[:n_hours]

    return {
        "ml_model": MODEL_VERSION,
        "ml_event_minutes_per_h": round(float(positive.sum()) / float(valid_h), 1),   # minutos com evento por hora valida
        "ml_minutes_per_hour": per_hour.tolist(),                             # minutos com evento em cada hora
    }


# teste rapido: python ai/window_model.py
if __name__ == "__main__":
    from ai.load_ucddb import load_spo2
    from common.features import to_1hz, basic_invalid_mask

    # sinal reto: nenhum minuto com evento
    flat = np.full(3 * 3600, 96.0)
    r = score_night(flat, np.zeros(len(flat), dtype=bool))
    assert r["ml_event_minutes_per_h"] == 0.0 and sum(r["ml_minutes_per_hour"]) == 0, r

    # sem sinal valido: nada a dizer
    r = score_night(flat, np.ones(len(flat), dtype=bool))
    assert r["ml_event_minutes_per_h"] is None

    # noite 002 (AHI 23): o modelo tem q ver bastante minuto com evento
    rec = load_spo2("002")
    s1, oor = to_1hz(rec["spo2"], rec["fs"])
    r = score_night(s1, basic_invalid_mask(s1, oor))
    assert len(r["ml_minutes_per_hour"]) == 7 and r["ml_event_minutes_per_h"] > 10, r
    print(r)
    print("tudo certo")
