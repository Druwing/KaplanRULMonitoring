"""Engenharia de atributos causal por unidade (sem vazamento de futuro).

Todo atributo em t usa apenas observações ≤ t da mesma unidade, como
aconteceria em operação online. Janelas são definidas em horas e convertidas
para número de amostras pela resolução do dataset.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

OPERATIONAL = [
    "p_closeAvg", "p_closeMin", "p_closeMax", "p_openAvg", "p_openMin", "p_openMax",
    "Glycerol", "abs_pressure_delta_dataset_units", "pressure_load_ratio_proxy",
    "activity_proxy_from_pressure_span", "normal_load_proxy_N",
    "oscillation_cycles_assumed_interval", "sliding_distance_assumed_m_interval",
]
SENSORS = ["bearing_temp_C", "vibration_rms_mm_s", "radial_displacement_um"]
ROLL_WINDOWS_H = (24, 168, 720)
SLOPE_WINDOWS_H = (168, 720)
BASELINE_H = 168.0
# Critério de engenharia (limite de desgaste de projeto): conhecido a priori,
# diferente do limite latente sorteado por unidade no simulador.
DESIGN_WEAR_LIMIT_UM = 500.0


def ensure_unit_id(data: pd.DataFrame) -> pd.DataFrame:
    if "unit_id" not in data.columns:
        data = data.copy()
        data["unit_id"] = data["turbine"].astype(str) + "-S" + data["scenario_id"].astype(str)
    return data


def _rolling_slope(x: pd.Series, t: pd.Series, window: int) -> pd.Series:
    """Inclinação por mínimos quadrados em janela móvel: cov(t,x)/var(t)."""
    minp = max(window // 4, 3)
    mean_t = t.rolling(window, min_periods=minp).mean()
    mean_x = x.rolling(window, min_periods=minp).mean()
    mean_tx = (t * x).rolling(window, min_periods=minp).mean()
    mean_tt = (t * t).rolling(window, min_periods=minp).mean()
    var_t = mean_tt - mean_t**2
    return (mean_tx - mean_t * mean_x) / var_t.where(var_t > 1e-9)


def _unit_features(g: pd.DataFrame, dt_h: float) -> pd.DataFrame:
    g = g.sort_values("sim_elapsed_hours").copy()
    t = g["sim_elapsed_hours"]
    out = {}

    # Uso acumulado: computável a partir do SCADA desde a instalação da bucha.
    dist = g["sliding_distance_assumed_m_interval"].fillna(0.0)
    out["cum_sliding_distance_m"] = dist.cumsum()
    out["cum_archard_work_Nm"] = (g["normal_load_proxy_N"].fillna(0.0) * dist).cumsum()
    out["cum_glycerol_hours"] = (g["Glycerol"].fillna(0) * g["dt_hours"]).cumsum()

    for s in SENSORS:
        if s not in g.columns:
            continue
        raw = g[s]
        # Filtro robusto de picos (Hampel simplificado) + preenchimento causal.
        med = raw.rolling(int(max(24 / dt_h, 3)), min_periods=1).median()
        mad = (raw - med).abs().rolling(int(max(24 / dt_h, 3)), min_periods=1).median()
        clean = raw.where((raw - med).abs() <= 4 * 1.4826 * mad.clip(lower=1e-6)).ffill()
        out[f"{s}_clean"] = clean
        base_n = int(max(BASELINE_H / dt_h, 3))
        # Linha de base de comissionamento estritamente causal: mediana expansiva
        # nas primeiras BASELINE_H horas e congelada depois (igual ao streaming).
        expanding = clean.iloc[:base_n].expanding(min_periods=1).median()
        baseline = expanding.reindex(clean.index).ffill()
        out[f"{s}_delta_baseline"] = clean - baseline
        for w in ROLL_WINDOWS_H:
            n = int(max(w / dt_h, 2))
            out[f"{s}_med_{w}h"] = clean.rolling(n, min_periods=1).median()
        n168 = int(max(168 / dt_h, 2))
        out[f"{s}_std_168h"] = clean.rolling(n168, min_periods=2).std()
        out[f"{s}_ewm_168h"] = clean.ewm(halflife=n168, min_periods=1).mean()
        for w in SLOPE_WINDOWS_H:
            out[f"{s}_slope_{w}h"] = _rolling_slope(clean, t, int(max(w / dt_h, 4)))

    feat = pd.DataFrame(out, index=g.index)
    if "radial_displacement_um_delta_baseline" in feat:
        # Taxa de desgaste observada por unidade de trabalho Archard (≈ K efetivo).
        wear_proxy = feat["radial_displacement_um_delta_baseline"].rolling(
            int(max(168 / dt_h, 2)), min_periods=1).median()
        feat["wear_proxy_um"] = wear_proxy
        feat["k_hat_um_per_MNm"] = wear_proxy / (feat["cum_archard_work_Nm"] / 1e6).where(
            feat["cum_archard_work_Nm"] > 1e5)
        # Extrapolação do indicador de saúde até o limite de projeto.
        margin = (DESIGN_WEAR_LIMIT_UM - wear_proxy).clip(lower=0.0)
        feat["wear_margin_um"] = margin
        avg_rate = (wear_proxy / t.where(t > 168.0)).clip(lower=1e-3)            # µm/h desde a instalação
        recent_rate = wear_proxy.diff(int(max(720 / dt_h, 2))) / 720.0           # µm/h nos últimos 30 d
        feat["ttl_extrap_avg_rate_h"] = (margin / avg_rate).clip(upper=3e4)
        feat["ttl_extrap_recent_rate_h"] = (margin / recent_rate.clip(lower=1e-3)).clip(upper=3e4)
    if "t_oilAvg" in g.columns and "bearing_temp_C_clean" in feat:
        feat["temp_rise_over_oil_C"] = (feat["bearing_temp_C_clean"] - g["t_oilAvg"]).rolling(
            int(max(168 / dt_h, 2)), min_periods=1).median()
    if "wear_depth_sim_um" in g.columns:   # dataset legado (desgaste "medido")
        feat["k_hat_legacy"] = g["wear_depth_sim_um"] / (feat["cum_archard_work_Nm"] / 1e6).where(
            feat["cum_archard_work_Nm"] > 1e3)
    return feat


def build_features(data: pd.DataFrame) -> pd.DataFrame:
    data = ensure_unit_id(data)
    dt_h = float(data["dt_hours"].median())
    parts = [_unit_features(g, dt_h) for _, g in data.groupby("unit_id", sort=False)]
    feats = pd.concat(parts).reindex(data.index)
    out = pd.concat([data, feats], axis=1)
    return out.replace([np.inf, -np.inf], np.nan)


def realistic_feature_list(frame: pd.DataFrame) -> list[str]:
    cols = [c for c in OPERATIONAL if c in frame.columns]
    cols += ["sim_elapsed_hours", "cum_sliding_distance_m", "cum_archard_work_Nm", "cum_glycerol_hours"]
    engineered = [c for c in frame.columns if any(c.startswith(s + "_") for s in SENSORS)]
    cols += engineered
    cols += [c for c in ("wear_proxy_um", "k_hat_um_per_MNm", "temp_rise_over_oil_C", "wear_margin_um",
                         "ttl_extrap_avg_rate_h", "ttl_extrap_recent_rate_h") if c in frame.columns]
    return list(dict.fromkeys(cols))
