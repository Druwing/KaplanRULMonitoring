"""Serviço de inferência: recebe leituras de sensores e devolve o RUL previsto.

* carrega o modelo treinado e o ``model_card.json`` exportados pelo repositório
  de treino (montados em ``/models``);
* mantém o histórico de cada unidade e recalcula os atributos causais com a
  mesma ``features.py`` do treino (o hash é conferido na inicialização);
* calcula RUL, intervalo de 90% (quantis entre árvores) e nível de risco;
* encaminha os eventos, sem o RUL de referência, para o serviço de integrações
  por uma fila em segundo plano (a ingestão nunca espera AWS/LLM);
* expõe métricas operacionais e de qualidade online para o dashboard.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import sys
import threading
import time
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import sklearn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent))
import features as feat  # noqa: E402  (cópia de src/features.py do treino)
from jsonlog import JsonLogger  # noqa: E402

MODEL_DIR = Path(os.environ.get("MODEL_DIR", "/models"))
INTEGRATIONS_URL = os.environ.get("INTEGRATIONS_URL", "http://integrations:8001")
FORWARD_BATCH = int(os.environ.get("FORWARD_BATCH", "50"))
CONTEXT_SIGNALS = {
    "vibration_rms_mm_s_med_24h": "vibration_rms_mm_s",
    "bearing_temp_C_med_24h": "bearing_temp_C",
    "radial_displacement_um_med_24h": "radial_displacement_um",
    "radial_displacement_um_slope_720h": "radial_displacement_trend_um_per_h",
    "Glycerol": "Glycerol",
    "abs_pressure_delta_dataset_units": "abs_pressure_delta",
}

log = JsonLogger("inference")
app = FastAPI(title="Kaplan RUL — inferência")


# --------------------------------------------------------------------------- #
# Modelo
# --------------------------------------------------------------------------- #
def load_bundle():
    card = json.loads((MODEL_DIR / "model_card.json").read_text())
    artifact = joblib.load(MODEL_DIR / "modelo_rul_bucha.joblib")
    local_hash = hashlib.sha256(Path(feat.__file__).read_bytes()).hexdigest()
    if local_hash != card.get("features_py_sha256"):
        log.warning("features.py difere da versão do treino — rode scripts/importar_pacote.sh",
                    local=local_hash[:12], treino=str(card.get("features_py_sha256"))[:12])
    trained = card.get("versions", {}).get("scikit-learn")
    if trained and trained != sklearn.__version__:
        log.warning("versão do scikit-learn difere da usada no treino",
                    treino=trained, servico=sklearn.__version__)
    log.info("modelo carregado", model_type=card["model_type"], n_features=len(card["features"]),
             target_transform=card.get("target_transform"), created=card.get("created_utc"))
    return artifact["model"], card


MODEL, CARD = load_bundle()
FEATURES = CARD["features"]
ALERT_H = float(os.environ.get("RISK_THRESHOLD_HOURS", CARD["risk_threshold_hours"]))
CRITICAL_H = float(os.environ.get("CRITICAL_THRESHOLD_HOURS", CARD["critical_threshold_hours"]))


def predict_with_interval(X: pd.DataFrame):
    """Uma passada pelas árvores dá a previsão (média) e o intervalo (quantis).

    Para florestas, ``predict`` é a média das árvores (no espaço transformado
    quando há TransformedTargetRegressor), então reaproveitar as previsões
    individuais evita percorrer as árvores duas vezes.
    """
    est, inverse = MODEL, (lambda v: v)
    if hasattr(est, "regressor_"):                  # TransformedTargetRegressor
        est, inverse = est.regressor_, est.inverse_func
    if hasattr(est, "estimators_"):                 # floresta
        trees = np.stack([t.predict(X.to_numpy()) for t in est.estimators_])
        pred = np.clip(inverse(trees.mean(axis=0)), 0, None)
        return pred, inverse(np.quantile(trees, 0.05, axis=0)), inverse(np.quantile(trees, 0.95, axis=0))
    pred = np.clip(MODEL.predict(X), 0, None)
    return pred, np.full_like(pred, np.nan), np.full_like(pred, np.nan)


def risk_level(rul: float) -> str:
    return "CRITICO" if rul <= CRITICAL_H else "ALERTA" if rul <= ALERT_H else "NORMAL"


# --------------------------------------------------------------------------- #
# Estado em memória
# --------------------------------------------------------------------------- #
LOCK = threading.Lock()
STARTED = time.time()
buffers: dict[str, pd.DataFrame] = {}
events: deque = deque(maxlen=60_000)              # eventos recentes (todas as unidades)
latest: dict[str, dict] = {}
abs_err: dict[str, deque] = defaultdict(lambda: deque(maxlen=200))
counters = defaultdict(int)
batch_latency_ms: deque = deque(maxlen=500)
event_times: deque = deque(maxlen=20_000)        # para throughput
forward_q: queue.Queue = queue.Queue(maxsize=200_000)
pending_reset = threading.Event()


def forward_worker():
    """Envia eventos em lotes para o serviço de integrações (com nova tentativa)."""
    while True:
        batch = [forward_q.get()]
        while len(batch) < FORWARD_BATCH:
            try:
                batch.append(forward_q.get(timeout=0.5))
            except queue.Empty:
                break
        payload = {"events": batch, "reset_state": pending_reset.is_set()}
        body = json.dumps(payload).encode("utf-8")
        for attempt in range(1, 6):
            try:
                req = urllib.request.Request(f"{INTEGRATIONS_URL}/events", data=body, method="POST",
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    resp.read()
                pending_reset.clear()
                counters["events_forwarded"] += len(batch)
                break
            except Exception as exc:
                counters["forward_errors"] += 1
                log.warning("falha ao encaminhar lote às integrações", tentativa=attempt,
                            erro=str(exc)[:200], eventos=len(batch))
                time.sleep(min(2 ** attempt, 20))
        else:
            counters["events_dropped"] += len(batch)
            log.error("lote descartado após 5 tentativas", eventos=len(batch))


threading.Thread(target=forward_worker, daemon=True).start()


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #
class ReadingBatch(BaseModel):
    readings: list[dict]
    reset: bool = False


@app.get("/health")
def health():
    return {"status": "ok", "model_type": CARD["model_type"], "units": len(buffers)}


@app.get("/model")
def model_card():
    return CARD


@app.post("/readings")
def ingest(batch: ReadingBatch):
    t0 = time.perf_counter()
    if not batch.readings and not batch.reset:
        raise HTTPException(400, "lote vazio")
    df = pd.DataFrame(batch.readings)
    out_events = []
    with LOCK:
        if batch.reset:
            buffers.clear(); latest.clear(); abs_err.clear(); events.clear()
            pending_reset.set()
            log.info("estado reiniciado pelo simulador (novo ciclo de replay)")
        if df.empty:
            return {"processed": 0}
        missing = {"unit_id", "sim_elapsed_hours", "dt_hours"} - set(df.columns)
        if missing:
            counters["rejected_batches"] += 1
            raise HTTPException(422, f"colunas obrigatórias ausentes: {sorted(missing)}")
        counters["readings_received"] += len(df)
        # 1) atributos causais por unidade (histórico completo de cada uma)
        parts = []
        for unit, new in df.groupby("unit_id", sort=False):
            new = new.sort_values("sim_elapsed_hours")
            if unit not in buffers and float(new["sim_elapsed_hours"].iloc[0]) > float(new["dt_hours"].iloc[0]):
                log.warning("unidade recebida no meio da vida sem histórico — atributos acumulados "
                            "ficam incorretos até um novo ciclo", unidade=unit,
                            t_inicial_h=float(new["sim_elapsed_hours"].iloc[0]))
            buf = pd.concat([buffers[unit], new], ignore_index=True) if unit in buffers else new.reset_index(drop=True)
            buffers[unit] = buf
            engineered = feat._unit_features(buf, float(buf["dt_hours"].median()))
            full = pd.concat([buf, engineered], axis=1).replace([np.inf, -np.inf], np.nan)
            parts.append(full.tail(len(new)))
        rows = pd.concat(parts, ignore_index=True)
        # 2) uma única chamada ao modelo para a frota inteira
        pred, lo, hi = predict_with_interval(rows.reindex(columns=FEATURES).astype(float))
        now = datetime.now(timezone.utc).isoformat()
        for i, r in enumerate(rows.to_dict("records")):
            unit = r["unit_id"]
            ev = {"event_id": f"{unit}-{int(r['sim_elapsed_hours'] * 100)}", "timestamp_utc": now,
                  "unit_id": unit, "turbine": r.get("turbine") or unit.split("-")[0],
                  "sim_elapsed_hours": float(r["sim_elapsed_hours"]),
                  "rul_predicted_hours": round(float(pred[i]), 1),
                  "rul_p05_hours": round(float(lo[i]), 1), "rul_p95_hours": round(float(hi[i]), 1),
                  "risk_level": risk_level(float(pred[i])),
                  "risk_threshold_hours": ALERT_H, "critical_threshold_hours": CRITICAL_H,
                  "model_type": CARD["model_type"], "synthetic_data": True}
            for col, name in CONTEXT_SIGNALS.items():
                v = r.get(col)
                if v is not None and pd.notna(v):
                    ev[name] = round(float(v), 4)
            ref = r.get("reference_rul_hours")
            local = dict(ev)
            if ref is not None and pd.notna(ref):
                local["reference_rul_hours"] = float(ref)   # só para avaliação local
                abs_err[unit].append(abs(float(pred[i]) - float(ref)))
            events.append(local)
            latest[unit] = local
            out_events.append(ev)
        counters["predictions"] += len(out_events)
        counters["batches"] += 1
        ms = (time.perf_counter() - t0) * 1000
        batch_latency_ms.append(ms)
        stamp = time.time()
        event_times.extend([stamp] * len(out_events))
    for ev in out_events:
        try:
            forward_q.put_nowait(ev)
        except queue.Full:
            counters["events_dropped"] += 1
    if counters["batches"] % 50 == 1:
        log.info("lote processado", leituras=len(df), unidades=int(df["unit_id"].nunique()),
                 latencia_ms=round(ms, 1), fila_integracoes=forward_q.qsize())
    return {"processed": len(out_events), "latency_ms": round(ms, 1)}


@app.get("/metrics")
def metrics():
    with LOCK:
        now = time.time()
        recent = sum(1 for t in event_times if now - t <= 60)
        lat = np.array(batch_latency_ms) if batch_latency_ms else np.array([np.nan])
        units = []
        for unit, ev in sorted(latest.items()):
            errs = abs_err.get(unit)
            units.append({"unit_id": unit, "sim_elapsed_hours": ev["sim_elapsed_hours"],
                          "rul_predicted_hours": ev["rul_predicted_hours"],
                          "rul_p05_hours": ev["rul_p05_hours"], "rul_p95_hours": ev["rul_p95_hours"],
                          "risk_level": ev["risk_level"],
                          "reference_rul_hours": ev.get("reference_rul_hours"),
                          "mae_online_hours": float(np.mean(errs)) if errs else None,
                          "readings": int(len(buffers.get(unit, ())))})
        all_err = [e for d in abs_err.values() for e in d]
        return {
            "uptime_s": round(now - STARTED, 1),
            "model": {"type": CARD["model_type"], "target_transform": CARD.get("target_transform"),
                      "created_utc": CARD.get("created_utc"), "test_metrics": CARD.get("test_metrics")},
            "counters": dict(counters),
            "throughput_events_per_s": round(recent / 60.0, 2),
            "latency_ms": {"p50": float(np.nanpercentile(lat, 50)), "p95": float(np.nanpercentile(lat, 95)),
                           "max": float(np.nanmax(lat))},
            "forward_queue": forward_q.qsize(),
            "mae_online_hours": float(np.mean(all_err)) if all_err else None,
            "units": units,
        }


@app.get("/events")
def recent_events(unit_id: str | None = None, limit: int = 2000, every: int = 1):
    with LOCK:
        evs = [e for e in events if unit_id is None or e["unit_id"] == unit_id]
    return evs[-limit:][:: max(every, 1)]
