"""AWS Lambda: ingestão de eventos de RUL, histórico (S3), LLM e alertas (SNS).

Fluxo por invocação:

1. recebe um evento ou um lote ``{"events": [...]}`` vindo do replay/supervisório;
2. classifica cada evento em nível de risco (NORMAL / ALERTA / CRITICO);
3. compara com o último nível salvo no S3 para a unidade e detecta *agravamento*
   — a Lambda é a fonte da verdade, não confia em flags do cliente;
4. grava o lote como JSONL no S3 (histórico) e atualiza o estado da unidade;
5. em agravamento, pede ao Gemini (LLM) uma interpretação e procedimentos
   sugeridos, grava o alerta no S3 e publica no SNS (e-mail);
6. devolve níveis e alertas para o supervisório exibir.

Arquivo único e sem dependências externas (boto3 já existe no runtime Python da
Lambda; o Gemini é chamado por HTTPS com ``urllib``), para poder ser colado
diretamente no editor do console AWS.

Variáveis de ambiente:
  S3_BUCKET                 (obrigatória) bucket do histórico
  SNS_TOPIC_ARN             (opcional) tópico de alertas
  RISK_THRESHOLD_HOURS      limiar de ALERTA, padrão 720
  CRITICAL_THRESHOLD_HOURS  limiar CRÍTICO, padrão 168
  HYSTERESIS_FRACTION       histerese para sair de um nível, padrão 0.15
  GEMINI_API_KEY            (opcional) chave do Google AI Studio
  GEMINI_MODEL              padrão "gemini-flash-latest"
  LOCAL_MODE_DIR            (só testes locais) grava em disco em vez de S3/SNS
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

LEVELS = {"NORMAL": 0, "ALERTA": 1, "CRITICO": 2}
# Campos que nunca devem sair do ambiente local (referência sintética = "gabarito").
FORBIDDEN_FIELDS = {"RUL_sim_hours", "RUL_sim_reference_hours", "wear_depth_true_um"}
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

_clients: dict = {}


# --------------------------------------------------------------------------- #
# Armazenamento / notificação (S3 + SNS, ou disco no modo local de teste)
# --------------------------------------------------------------------------- #
def _client(name: str):
    if name not in _clients:
        import boto3  # disponível no runtime da Lambda
        _clients[name] = boto3.client(name)
    return _clients[name]


def _local_dir() -> Path | None:
    d = os.environ.get("LOCAL_MODE_DIR")
    return Path(d) if d else None


def put_object(bucket: str, key: str, body: str, content_type: str) -> None:
    local = _local_dir()
    if local:
        path = local / "s3" / bucket / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return
    _client("s3").put_object(Bucket=bucket, Key=key, Body=body.encode("utf-8"),
                             ContentType=content_type)


def get_json(bucket: str, key: str) -> dict | None:
    local = _local_dir()
    if local:
        path = local / "s3" / bucket / key
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    s3 = _client("s3")
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except s3.exceptions.NoSuchKey:
        return None
    return json.loads(obj["Body"].read())


def publish(topic: str, subject: str, message: str) -> None:
    local = _local_dir()
    if local:
        with (local / "sns_mensagens.txt").open("a", encoding="utf-8") as f:
            f.write(f"=== {subject}\n{message}\n\n")
        return
    _client("sns").publish(TopicArn=topic, Subject=subject[:100], Message=message)


# --------------------------------------------------------------------------- #
# Regras de risco
# --------------------------------------------------------------------------- #
def classify(rul_hours: float, alert_h: float, critical_h: float) -> str:
    if rul_hours <= critical_h:
        return "CRITICO"
    if rul_hours <= alert_h:
        return "ALERTA"
    return "NORMAL"


def classify_with_hysteresis(rul_hours: float, previous: str, alert_h: float,
                             critical_h: float, hysteresis: float) -> str:
    """Classificação com histerese (evita alarme "piscando" perto do limiar).

    Agravar é imediato; voltar a um nível mais baixo só acontece quando o RUL
    ultrapassa o limiar em (1 + hysteresis), como em alarmes industriais.
    """
    raw = classify(rul_hours, alert_h, critical_h)
    if LEVELS[raw] >= LEVELS[previous]:
        return raw
    relaxed = classify(rul_hours, alert_h * (1 + hysteresis), critical_h * (1 + hysteresis))
    return relaxed if LEVELS[relaxed] < LEVELS[previous] else previous


def _safe(text: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in str(text))[:80]


# --------------------------------------------------------------------------- #
# LLM (Gemini via REST)
# --------------------------------------------------------------------------- #
def build_prompt(event: dict, level: str, previous: str) -> str:
    return (
        "Você é um assistente de engenharia de manutenção de usinas hidrelétricas. "
        "Analise o evento abaixo, gerado por um modelo de ML que estima a vida útil "
        "remanescente (RUL) da bucha/mancal do cubo que movimenta as pás de uma turbina "
        "Kaplan. Os dados são SINTÉTICOS (projeto acadêmico).\n\n"
        f"Mudança de nível de risco: {previous} -> {level}.\n"
        f"Evento: {json.dumps(event, ensure_ascii=False)}\n\n"
        "Responda em português, em no máximo 180 palavras, com estas seções:\n"
        "1. Interpretação: o que o RUL previsto, o intervalo de incerteza e os sinais "
        "(vibração, temperatura, deslocamento radial, glicerol) indicam.\n"
        "2. Possíveis causas: relacione com atrito, lubrificação e desgaste do mancal.\n"
        "3. Procedimentos sugeridos: passos de inspeção/manutenção adequados ao nível "
        "(ex.: verificar lubrificação/glicerol, acompanhar tendência de pressão "
        "diferencial, programar inspeção ou parada).\n"
        "4. Aviso: as sugestões exigem validação de um engenheiro responsável; não "
        "comandam nenhuma ação automática."
    )


def fallback_text(event: dict, level: str) -> str:
    rul = event.get("rul_predicted_hours", float("nan"))
    steps = {
        "ALERTA": "programar inspeção do mecanismo das pás, verificar lubrificação/glicerol "
                  "e aumentar a frequência de acompanhamento das pressões",
        "CRITICO": "avaliar com a engenharia a antecipação da parada para inspeção do mancal "
                   "e restringir manobras desnecessárias das pás",
    }.get(level, "manter monitoramento de rotina")
    return (f"[Resumo automático sem LLM] Nível {level}: RUL previsto ≈ {rul:.0f} h. "
            f"Sugestão: {steps}. Validação humana obrigatória.")


def call_gemini(prompt: str, timeout: float = 20.0) -> str:
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY não configurada")
    model = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 600},
    }).encode("utf-8")
    req = urllib.request.Request(GEMINI_URL.format(model=model), data=body, method="POST",
                                 headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Gemini HTTP {exc.code}: {exc.read()[:300]!r}") from exc
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts).strip()


def llm_conclusion(event: dict, level: str, previous: str) -> tuple[str, str]:
    """Devolve (texto, origem). Nunca lança: cai para resumo por regras."""
    try:
        return call_gemini(build_prompt(event, level, previous)), "gemini"
    except Exception as exc:  # sem chave, cota, rede, modelo inválido...
        print(f"LLM indisponível: {exc}")
        return fallback_text(event, level), f"regras ({str(exc)[:120]})"


# --------------------------------------------------------------------------- #
# Handler
# --------------------------------------------------------------------------- #
def lambda_handler(event, context):
    bucket = os.environ["S3_BUCKET"]
    alert_h = float(os.environ.get("RISK_THRESHOLD_HOURS", "720"))
    critical_h = float(os.environ.get("CRITICAL_THRESHOLD_HOURS", "168"))
    topic = os.environ.get("SNS_TOPIC_ARN", "")
    hysteresis = float(os.environ.get("HYSTERESIS_FRACTION", "0.15"))

    # Aceita evento único, lote, ou corpo HTTP (Function URL / API Gateway).
    if isinstance(event, dict) and isinstance(event.get("body"), str):
        event = json.loads(event["body"])
    reset = bool(event.get("reset_state")) if isinstance(event, dict) else False
    events = event.get("events", [event]) if isinstance(event, dict) else list(event)

    now = datetime.now(timezone.utc)
    received = now.isoformat()
    by_unit: dict[str, list] = {}
    for raw in events:
        if "rul_predicted_hours" not in raw:
            continue
        rec = {k: v for k, v in raw.items() if k not in FORBIDDEN_FIELDS}
        rec["rul_predicted_hours"] = float(rec["rul_predicted_hours"])
        rec["lambda_received_utc"] = received
        unit = _safe(rec.get("unit_id") or rec.get("turbine", "desconhecida"))
        by_unit.setdefault(unit, []).append(rec)

    results, alerts = [], []
    for unit, recs in by_unit.items():
        recs.sort(key=lambda r: r.get("sim_elapsed_hours", 0.0))
        state_key = f"kaplan-rul/estado/{unit}.json"
        # reset_state: início de um novo replay (ou bucha nova após manutenção).
        state = None if reset else get_json(bucket, state_key)
        state = state or {"level": "NORMAL"}
        previous = state["level"]
        for rec in recs:
            level = classify_with_hysteresis(rec["rul_predicted_hours"], previous,
                                             alert_h, critical_h, hysteresis)
            rec["risk_level"] = level
            rec["risk_flag"] = level != "NORMAL"
            worsened = LEVELS[level] > LEVELS[previous]
            rec["risk_transition"] = worsened
            if worsened:
                text, source = llm_conclusion(rec, level, previous)
                alert = {"alert_id": uuid.uuid4().hex, "unit": unit, "from": previous,
                         "to": level, "event": rec, "llm_conclusion": text,
                         "llm_source": source, "created_utc": received}
                put_object(bucket, f"kaplan-rul/alertas/{unit}/{now:%Y-%m-%d}/{alert['alert_id']}.json",
                           json.dumps(alert, ensure_ascii=False, indent=2), "application/json")
                if topic or _local_dir():
                    publish(topic, f"[{level}] RUL bucha Kaplan — {unit}", (
                        f"Nível: {previous} -> {level}\n"
                        f"RUL previsto: {rec['rul_predicted_hours']:.0f} h "
                        f"(limiar alerta {alert_h:.0f} h / crítico {critical_h:.0f} h)\n"
                        f"Tempo simulado: {rec.get('sim_elapsed_hours', 0):.0f} h\n\n"
                        f"Análise ({source}):\n{text}\n\n"
                        "Dados sintéticos — demonstração acadêmica. Revisão humana obrigatória.\n"
                        f"Histórico: s3://{bucket}/kaplan-rul/historico/{unit}/"))
                alerts.append({k: alert[k] for k in ("alert_id", "unit", "from", "to",
                                                      "llm_conclusion", "llm_source")}
                              | {"sim_elapsed_hours": rec.get("sim_elapsed_hours"),
                                 "rul_predicted_hours": rec["rul_predicted_hours"]})
            # Recuperação (ex.: manutenção) também atualiza o estado, sem alerta.
            previous = level
            results.append({"event_id": rec.get("event_id"), "risk_level": level,
                            "risk_transition": worsened})

        key = (f"kaplan-rul/historico/{unit}/{now:%Y-%m-%d}/"
               f"{now:%H-%M-%S}-{uuid.uuid4().hex[:8]}.jsonl")
        put_object(bucket, key, "\n".join(json.dumps(r, ensure_ascii=False) for r in recs),
                   "application/x-ndjson")
        put_object(bucket, state_key, json.dumps({"level": previous, "updated_utc": received}),
                   "application/json")

    return {"statusCode": 200,
            "body": json.dumps({"stored": len(results), "alerts": alerts, "results": results},
                               ensure_ascii=False)}
