"""Dashboard: métricas em tempo real e logs dos serviços (somente leitura).

Consulta as APIs de inferência e integrações e lê os logs JSONL que os serviços
gravam no volume compartilhado.
"""
import json
import os
from collections import deque
from pathlib import Path

import altair as alt
import pandas as pd
import requests
import streamlit as st

INFERENCE_URL = os.environ.get("INFERENCE_URL", "http://inference:8000")
INTEGRATIONS_URL = os.environ.get(
    "INTEGRATIONS_URL", "http://integrations:8001")
LOG_DIR = Path(os.environ.get("LOG_DIR", "/runtime/logs"))
LEVEL_ICON = {"NORMAL": "🟢", "ALERTA": "🟠", "CRITICO": "🔴"}
LOG_COLOR = {"INFO": "#9e9e9e", "WARNING": "#ef6c00", "ERROR": "#c62828"}

st.set_page_config(page_title="Monitoramento RUL Kaplan",
                   page_icon="📈", layout="wide")


def get(url: str, **params):
    try:
        r = requests.get(url, params=params, timeout=5)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def tail_logs(max_lines: int) -> pd.DataFrame:
    rows = []
    for path in sorted(LOG_DIR.glob("*.jsonl")):
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in deque(f, maxlen=max_lines):
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                base = {k: rec.pop(k, "")
                        for k in ("ts", "service", "level", "msg")}
                # Campos extras variam por registro (podem ser listas): vira texto.
                base["detalhes"] = ", ".join(
                    f"{k}={v}" for k, v in rec.items() if v not in (None, ""))
                rows.append(base)
    if not rows:
        return pd.DataFrame(columns=["ts", "service", "level", "msg", "detalhes"])
    return pd.DataFrame(rows).sort_values("ts", ascending=False)


with st.sidebar:
    st.header("Controles")
    refresh = st.slider("Atualizar a cada (s)", 1, 15, 2)
    log_lines = st.slider("Linhas de log por serviço", 50, 2000, 300, step=50)
    st.caption(
        "Dados sintéticos — projeto acadêmico. Alertas exigem revisão humana.")

st.title("📈 Monitoramento em tempo real — RUL da bucha Kaplan")
tab_metrics, tab_logs = st.tabs(["Métricas", "Logs"])


