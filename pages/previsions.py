import sys
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent))

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from sqlalchemy import bindparam, text
from sqlalchemy.exc import OperationalError

from database.connection import get_engine

try:
    from database.connection import run_with_retry
except ImportError:
    def run_with_retry(fn, retries: int = 2, delay: float = 0.8):
        """Exécute une fonction d'accès DB en retentant en cas de coupure SSL/connexion."""
        last_err = None
        for attempt in range(retries + 1):
            try:
                return fn()
            except OperationalError as exc:
                last_err = exc
                msg = str(exc).lower()
                transient = (
                    "ssl connection has been closed unexpectedly" in msg
                    or "server closed the connection unexpectedly" in msg
                    or "connection timed out" in msg
                    or "terminating connection" in msg
                )
                if not transient or attempt == retries:
                    raise
                time.sleep(delay * (attempt + 1))
        raise last_err


st.set_page_config(
    page_title="Prévisions Médico-Financières - Mutuelle SAHI",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

COLOR_PRIMARY_BLUE = "#0062BD"
COLOR_SECONDARY_GREEN = "#1AA843"
COLOR_WARNING = "#F59E0B"
COLOR_DANGER = "#EF4444"
COLOR_DARK_TEXT = "#0F172A"
COLOR_MUTED_TEXT = "#64748B"

engine = get_engine()


@st.cache_data(ttl=600)
def load_monthly_series(zones: tuple[str, ...]) -> pd.DataFrame:
    """Charge et agrège les séries mensuelles de soins, remboursements et cotisations."""
    zone_clause_s = ""
    zone_clause_cot = ""
    params = {}
    bindparams = []

    if zones:
        zone_clause_s = "AND zone IN :zones"
        zone_clause_cot = "AND zone IN :zones"
        params["zones"] = list(zones)
        bindparams.append(bindparam("zones", expanding=True))

    q_sinistres = text(f"""
        SELECT
            DATE_TRUNC('month', CAST(date_d_admission AS DATE))::date AS mois,
            COALESCE(SUM(montant_des_soins), 0) AS total_soins,
            COALESCE(SUM(montant_rembourse), 0) AS total_rembourse,
            COUNT(DISTINCT sinistre) AS nb_sinistres
        FROM fact_sinistre
        WHERE date_d_admission IS NOT NULL
        {zone_clause_s}
        GROUP BY 1
        ORDER BY 1;
    """)

    if bindparams:
        q_sinistres = q_sinistres.bindparams(*bindparams)

    q_cotis = text(f"""
        SELECT
            DATE_TRUNC('month', CAST(daterecucotisation AS DATE))::date AS mois,
            COALESCE(SUM(montant_cotisation_payee), 0) AS total_cotisations
        FROM fact_cotisation
        WHERE daterecucotisation IS NOT NULL
        {zone_clause_cot}
        GROUP BY 1
        ORDER BY 1;
    """)

    if bindparams:
        q_cotis = q_cotis.bindparams(*bindparams)

    def _fetch():
        with engine.connect() as conn:
            df_s = pd.read_sql(q_sinistres, conn, params=params)
            df_c = pd.read_sql(q_cotis, conn, params=params)
        return df_s, df_c

    df_s, df_c = run_with_retry(_fetch)

    if df_s.empty and df_c.empty:
        return pd.DataFrame()

    df_s["mois"] = pd.to_datetime(df_s["mois"])
    df_c["mois"] = pd.to_datetime(df_c["mois"])

    min_date = min(
        [
            d
            for d in [
                df_s["mois"].min() if not df_s.empty else None,
                df_c["mois"].min() if not df_c.empty else None,
            ]
            if d is not None
        ]
    )
    max_date = max(
        [
            d
            for d in [
                df_s["mois"].max() if not df_s.empty else None,
                df_c["mois"].max() if not df_c.empty else None,
            ]
            if d is not None
        ]
    )

    grid = pd.DataFrame({"mois": pd.date_range(start=min_date, end=max_date, freq="MS")})
    df = grid.merge(df_s, on="mois", how="left").merge(df_c, on="mois", how="left")

    for col in ["total_soins", "total_rembourse", "nb_sinistres", "total_cotisations"]:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    return df


def forecast_series_damped_seasonal(
    series: pd.Series,
    dates: pd.Series,
    horizon: int = 6,
    damping: float = 0.85,
    max_growth_per_step: float = 0.25,
) -> pd.DataFrame:
    """
    Prévision réaliste combinant :
    - tendance linéaire régularisée et amortie (damping),
    - indices saisonniers mensuels bornés,
    - bande d'incertitude croissante avec l'horizon.
    """
    y = series.to_numpy(dtype=float)
    n = len(y)
    months = pd.to_datetime(dates)

    if n == 0:
        return pd.DataFrame()

    if n == 1:
        base = max(float(y[0]), 0.0)
        future_dates = pd.date_range(
            start=months.iloc[-1] + pd.offsets.MonthBegin(1),
            periods=horizon,
            freq="MS",
        )
        return pd.DataFrame({
            "mois": future_dates,
            "prevision": [base] * horizon,
            "borne_basse": [max(base * 0.7, 0.0)] * horizon,
            "borne_haute": [base * 1.3] * horizon,
        })

    # 1. Tendance linéaire simple sur l'indice temporel t = 0..n-1
    t = np.arange(n, dtype=float)
    t_centered = t - t.mean()
    denom = np.sum(t_centered ** 2)
    slope = float(np.sum(t_centered * (y - y.mean())) / denom) if denom > 0 else 0.0

    # Borner la pente pour éviter une dérive explosive sur séries courtes
    mean_y = max(float(np.mean(y)), 1.0)
    max_slope = mean_y * max_growth_per_step
    slope = float(np.clip(slope, -max_slope, max_slope))

    trend_fitted = float(y.mean()) + slope * t_centered
    trend_fitted = np.maximum(trend_fitted, 0.0)

    # 2. Saisonnalité multiplicative par mois (1..12) si au moins 6 points
    seasonal_factors = {m: 1.0 for m in range(1, 13)}
    if n >= 6:
        ratios = np.where(trend_fitted > 1.0, y / np.maximum(trend_fitted, 1.0), 1.0)
        ratios = np.clip(ratios, 0.5, 1.8)
        df_seas = pd.DataFrame({"m": months.dt.month.to_numpy(), "r": ratios})
        global_mean = float(df_seas["r"].mean()) if len(df_seas) > 0 else 1.0
        for m, grp in df_seas.groupby("m"):
            raw_factor = float(grp["r"].mean())
            smoothed = 0.6 * raw_factor + 0.4 * (global_mean if global_mean > 0 else 1.0)
            seasonal_factors[int(m)] = float(np.clip(smoothed, 0.65, 1.5))

    # 3. Écart-type résiduel historique pour l'intervalle de confiance
    fitted_hist = np.array([
        max(trend_fitted[i] * seasonal_factors[int(months.iloc[i].month)], 0.0)
        for i in range(n)
    ])
    residuals = y - fitted_hist
    sigma = float(np.std(residuals, ddof=1)) if n > 2 else 0.15 * mean_y
    sigma = max(sigma, 0.05 * mean_y)

    # 4. Projection sur l'horizon futur avec amortissement de la pente
    future_dates = pd.date_range(
        start=months.iloc[-1] + pd.offsets.MonthBegin(1),
        periods=horizon,
        freq="MS",
    )

    last_trend = float(trend_fitted[-1])
    current_slope = slope
    rows = []

    for h, dt in enumerate(future_dates, start=1):
        current_slope = current_slope * damping
        last_trend = max(last_trend + current_slope, 0.0)
        s_factor = seasonal_factors[int(dt.month)]

        pred = max(last_trend * s_factor, 0.0)
        spread = 1.28 * sigma * np.sqrt(1.0 + 0.15 * h)
        low = max(pred - spread, 0.0)
        high = pred + spread

        rows.append({
            "mois": dt,
            "prevision": round(pred, 0),
            "borne_basse": round(low, 0),
            "borne_haute": round(high, 0),
        })

    return pd.DataFrame(rows)


# ---------------------------------------------------------
# Interface Streamlit
# ---------------------------------------------------------
st.title("📈 Prévisions Médico-Financières — Mutuelle SAHI")
st.caption("Projection mensuelle amortie et saisonnalisée des remboursements, cotisations et du ratio S/P.")

try:
    df_z = run_with_retry(
        lambda: pd.read_sql(
            text("SELECT DISTINCT zone FROM dim_contrat WHERE zone IS NOT NULL AND zone != '' ORDER BY zone;"),
            engine,
        )
    )
    zones_all = df_z["zone"].tolist() if not df_z.empty else []
except Exception as e:
    st.error(f"Erreur lors du chargement des zones : {e}")
    zones_all = []

col_ctrl1, col_ctrl2 = st.columns([3, 1])
with col_ctrl1:
    selected_zones = st.multiselect("Zones / Agences", options=zones_all, default=zones_all)
with col_ctrl2:
    horizon_months = st.slider("Horizon de prévision (mois)", min_value=3, max_value=12, value=6)

df_hist = load_monthly_series(tuple(selected_zones))

if df_hist.empty or len(df_hist) < 2:
    st.warning("Données historiques insuffisantes (au moins 2 mois requis) pour calculer une prévision fiable.")
    st.stop()

fc_remb = forecast_series_damped_seasonal(df_hist["total_rembourse"], df_hist["mois"], horizon=horizon_months)
fc_cotis = forecast_series_damped_seasonal(df_hist["total_cotisations"], df_hist["mois"], horizon=horizon_months)

tot_remb_prevu = fc_remb["prevision"].sum()
tot_cotis_prevu = fc_cotis["prevision"].sum()
ratio_sp_prevu = (tot_remb_prevu / tot_cotis_prevu * 100) if tot_cotis_prevu > 0 else 0.0

m1, m2, m3 = st.columns(3)
m1.metric(f"Remboursements prévus ({horizon_months} mois)", f"{tot_remb_prevu:,.0f} Ar")
m2.metric(f"Cotisations prévues ({horizon_months} mois)", f"{tot_cotis_prevu:,.0f} Ar")
m3.metric("Ratio S/P projeté", f"{ratio_sp_prevu:.1f} %")

fig = go.Figure()

fig.add_trace(go.Scatter(
    x=df_hist["mois"],
    y=df_hist["total_rembourse"],
    mode="lines+markers",
    name="Remboursements (Historique)",
    line=dict(color=COLOR_PRIMARY_BLUE, width=3),
))

fig.add_trace(go.Scatter(
    x=df_hist["mois"],
    y=df_hist["total_cotisations"],
    mode="lines+markers",
    name="Cotisations encaissées (Historique)",
    line=dict(color=COLOR_SECONDARY_GREEN, width=2.5, dash="dot"),
))

fig.add_trace(go.Scatter(
    x=fc_remb["mois"],
    y=fc_remb["prevision"],
    mode="lines+markers",
    name="Remboursements (Prévision)",
    line=dict(color=COLOR_DANGER, width=3, dash="dash"),
))

fig.add_trace(go.Scatter(
    x=list(fc_remb["mois"]) + list(fc_remb["mois"])[::-1],
    y=list(fc_remb["borne_haute"]) + list(fc_remb["borne_basse"])[::-1],
    fill="toself",
    fillcolor="rgba(239, 68, 68, 0.14)",
    line=dict(color="rgba(255,255,255,0)"),
    hoverinfo="skip",
    name="Intervalle de confiance (Remboursements)",
))

fig.add_trace(go.Scatter(
    x=fc_cotis["mois"],
    y=fc_cotis["prevision"],
    mode="lines+markers",
    name="Cotisations (Prévision)",
    line=dict(color="#059669", width=2.5, dash="dash"),
))

fig.update_layout(
    title="Trajectoire Historique et Prévisionnelle (Remboursements vs Cotisations)",
    xaxis_title="Mois",
    yaxis_title="Montant (Ar)",
    template="plotly_white",
    hovermode="x unified",
)

st.plotly_chart(fig, use_container_width=True)

df_table = pd.DataFrame({
    "Mois": fc_remb["mois"].dt.strftime("%Y-%m"),
    "Remboursement Prévu (Ar)": fc_remb["prevision"],
    "Borne Basse Remb. (Ar)": fc_remb["borne_basse"],
    "Borne Haute Remb. (Ar)": fc_remb["borne_haute"],
    "Cotisation Prévue (Ar)": fc_cotis["prevision"],
})
df_table["Ratio S/P Prévu (%)"] = np.where(
    df_table["Cotisation Prévue (Ar)"] > 0,
    (df_table["Remboursement Prévu (Ar)"] / df_table["Cotisation Prévue (Ar)"]) * 100,
    0.0,
)

st.dataframe(
    df_table.style.format({
        "Remboursement Prévu (Ar)": "{:,.0f}",
        "Borne Basse Remb. (Ar)": "{:,.0f}",
        "Borne Haute Remb. (Ar)": "{:,.0f}",
        "Cotisation Prévue (Ar)": "{:,.0f}",
        "Ratio S/P Prévu (%)": "{:.1f} %",
    }),
    use_container_width=True,
)