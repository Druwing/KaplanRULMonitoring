"""Serviço de integrações: ponte entre a inferência e a AWS (Lambda → S3/SNS/Gemini).

INTEGRATION_MODE:
  local  executa o mesmo código da Lambda (aws/lambda_function.py) dentro deste
         container; "S3" e "SNS" são gravados em /runtime/aws_local. Não precisa
         de conta AWS. Com GEMINI_API_KEY definida, o LLM é chamado de verdade.
  aws    invoca a função Lambda real via boto3 (credenciais no .env).

A Lambda é a fonte da verdade do nível de risco (histerese + estado por unidade);
este serviço guarda o último nível oficial e os alertas para o dashboard.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jsonlog import JsonLogger  # noqa: E402

MODE = os.environ.get("INTEGRATION_MODE", "local").lower()
RUNTIME = Path(os.environ.get("RUNTIME_DIR", "/runtime"))
ALERTS_FILE = RUNTIME / "alertas.jsonl"
log = JsonLogger("integrations")
app = FastAPI(title="Kaplan RUL — integrações")

LOCK = threading.Lock()
alerts: deque = deque(maxlen=500)
unit_levels: dict[str, str] = {}
counters = defaultdict(int)
latency_ms: deque = deque(maxlen=300)
last_error: dict = {}


def make_invoker():
    if MODE == "local":
        os.environ.setdefault("LOCAL_MODE_DIR", str(RUNTIME / "aws_local"))
        os.environ.setdefault("S3_BUCKET", "bucket-local")
        sys.path.insert(0, str(Path(__file__).resolve().parent / "aws"))
        from lambda_function import lambda_handler

        def invoke(payload):
            return json.loads(lambda_handler(payload, None)["body"])
        llm = "gemini" if os.environ.get("GEMINI_API_KEY") else "regras (sem GEMINI_API_KEY)"
        log.info("modo local: Lambda executada no container", llm=llm,
                 local_dir=os.environ["LOCAL_MODE_DIR"])
        return invoke

    import boto3
    function = os.environ.get("LAMBDA_FUNCTION_NAME", "kaplan-rul-ingest")
    client = boto3.client("lambda", region_name=os.environ.get("AWS_REGION", "us-east-1"))

    def invoke(payload):
        resp = client.invoke(FunctionName=function, InvocationType="RequestResponse",
                             Payload=json.dumps(payload).encode("utf-8"))
        body = json.loads(resp["Payload"].read())
        if resp.get("FunctionError"):
            raise RuntimeError(f"erro na Lambda: {str(body)[:300]}")
        return json.loads(body["body"])
    log.info("modo aws: invocando Lambda real", function=function,
             region=os.environ.get("AWS_REGION", "us-east-1"))
    return invoke


INVOKE = make_invoker()
if ALERTS_FILE.exists():
    for line in ALERTS_FILE.read_text(encoding="utf-8").splitlines()[-500:]:
        try:
            alerts.append(json.loads(line))
        except json.JSONDecodeError:
            pass


class EventBatch(BaseModel):
    events: list[dict]
    reset_state: bool = False


@app.get("/health")
def health():
    return {"status": "ok", "mode": MODE}


@app.post("/events")
def receive(batch: EventBatch):
    t0 = time.perf_counter()
    # Defesa extra: o gabarito sintético nunca sai deste ambiente.
    evs = [{k: v for k, v in e.items() if k != "reference_rul_hours"} for e in batch.events]
    if batch.reset_state:
        with LOCK:
            unit_levels.clear()
            alerts.clear()
        ALERTS_FILE.write_text("", encoding="utf-8")
        log.info("estado de risco reiniciado (novo replay)")
    try:
        resp = INVOKE({"events": evs, "reset_state": batch.reset_state})
    except Exception as exc:
        with LOCK:
            counters["invoke_errors"] += 1
            last_error.update({"ts": time.time(), "erro": str(exc)[:300]})
        log.error("falha ao invocar a Lambda", erro=str(exc)[:300], eventos=len(evs))
        raise
    ms = (time.perf_counter() - t0) * 1000
    by_id = {e["event_id"]: e["unit_id"] for e in evs}
    with LOCK:
        counters["invocations"] += 1
        counters["events_sent"] += len(evs)
        latency_ms.append(ms)
        for r in resp["results"]:
            unit = by_id.get(r["event_id"])
            if unit:
                unit_levels[unit] = r["risk_level"]
        for a in resp["alerts"]:
            counters["alerts"] += 1
            alerts.append(a)
            with ALERTS_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(a, ensure_ascii=False) + "\n")
            log.warning("ALERTA emitido", unidade=a["unit"], de=a["from"], para=a["to"],
                        rul_h=a["rul_predicted_hours"], analise=a["llm_source"][:60])
    if counters["invocations"] % 20 == 1:
        log.info("lote entregue à Lambda", eventos=len(evs), latencia_ms=round(ms, 1), modo=MODE)
    return {"stored": resp["stored"], "alerts": len(resp["alerts"])}


@app.get("/alerts")
def get_alerts(limit: int = 100):
    with LOCK:
        return list(alerts)[-limit:]


@app.get("/status")
def status():
    with LOCK:
        lat = sorted(latency_ms)
        return {"mode": MODE, "counters": dict(counters), "unit_levels": dict(unit_levels),
                "latency_ms_p50": lat[len(lat) // 2] if lat else None,
                "latency_ms_max": lat[-1] if lat else None, "last_error": dict(last_error)}
