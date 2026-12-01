"""
Persistence layer: everything is stored in one Google Sheet, in separate tabs.
"""
from __future__ import annotations
import time
import gspread
import pandas as pd
import streamlit as st
from google.oauth2.service_account import Credentials
import datetime

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

SHEET_SCHEMAS = {
    "portfolios_meta": ["tab_name", "label"],
    "portfolio1_positions": ["ticker", "name", "asset_type", "weight", "purchase_date"],
    "portfolio2_positions": ["ticker", "name", "asset_type", "weight", "purchase_date"],
    "watchlist_etfs": ["ticker", "name"],
    "dividends": ["portfolio", "ticker", "ex_date", "pay_date", "amount_per_share", "detected_on"],
    "transactions": ["date", "portfolio", "ticker", "type", "amount_note"],
    "backtest_history": ["date", "portfolio", "index_value"],
    "portfolio_settings": ["portfolio", "rebalance_frequency"],
    "display_order": ["label", "sort_order"],
    "price_cache": ["ticker", "asset_type", "date", "close"],
    # --- tabs added for the CSI 300 benchmark & index valuation features ---
    # NOTE: the tabs below are append-only. Never call write_df() on them.
    "index_price_cache": ["ticker", "date", "close"],
    "pe_cache": ["date", "index_key", "pe"],
    # --- tab for the top-10 constituents feature (monthly snapshots) ---
    "holdings_cache": ["index_key", "date", "code", "en_name", "weight"],
    # --- LLM-generated one-line descriptions for new top-10 companies
    # (Gemini); written once per new company, editable by hand. Read by
    # index_holdings as a fallback when DESCRIPTIONS_RU has no code. ---
    "holdings_descriptions": ["code", "description"],
    # --- daily LLM market review (one row per working day; created
    # automatically on first use; text can be edited by hand) ---
    "market_daily": ["date", "created_at", "summary", "sources"],
    # --- 5-year median P/E values pasted BY HAND from the Wind terminal ---
    # Read by index_valuation (overrides the computed medians); the app never
    # writes rows into this tab.
    "wind_medians": ["key", "median_pe", "note"],
}

TICKER_COLUMNS = {"ticker"}

def _retry_api_call(func, *args, **kwargs):
    """Calls a gspread function and retries up to 4 times with exponential backoff
    if Google Sheets returns an API/Rate Limit error."""
    max_retries = 4
    base_delay = 2
    
    for attempt in range(max_retries):
        try:
            return func(*args, **kwargs)
        except gspread.exceptions.APIError as e:
            if attempt < max_retries - 1:
                sleep_time = base_delay * (2 ** attempt)
                time.sleep(sleep_time)
            else:
                raise
        except Exception:
            raise

@st.cache_resource(show_spinner=False)
def _get_client() -> gspread.Client:
    creds_dict = dict(st.secrets["gcp_service_account"])
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    return gspread.authorize(creds)

@st.cache_resource(show_spinner=False)
def _get_spreadsheet():
    client = _get_client()
    return _retry_api_call(client.open_by_key, st.secrets["google_sheet_id"])

def _get_or_create_worksheet(tab_name: str):
    ss = _get_spreadsheet()
    try:
        return _retry_api_call(ss.worksheet, tab_name)
    except gspread.WorksheetNotFound:
        headers = SHEET_SCHEMAS.get(tab_name, [])
        ws = ss.add_worksheet(title=tab_name, rows=200, cols=max(len(headers), 1))
        if headers:
            ws.append_row(headers)
        return ws

