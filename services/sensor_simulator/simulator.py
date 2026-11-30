"""Simulador de sensores: reproduz as unidades de teste como uma frota em operação.

A cada ``TICK_SECONDS`` envia ao serviço de inferência as próximas
``ROWS_PER_TICK`` leituras de cada unidade (todas avançam juntas no tempo
simulado). Com resolução de 2 h, 12 leituras por tick = 1 dia simulado por tick.

``RUL_sim_hours`` segue como ``reference_rul_hours``: é o gabarito sintético,
usado só para a avaliação online no dashboard (a inferência o retira antes de
encaminhar para a AWS).
"""
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jsonlog import JsonLogger  # noqa: E402

DATA = Path(os.environ.get("REPLAY_FILE", "/data/dados_replay_teste.csv.gz"))
INFERENCE_URL = os.environ.get("INFERENCE_URL", "http://inference:8000")
TICK_SECONDS = float(os.environ.get("TICK_SECONDS", "2"))
ROWS_PER_TICK = int(os.environ.get("ROWS_PER_TICK", "12"))
UNITS = [u for u in os.environ.get("UNITS", "").split(",") if u]
LOOP = os.environ.get("LOOP", "true").lower() == "true"
log = JsonLogger("sensor-simulator")


def post(path: str, payload: dict, timeout: float = 60):
    req = urllib.request.Request(f"{INFERENCE_URL}{path}", data=json.dumps(payload, allow_nan=True).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def wait_for_inference():
    for attempt in range(120):
        try:
            with urllib.request.urlopen(f"{INFERENCE_URL}/health", timeout=3):
                return
        except Exception:
            if attempt % 10 == 0:
                log.info("aguardando serviço de inferência", url=INFERENCE_URL)
            time.sleep(1)
    raise SystemExit("inferência indisponível")


def inference_units() -> int:
    with urllib.request.urlopen(f"{INFERENCE_URL}/health", timeout=5) as resp:
        return int(json.loads(resp.read()).get("units", 0))


def records(frame: pd.DataFrame) -> list[dict]:
    frame = frame.rename(columns={"RUL_sim_hours": "reference_rul_hours"})
    # NaN de sensores (falhas de coleta) viaja como null no JSON.
    return json.loads(frame.to_json(orient="records"))


def run_cycle(data: pd.DataFrame, cycle: int):
    groups = {u: g.reset_index(drop=True) for u, g in data.groupby("unit_id")}
    longest = max(len(g) for g in groups.values())
    n_ticks = (longest + ROWS_PER_TICK - 1) // ROWS_PER_TICK
    log.info("iniciando ciclo de replay", ciclo=cycle, unidades=len(groups), ticks=n_ticks,
             horas_simuladas_por_tick=ROWS_PER_TICK * float(data["dt_hours"].median()))
    post("/readings", {"readings": [], "reset": True})
    for tick in range(n_ticks):
        t0 = time.perf_counter()
        sl = slice(tick * ROWS_PER_TICK, (tick + 1) * ROWS_PER_TICK)
        batch = pd.concat([g.iloc[sl] for g in groups.values()])
        if batch.empty:
            break
        payload = {"readings": records(batch)}
        for attempt in range(1, 1000):   # não pula leituras: repete o mesmo tick
            try:
                if attempt > 1 and tick > 0 and inference_units() == 0:
                    # Checado ANTES de reenviar: a inferência reiniciou e perdeu o
                    # histórico das unidades; os atributos acumulados ficariam
                    # errados, então o ciclo recomeça do zero.
                    log.warning("inferência reiniciada sem histórico; recomeçando o ciclo de replay",
                                tick=tick)
                    return False
                resp = post("/readings", payload)
                if attempt > 1:
                    log.info("envio restabelecido", tick=tick, tentativas=attempt)
                break
            except Exception as exc:
                log.error("falha ao enviar leituras; tentando de novo", tick=tick, tentativa=attempt,
                          erro=str(exc)[:200])
                time.sleep(min(2 * attempt, 15))
        if tick % 60 == 0:
            ativas = int(batch["unit_id"].nunique())
            log.info("progresso do replay", ciclo=cycle, tick=tick, de=n_ticks, unidades_ativas=ativas,
                     leituras=len(batch), latencia_inferencia_ms=resp.get("latency_ms"))
        time.sleep(max(TICK_SECONDS - (time.perf_counter() - t0), 0))
    log.info("ciclo de replay concluído: todas as unidades chegaram ao fim de vida", ciclo=cycle)
    return True


def main():
    data = pd.read_csv(DATA)
    if UNITS:
        data = data[data["unit_id"].isin(UNITS)]
    log.info("dados de replay carregados", arquivo=str(DATA), linhas=len(data),
             unidades=sorted(data["unit_id"].unique()))
    wait_for_inference()
    cycle = 1
    while True:
        completed = run_cycle(data, cycle)
        if completed and not LOOP:
            break
        cycle += 1
        time.sleep(10)


if __name__ == "__main__":
    main()
