import streamlit as st
import pandas as pd
import plotly.graph_objects as go
import pytz
from datetime import date, datetime, timedelta

from utils import sheets_db, data_fetch, returns, index_valuation, index_holdings, index_growth

# ----- Page config with collapsed sidebar -----
st.set_page_config(
    page_title="China Portfolio & ETF Tracker",
    layout="wide",
    initial_sidebar_state="collapsed",
)

BEIJING_TZ = pytz.timezone("Asia/Shanghai")

# ----- Custom CSS -----
st.markdown(
    """
    <style>
        .block-container {
            padding-top: 2.5rem !important;
            padding-bottom: 5rem !important;
        }
        h1 {
            margin-top: 0rem !important;
            margin-bottom: 0.25rem !important;
        }
        .stCaption {
            margin-top: -0.25rem !important;
            margin-bottom: 0.5rem !important;
        }
        h2, h3 {
            margin-top: 0.5rem !important;
            margin-bottom: 0.25rem !important;
        }
        footer {
            margin-bottom: 2rem;
        }
        
        /* --- MOBILE TABLE FIXES --- */
        [data-testid="stDataFrame"] {
            max-width: 100% !important;
            overflow: hidden !important; 
        }
        [data-testid="stDataFrame"] th, 
        [data-testid="stDataFrame"] td {
            word-break: break-word !important;
            white-space: normal !important;
            min-width: 40px !important;
        }
        @media (max-width: 768px) {
            .block-container {
                padding-left: 1rem !important;
                padding-right: 1rem !important;
            }
        }
        
        /* --- STATIC TABLE FIXES --- */
        [data-testid="stTable"] {
            width: 100% !important;
        }
        [data-testid="stTable"] th:not(:first-child), 
        [data-testid="stTable"] td:not(:first-child) {
            text-align: center !important;
            white-space: nowrap !important; 
        }
        [data-testid="stTable"] th:first-child,
        [data-testid="stTable"] td:first-child {
            text-align: left !important;
            width: 40% !important;          
            max-width: 250px !important;
            white-space: normal !important; 
            word-break: break-word !important;
        }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("📈 China Portfolio & ETF Tracker")
st.caption(
    "All performance figures are **total return** (price change + dividends "
    "reinvested), not just price change. The CSI 300 benchmark line/row is "
    "price return (excl. dividends)."
)

CSI300_LABEL = "CSI 300"

PORTFOLIO_LABELS = sheets_db.get_portfolios()

def _deduplicate_index_data(data):
    """Helper to remove duplicate dates from DataFrames, Series, or dicts of them."""
    if isinstance(data, pd.DataFrame):
        return data[~data.index.duplicated(keep='last')]
    elif isinstance(data, pd.Series):
        return data[~data.index.duplicated(keep='last')]
    elif isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, (pd.DataFrame, pd.Series)):
                data[k] = v[~v.index.duplicated(keep='last')]
        return data
    return data

def load_holdings(tab_name: str) -> list[dict]:
    df = sheets_db.read_df(tab_name)
    holdings = []
    for _, row in df.iterrows():
        try:
            holdings.append({
                "ticker": str(row["ticker"]).strip(),
                "asset_type": str(row.get("asset_type", "stock")).strip().lower() or "stock",
                "weight": float(row["weight"]) / 100.0,
                "inception_date": pd.to_datetime(row["purchase_date"]),
            })
        except (KeyError, ValueError, TypeError):
            continue
    return holdings

def load_backtest(portfolio_label: str) -> pd.Series:
    df = sheets_db.read_df("backtest_history")
    if df.empty:
        return pd.Series(dtype=float)
    df = df[df["portfolio"] == portfolio_label].copy()
    if df.empty:
        return pd.Series(dtype=float)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date")
    # FIX: Drop duplicate dates to prevent reindex errors
    df = df.drop_duplicates(subset=["date"], keep="last")
    return pd.Series(pd.to_numeric(df["index_value"], errors="coerce").values, index=df["date"])

@st.cache_data(ttl=3600, show_spinner=False)
def compute_portfolio_index(tab_name: str, portfolio_label: str, holdings: list[dict]) -> pd.Series:
    price_data = data_fetch.get_prices_batch(holdings)
    
    # FIX: Sanitize price data to remove any duplicate dates
    price_data = _deduplicate_index_data(price_data)

    backtest_index_values = load_backtest(portfolio_label)
    rebalance_freq = sheets_db.get_rebalance_frequency(portfolio_label)
    live_start_date = backtest_index_values.index[-1] if not backtest_index_values.empty else None

    live_index = returns.compute_live_index(
        holdings, price_data,
        rebalance_frequency=rebalance_freq,
        live_start_date=live_start_date,
    )

    if live_index.empty and holdings:
        live_index = returns.compute_live_index(
            holdings, price_data,
            rebalance_frequency=rebalance_freq,
            live_start_date=None,
        )
        if not live_index.empty and live_start_date is not None:
            live_index = live_index[live_index.index >= live_start_date]

    combined_index = returns.chain_link_backtest(backtest_index_values, live_index)
    
    # FIX: Ensure the final combined index has no duplicates
    if not combined_index.empty:
        combined_index = combined_index[~combined_index.index.duplicated(keep='last')]
        
    return combined_index

def load_watchlist() -> pd.DataFrame:
    return sheets_db.read_df("watchlist_etfs")

with st.spinner("Loading your data..."):
    backtest_df = sheets_db.read_df("backtest_history")
    series_options = {}

    for tab_name, label in PORTFOLIO_LABELS.items():
        holdings = load_holdings(tab_name)
        if holdings or not backtest_df[backtest_df["portfolio"] == label].empty:
            series_options[label] = compute_portfolio_index(tab_name, label, holdings)

    watchlist_df = load_watchlist()
    if not watchlist_df.empty:
        watchlist_prices = data_fetch.get_watchlist_prices(watchlist_df)
        series_options.update(watchlist_prices)

    # Sort series_options based on saved display order
    order_map = sheets_db.get_display_order()
    sorted_keys = sorted(series_options.keys(), key=lambda x: order_map.get(x, 9999))
    series_options = {k: series_options[k] for k in sorted_keys}

    # CSI 300 price history (own Google-Sheets cache tab, append-only)
    csi300_series = data_fetch.get_index_price_history("000300")

if not series_options:
    st.info("No portfolios or watchlist ETFs set up yet. Go to the **Manage** page to add them.")
    st.stop()

@st.fragment(run_every=timedelta(minutes=30))
def render_dashboard(series_options: dict):
    # --- SMART AFTER-CLOSE REFRESH ---
    # After 17:30 Beijing time the app may fetch the bar of the last completed
    # trading day. If that bar is still missing (data source lag or outage),
    # wipe the caches and rerun the whole script. The fragment re-executes
    # every 30 minutes, so a lagging source keeps being retried (at most one
    # wipe per ~25 minutes) until the data actually catches up - previously
    # an open tab could stay on Friday's data all evening after one failed
    # fetch.
    now_beijing = datetime.now(BEIJING_TZ)
    after_close = now_beijing.hour > 17 or (now_beijing.hour == 17 and now_beijing.minute >= 30)
    if after_close:
        try:
            target_day = pd.Timestamp(data_fetch._get_last_trading_day())
        except Exception:
            target_day = None
        series_all = [s for s in list(series_options.values()) + [csi300_series]
                      if s is not None]
        data_dates = [s.dropna().index.max() for s in series_all if not s.dropna().empty]
        latest_data = max(data_dates) if data_dates else None
        stale = target_day is not None and (latest_data is None or latest_data < target_day)
        if stale:
            last_wipe = st.session_state.get("last_stale_wipe_ts")
            if last_wipe is None or (pd.Timestamp.now() - last_wipe).total_seconds() > 1500:
                st.session_state["last_stale_wipe_ts"] = pd.Timestamp.now()
                st.session_state["last_cache_clear_date"] = now_beijing.strftime("%Y-%m-%d")
                st.cache_data.clear()
                st.rerun()
    # --------------------------------

    st.subheader("Performance chart")
    
    col1, col2, col3 = st.columns([3, 2, 1.6])
    with col1:
        chart_choices = list(series_options.keys()) + [CSI300_LABEL]
        choice = st.selectbox("Choose what to chart:", chart_choices)
    with col2:
        period = st.radio("Period", options=["5D", "1M", "3M", "6M", "YTD", "1Y", "2Y", "3Y", "5Y", "Max"], index=9, horizontal=True, key="period_selector")
    with col3:
        st.write("")
        overlay_csi300 = st.checkbox("Overlay CSI 300", value=False, help="Add the CSI 300 price-return index, rebased to 0 at the start of the selected period.")

    if choice == CSI300_LABEL:
        chart_series = csi300_series
    else:
        chart_series = series_options.get(choice)
    if chart_series is None or chart_series.dropna().empty:
        st.warning("No price data available yet for this selection.")
    else:
        chart_series = chart_series.dropna()
        last_date = chart_series.index.max()
        
        if period == "5D":
            start_date = last_date - pd.Timedelta(days=5)
        elif period == "1M":
            start_date = last_date - pd.DateOffset(months=1)
        elif period == "3M":
            start_date = last_date - pd.DateOffset(months=3)
        elif period == "6M":
            start_date = last_date - pd.DateOffset(months=6)
        elif period == "YTD":
            start_date = pd.Timestamp(year=last_date.year, month=1, day=1)
        elif period == "1Y":
            start_date = last_date - pd.DateOffset(years=1)
        elif period == "2Y":
            start_date = last_date - pd.DateOffset(years=2)
        elif period == "3Y":
            start_date = last_date - pd.DateOffset(years=3)
        elif period == "5Y":
            start_date = last_date - pd.DateOffset(years=5)
        else:
            start_date = chart_series.index.min()

        view_series = chart_series[chart_series.index >= start_date]
        if len(view_series) < 2:
            st.warning(f"Not enough data to display for the selected {period} period.")
        else:
            rebased_series = (view_series / view_series.iloc[0] - 1) * 100
            fig = go.Figure()
            fig.add_trace(go.Scatter(x=rebased_series.index, y=rebased_series.values, mode="lines", name=choice, line=dict(width=2)))

            # --- CSI 300 overlay (rebased from 0 over the same window) ---
            show_overlay = overlay_csi300 and choice != CSI300_LABEL
            if show_overlay:
                csi_view = csi300_series[csi300_series.index >= start_date].dropna()
                if len(csi_view) >= 2:
                    csi_rebased = (csi_view / csi_view.iloc[0] - 1) * 100
                    fig.add_trace(go.Scatter(
                        x=csi_rebased.index, y=csi_rebased.values,
                        mode="lines", name=CSI300_LABEL,
                        line=dict(width=1.6, dash="dash", color="#e07b00"),
                        opacity=0.9,
                    ))
                else:
                    st.caption("CSI 300 overlay: not enough benchmark data for this period.")

            y_title = "Price return (%)" if choice == CSI300_LABEL else "Total return (%)"
            fig.update_layout(yaxis_title=y_title, margin=dict(l=10, r=10, t=30, b=10), height=450, dragmode=False, hovermode="x")
            fig.update_xaxes(showspikes=True, spikethickness=1, spikecolor="gray", spikemode="across")
            fig.update_yaxes(showspikes=True, spikethickness=1, spikecolor="gray", spikemode="across")
            plotly_config = {'displayModeBar': False, 'displaylogo': False, 'scrollZoom': False, 'doubleClick': 'reset'}
            st.plotly_chart(fig, use_container_width=True, config=plotly_config)

    st.subheader("Comparison table")
    rows = []
    for label, s in series_options.items():
        if s.dropna().empty:
            continue
        last_trading_day = s.dropna().index.max() 
        row = returns.comparison_row(s, last_trading_day)
        row["Name"] = label
        rows.append(row)

    # --- CSI 300 benchmark row, always the last row of the table ---
    if csi300_series is not None and not csi300_series.dropna().empty:
        csi_last_day = csi300_series.dropna().index.max()
        csi_row = returns.comparison_row(csi300_series, csi_last_day)
        csi_row["Name"] = CSI300_LABEL
        rows.append(csi_row)

    if rows:
        # Added "Max Drawdown" column to the far right
        table_df = pd.DataFrame(rows).set_index("Name")[["1D", "1W", "1M", "3M", "6M", "YTD", "1Y", "2Y", "Max Drawdown"]]
        table_df.index.name = None
        def color_pct(v):
            if pd.isna(v):
                return ""
            return f"color: {'#0a7a2f' if v >= 0 else '#c02020'}"
        styled = table_df.style.format("{:+.2f}%", na_rep="—").map(color_pct)
        st.table(styled)
    else:
        st.info("Not enough data yet to build the comparison table.")

    # ------------------------------------------------------- index valuation
    st.subheader("Index valuation — P/E (TTM)")
    try:
        with st.spinner("Fetching index valuations (once per day after market close)…"):
            pe_df = index_valuation.get_pe_table()
            risk_df = index_valuation.get_risk_table()
        # consensus growth is read from the static cache (Wind overrides +
        # the newest pe_cache snapshot) - instant, no live requests: a failure
        # there must never hide the P/E table itself
        try:
            growth_df = index_growth.get_growth_table()
        except Exception:
            growth_df = pd.DataFrame()
        growth_dates: list[str] = []
        if not growth_df.empty:
            growth_dates = [str(d) for d in growth_df["growth_date"].dropna().tolist()
                            if str(d).strip()]
        growth_asof = f"расчёт от {max(growth_dates)}" if growth_dates else ""
        # per-row {year: growth} maps + the PEG basis; the table gets ONE
        # column per forecast year found in the cache (2026 / 2027 / 2028)
        growth_by_key: dict[str, dict] = {}
        if not growth_df.empty:
            for _, r in growth_df.iterrows():
                yv: dict[int, float] = {}
                for vcol, ycol in (("growth_prev", "growth_prev_year"),
                                   ("growth", "growth_year"),
                                   ("growth_next", "growth_next_year")):
                    y, v = r.get(ycol), r.get(vcol)
                    if y is not None and not pd.isna(y) \
                            and v is not None and not pd.isna(v):
                        yv[int(y)] = float(v)
                growth_by_key[str(r["index_key"])] = {
                    "yv": yv, "peg_growth": r.get("peg_growth")}
        growth_years = sorted({y for g in growth_by_key.values() for y in g["yv"]})
        if not pe_df.empty:
            # median column as text: "45.12" or "—". Wind overrides show up
            # exactly like the official csindex medians - no markers.
            med_col: list[str] = []
            beta_col: list[str] = []
            vol_col: list[str] = []
            growth_cols: dict[int, list[str]] = {y: [] for y in growth_years}
            peg_col: list[str] = []
            risk_by_key = {}
            if not risk_df.empty:
                risk_by_key = {str(r["index_key"]): r
                               for _, r in risk_df.iterrows()}
            for _, r in pe_df.iterrows():
                med = r.get("pe_median")
                if med is None or pd.isna(med):
                    med_col.append("—")
                else:
                    med_col.append(f"{float(med):.2f}")
                rk = risk_by_key.get(str(r["index_key"]))
                beta = rk.get("beta") if rk is not None else None
                vol = rk.get("vol_annual") if rk is not None else None
                beta_col.append(
                    "—" if beta is None or pd.isna(beta)
                    else f"{float(beta):.2f}")
                vol_col.append(
                    "—" if vol is None or pd.isna(vol)
                    else f"{float(vol):.1f}%")
                gk = growth_by_key.get(str(r["index_key"])) or {}
                yv = gk.get("yv") or {}
                for y in growth_years:
                    v = yv.get(y)
                    growth_cols[y].append("—" if v is None else f"{v:+.1f}%")
                pe_val = r.get("pe")
                pe_val = None if pe_val is None or pd.isna(pe_val) else float(pe_val)
                pg = gk.get("peg_growth")
                peg = index_growth.peg_from(pe_val,
                                            None if pg is None or pd.isna(pg)
                                            else float(pg))
                peg_col.append("—" if peg is None else f"{float(peg):.2f}")
            display_df = pe_df.set_index("label")[["pe"]].copy()
            display_df.columns = ["P/E (TTM)"]
            display_df["Медиана P/E, 5 лет"] = med_col
            display_df["Бета (к CSI 300)"] = beta_col
            display_df["Волатильность, % год."] = vol_col
            for y in growth_years:
                display_df[f"Рост прибыли {y}, %"] = growth_cols[y]
            display_df["PEG"] = peg_col
            display_df.index.name = None
            styled_pe = display_df.style.format({"P/E (TTM)": "{:.2f}"}, na_rep="—")
            st.table(styled_pe)
            years_txt = ", ".join(str(y) for y in growth_years)
            if len(growth_years) >= 2:
                span = f"{growth_years[0]}–{growth_years[-1]}"
                chain = "×".join(f"(1+рост {y})" for y in growth_years)
                root_word = ("квадратный" if len(growth_years) == 2
                             else "кубический" if len(growth_years) == 3
                             else "корень из")
                peg_txt = (
                    ". PEG = дневной P/E / среднегодовой темп роста прибыли "
                    f"за все показанные прогнозные годы (сейчас CAGR {span}: "
                    f"{root_word} корень из {chain} − 1); если каких-то лет "
                    "нет — по самому длинному непрерывному ряду из доступных"
                )
            else:
                peg_txt = ". PEG = дневной P/E / прогнозный рост прибыли"
            st.caption(
                "Это TTM P/E индекса на основе данных из публичных китайских "
                "финансовых агрегаторов. Бета — к индексу CSI 300 (у самого "
                "CSI 300 равна 1,00), волатильность — годовая по дневным "
                "доходностям; окно — с начала 2024 года по последнюю дату. "
                "Ряды: индексы — официальные закрытия (csindex.com.cn / "
                "hq.cnindex.com.cn), строки Гонконга и «Новая энергетика» — "
                "их ETF на A-share в юанях (с реинвестированием). "
                "Прогноз роста прибыли — консенсус аналитиков (суммарная "
                "чистая прибыль участников индекса: A-акции — сводный "
                "прогноз Eastmoney, Гонконг — ET Net): ожидаемый рост за "
                "каждый год к предыдущему"
                + (f" ({years_txt})" if years_txt else "")
                + (f", {growth_asof}" if growth_asof else "")
                + peg_txt
                + ". PEG не считается при росте ≤ 0 или > 100% в год; ручное "
                "значение из Wind (вкладка wind_medians, столбец growth_pct) "
                "перекрывает базу PEG."
            )
        else:
            st.info("Index valuation data is not available right now.")
    except Exception:
        st.info("Index valuation data is not available right now.")

    # --------------------------------------------- top-10 constituents
    st.subheader("Состав индексов — топ-10 компаний")
    holdings_labels = index_holdings.get_index_labels()
    sel_label = st.selectbox("Индекс:", holdings_labels, key="holdings_index")
    sel_key = index_holdings.get_key_for_label(sel_label)
    try:
        with st.spinner("Загружаю состав индекса…"):
            holdings = index_holdings.get_top10(sel_key)
    except Exception:
        holdings = None

    def _holdings_table(df: pd.DataFrame):
        max_w = float(df["Вес, %"].max()) if not df["Вес, %"].dropna().empty else 1.0
        st.dataframe(
            df,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Вес, %": st.column_config.ProgressColumn(
                    "Вес, %", min_value=0.0,
                    max_value=max(max_w * 1.15, 0.5), format="%.2f%%",
                ),
            },
        )

    if holdings is None or (not holdings.get("composite") and holdings.get("df", pd.DataFrame()).empty):
        st.info("Состав этого индекса сейчас недоступен — попробуйте позже.")
    elif holdings.get("composite"):
        # composite strategy: one section per ETF, top-3 stocks each
        for sec in holdings["sections"]:
            st.markdown(f"##### {sec['title']}")
            _holdings_table(sec["df"])
            st.caption(f"Веса на {sec['date']} — официальный файл индекса.")
        st.caption(holdings["caption"])
    else:
        _holdings_table(holdings["df"])
        st.caption(holdings["caption"])

render_dashboard(series_options)