@st.cache_data(ttl=900, show_spinner=False)
def read_df(tab_name: str) -> pd.DataFrame:
    ws = _get_or_create_worksheet(tab_name)
    try:
        records = _retry_api_call(ws.get_all_records)
    except Exception as e:
        st.error(f"Failed to read {tab_name} from Google Sheets after multiple retries. Please wait a minute and refresh.")
        return pd.DataFrame(columns=SHEET_SCHEMAS.get(tab_name, []))
        
    if not records:
        return pd.DataFrame(columns=SHEET_SCHEMAS.get(tab_name, []))
    df = pd.DataFrame(records)
    for col in TICKER_COLUMNS:
        if col in df.columns:
            df[col] = df[col].astype(str).str.strip()
            df[col] = df[col].str.replace(r'[^\d]', '', regex=True)
            df[col] = df[col].apply(lambda x: x.zfill(6) if x.isdigit() else x)
            
    for col in ["index_value", "weight", "close"]:
        if col in df.columns:
            df[col] = df[col].astype(str).str.replace(",", ".", regex=False)
            df[col] = df[col].str.replace(r"[^\d.\-]", "", regex=True)
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df

def write_df(tab_name: str, df: pd.DataFrame) -> None:
    ws = _get_or_create_worksheet(tab_name)
    try:
        _retry_api_call(ws.clear)
    except Exception as e:
        st.error(f"Failed to clear {tab_name} on Google Sheets: {e}")
        raise

    if df.empty:
        headers = SHEET_SCHEMAS.get(tab_name, [])
        if headers:
            _retry_api_call(ws.append_row, headers)
        return

    df = df.copy()
    for col in df.columns:
        if col == "ticker":
            df[col] = df[col].astype(str).str.strip()
        elif col in ["index_value", "weight", "close"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
            df[col] = df[col].apply(lambda x: f"{x:.8f}" if pd.notnull(x) else "")
        elif pd.api.types.is_datetime64_any_dtype(df[col]):
            df[col] = df[col].dt.strftime('%Y-%m-%d')
        elif df[col].dtype == 'object':
            first_valid = df[col].first_valid_index()
            if first_valid is not None:
                sample = df.loc[first_valid, col]
                if isinstance(sample, (pd.Timestamp, datetime.datetime, datetime.date)):
                    df[col] = df[col].apply(lambda x: x.strftime('%Y-%m-%d') if hasattr(x, 'strftime') else str(x))

    df = df.astype(object).where(pd.notnull(df), "")
    rows = df.values.tolist()
    headers = df.columns.values.tolist()
    
    try:
        _retry_api_call(ws.update, [headers] + rows, raw=True)
    except Exception as e:
        st.error(f"Failed to save data to Google Sheets: {e}")
        raise

def append_rows(tab_name: str, rows: list[dict]) -> None:
    if not rows:
        return
    ws = _get_or_create_worksheet(tab_name)
    headers = SHEET_SCHEMAS.get(tab_name) or list(rows[0].keys())
    
    clean_values = []
    for r in rows:
        row_vals = []
        for h in headers:
            val = r.get(h, "")
            if h in ["index_value", "weight", "close"]:
                try:
                    val = f"{float(val):.8f}"
                except (ValueError, TypeError):
                    val = ""
            row_vals.append(val)
        clean_values.append(row_vals)
        
    try:
        _retry_api_call(ws.append_rows, clean_values, value_input_option="RAW")
    except Exception as e:
        st.error(f"Failed to append rows: {e}")
        raise

def clear_caches():
    st.cache_data.clear()

def get_rebalance_frequency(portfolio_label: str) -> str:
    df = read_df("portfolio_settings")
    if df.empty or portfolio_label not in set(df.get("portfolio", [])):
        return "none"
    row = df[df["portfolio"] == portfolio_label].iloc[0]
    return row.get("rebalance_frequency", "none") or "none"

def save_rebalance_frequency(portfolio_label: str, frequency: str) -> None:
    df = read_df("portfolio_settings")
    if df.empty:
        df = pd.DataFrame(columns=["portfolio", "rebalance_frequency"])
    df = df[df["portfolio"] != portfolio_label]
    df = pd.concat([df, pd.DataFrame([{"portfolio": portfolio_label, "rebalance_frequency": frequency}])], ignore_index=True)
    write_df("portfolio_settings", df)
    clear_caches()

def get_portfolios() -> dict[str, str]:
    df = read_df("portfolios_meta")
    if df.empty:
        df = pd.DataFrame([
            {"tab_name": "portfolio1_positions", "label": "Возможности Китая"},
            {"tab_name": "portfolio2_positions", "label": "Возможности Китая. Специальная 2"}
        ])
        write_df("portfolios_meta", df)
        clear_caches()
    return dict(zip(df["tab_name"], df["label"]))

def add_portfolio(label: str) -> str:
    df = read_df("portfolios_meta")
    existing_nums = [int(t.replace("portfolio", "").replace("_positions", "")) for t in df["tab_name"] if t.startswith("portfolio") and t.endswith("_positions")]
    next_num = max(existing_nums) + 1 if existing_nums else 1
    tab_name = f"portfolio{next_num}_positions"
    new_row = pd.DataFrame([{"tab_name": tab_name, "label": label}])
    df = pd.concat([df, new_row], ignore_index=True)
    write_df("portfolios_meta", df)
    _get_or_create_worksheet(tab_name)
    clear_caches()
    return tab_name

def delete_portfolio(tab_name: str, label: str) -> None:
    df = read_df("portfolios_meta")
    df = df[df["tab_name"] != tab_name]
    write_df("portfolios_meta", df)
    try:
        ss = _get_spreadsheet()
        ws = ss.worksheet(tab_name)
        ss.del_worksheet(ws)
    except Exception:
        pass
    bt = read_df("backtest_history")
    if not bt.empty:
        bt = bt[bt["portfolio"] != label]
        write_df("backtest_history", bt)
    settings = read_df("portfolio_settings")
    if not settings.empty:
        settings = settings[settings["portfolio"] != label]
        write_df("portfolio_settings", settings)
    clear_caches()

def _tab_exists(tab_name: str) -> bool:
    """True if a worksheet with this name already exists in the spreadsheet
    (never creates it - unlike _get_or_create_worksheet)."""
    try:
        ss = _get_spreadsheet()
        _retry_api_call(ss.worksheet, tab_name)
        return True
    except gspread.WorksheetNotFound:
        return False
    except Exception:
        return False

def rename_portfolio(tab_name: str, old_label: str, new_label: str) -> None:
    """Renames a portfolio's display label.

    The internal positions tab (portfolioN_positions) is keyed by tab_name,
    NOT by label, so positions, weights and purchase dates are never touched.
    Only the tabs that reference portfolios BY LABEL are updated:
    portfolios_meta, backtest_history, portfolio_settings, display_order,
    dividends, transactions. Tabs that don't exist yet are skipped, so no
    empty tabs get created as a side effect of renaming.
    """
    new_label = str(new_label).strip()
    if not new_label:
        raise ValueError("New name cannot be empty.")
    if new_label == old_label:
        return  # nothing to do

    meta = read_df("portfolios_meta")
    if meta.empty:
        raise ValueError("No portfolios are configured.")
    if new_label in set(meta["label"]):
        raise ValueError(f"A portfolio named '{new_label}' already exists.")

    meta.loc[meta["tab_name"] == tab_name, "label"] = new_label
    write_df("portfolios_meta", meta)

    for tab, col in (
        ("backtest_history", "portfolio"),
        ("portfolio_settings", "portfolio"),
        ("display_order", "label"),
        ("dividends", "portfolio"),
        ("transactions", "portfolio"),
    ):
        if not _tab_exists(tab):
            continue
        df = read_df(tab)
        if df.empty or col not in df.columns:
            continue
        mask = df[col] == old_label
        if not mask.any():
            continue
        df.loc[mask, col] = new_label
        write_df(tab, df)

    clear_caches()

def get_display_order() -> dict[str, int]:
    df = read_df("display_order")
    if df.empty:
        return {}
    df["sort_order"] = pd.to_numeric(df["sort_order"], errors="coerce").fillna(9999).astype(int)
    return dict(zip(df["label"], df["sort_order"]))

def save_display_order(labels: list[str]) -> None:
    df = pd.DataFrame({"label": labels, "sort_order": range(1, len(labels) + 1)})
    write_df("display_order", df)
    clear_caches()
