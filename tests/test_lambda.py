import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "aws"))
import lambda_function as lf


def test_classify():
    assert lf.classify(1000, 720, 168) == "NORMAL"
    assert lf.classify(720, 720, 168) == "ALERTA"
    assert lf.classify(100, 720, 168) == "CRITICO"


def test_histerese_evita_alarme_piscando():
    # Estava em ALERTA; RUL sobe um pouco acima de 720 h, mas dentro da histerese de 15%.
    assert lf.classify_with_hysteresis(800, "ALERTA", 720, 168, 0.15) == "ALERTA"
    # Acima de 828 h (720 x 1,15) o nível volta a NORMAL.
    assert lf.classify_with_hysteresis(900, "ALERTA", 720, 168, 0.15) == "NORMAL"


def test_alerta_so_quando_piora(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_MODE_DIR", str(tmp_path))
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    def ev(i, rul):
        return {"event_id": f"e{i}", "unit_id": "U1", "turbine": "Turbine_2",
                "sim_elapsed_hours": float(i), "rul_predicted_hours": rul}

    resposta = lf.lambda_handler(
        {"events": [ev(1, 2500), ev(2, 650), ev(3, 640)], "reset_state": True}, None)
    body = json.loads(resposta["body"])
    assert len(body["alerts"]) == 1            # só a transição NORMAL -> ALERTA
    assert body["alerts"][0]["to"] == "ALERTA"
    assert body["alerts"][0]["llm_source"].startswith("regras")   # sem chave, usa regras


def test_gabarito_sintetico_nao_e_gravado(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_MODE_DIR", str(tmp_path))
    monkeypatch.setenv("S3_BUCKET", "b")
    lf.lambda_handler({"events": [{"event_id": "x", "unit_id": "U2", "sim_elapsed_hours": 1.0,
                                   "rul_predicted_hours": 5000, "RUL_sim_hours": 4000}],
                       "reset_state": True}, None)
    arquivos = list((tmp_path / "s3").rglob("*.jsonl"))
    assert arquivos and "RUL_sim_hours" not in arquivos[0].read_text()