@st.fragment(run_every=refresh)
def metrics_view():
    m = get(f"{INFERENCE_URL}/metrics")
    s = get(f"{INTEGRATIONS_URL}/status") or {}
    if not m:
        st.warning(f"Serviço de inferência indisponível em {INFERENCE_URL}.")
        return
    c = m["counters"]
    k = st.columns(7)
    k[0].metric("Eventos/s (60 s)", f"{m['throughput_events_per_s']:.1f}")
    k[1].metric("Latência p95", f"{m['latency_ms']['p95']:.0f} ms",
                help=f"Tempo de inferência por lote. p50 = {m['latency_ms']['p50']:.0f} ms")
    k[2].metric("Previsões", f"{c.get('predictions', 0):,}")
    k[3].metric(
        "MAE online", f"{m['mae_online_hours']:.0f} h" if m["mae_online_hours"] else "—")
    k[4].metric("Alertas", s.get("counters", {}).get("alerts", 0))
    k[5].metric("Fila p/ integrações", m["forward_queue"])
    k[6].metric("Integrações", s.get("mode", "offline"))
    errs = c.get("forward_errors", 0) + \
        s.get("counters", {}).get("invoke_errors", 0)
    if errs:
        st.error(f"{errs} erro(s) de integração — veja a aba Logs.")

    units = pd.DataFrame(m["units"])
    if units.empty:
        st.info("Aguardando leituras do simulador de sensores...")
        return
    official = s.get("unit_levels", {})
    units["nível"] = [f"{LEVEL_ICON.get(official.get(u, lv), '')} {official.get(u, lv)}"
                      for u, lv in zip(units["unit_id"], units["risk_level"])]
    st.subheader("Frota")
    st.dataframe(
        units[["unit_id", "nível", "sim_elapsed_hours", "rul_predicted_hours", "rul_p05_hours",
               "rul_p95_hours", "reference_rul_hours", "mae_online_hours", "readings"]].rename(columns={
                   "unit_id": "unidade", "sim_elapsed_hours": "operação (h)", "rul_predicted_hours": "RUL previsto (h)",
                   "rul_p05_hours": "p05 (h)", "rul_p95_hours": "p95 (h)", "reference_rul_hours": "RUL referência (h)",
                   "mae_online_hours": "MAE online (h)", "readings": "leituras"}),
        hide_index=True, use_container_width=True,
        column_config={c: st.column_config.NumberColumn(format="%.0f") for c in
                       ["operação (h)", "RUL previsto (h)", "p05 (h)", "p95 (h)", "RUL referência (h)",
                        "MAE online (h)"]})

    left, right = st.columns([3, 2])
    with left:
        unit = st.selectbox("Unidade", units["unit_id"], key="unit")
        ev = pd.DataFrame(
            get(f"{INFERENCE_URL}/events", unit_id=unit, limit=5000) or [])
        if not ev.empty:
            base = alt.Chart(ev).encode(
                x=alt.X("sim_elapsed_hours:Q", title="Operação (h)"))
            layers = [base.mark_area(opacity=0.2).encode(y=alt.Y("rul_p05_hours:Q", title="RUL (h)"),
                                                         y2="rul_p95_hours:Q"),
                      base.mark_line().encode(y="rul_predicted_hours:Q")]
            if "reference_rul_hours" in ev:
                layers.append(base.mark_line(color="#9e9e9e", strokeDash=[
                              4, 3]).encode(y="reference_rul_hours:Q"))
            th = pd.DataFrame({"y": [ev["risk_threshold_hours"].iloc[-1], ev["critical_threshold_hours"].iloc[-1]],
                               "limiar": ["ALERTA", "CRÍTICO"]})
            layers.append(alt.Chart(th).mark_rule(strokeDash=[6, 4]).encode(
                y="y:Q", color=alt.Color("limiar:N", scale=alt.Scale(range=["#ef6c00", "#c62828"]))))
            st.altair_chart(alt.layer(*layers).properties(height=320, title="RUL previsto (azul, faixa p05–p95 entre árvores, não calibrada) "
                            "× referência sintética (cinza)"), use_container_width=True)
    with right:
        st.markdown("**Alertas recentes**")
        alerts = get(f"{INTEGRATIONS_URL}/alerts", limit=20) or []
        if not alerts:
            st.caption("Nenhum alerta até agora.")
        for a in reversed(alerts):
            with st.expander(f"{LEVEL_ICON.get(a['to'], '')} {a['unit']}: {a['from']} → {a['to']} · "
                             f"RUL {a['rul_predicted_hours']:.0f} h · {a['llm_source'][:30]}"):
                st.markdown(a["llm_conclusion"])

    with st.expander("Modelo em produção"):
        st.json(m["model"])


@st.fragment(run_every=refresh)
def logs_view():
    df = tail_logs(log_lines)
    f1, f2, f3 = st.columns([2, 2, 3])
    services = f1.multiselect("Serviço", sorted(
        df["service"].unique()), key="svc")
    levels = f2.multiselect("Nível", ["INFO", "WARNING", "ERROR"], key="lvl")
    text = f3.text_input("Contém", key="txt")
    if services:
        df = df[df["service"].isin(services)]
    if levels:
        df = df[df["level"].isin(levels)]
    if text:
        df = df[df["msg"].str.contains(
            text, case=False) | df["detalhes"].str.contains(text, case=False)]
    counts = df["level"].value_counts()
    st.caption(f"{len(df)} registros · " +
               " · ".join(f"{k}: {v}" for k, v in counts.items()))
    st.dataframe(df.head(500).style.map(lambda v: f"color: {LOG_COLOR.get(v, '')}", subset=["level"]),
                 hide_index=True, use_container_width=True, height=560)


with tab_metrics:
    metrics_view()
with tab_logs:
    logs_view()
