"""
Consensus earnings-growth forecasts and PEG for the P/E table (extra columns).

WHAT IS COMPUTED
- g (the growth column) = expected CAGR of the AGGREGATE net profit of the
  index over the two years after its last reported fiscal year, built
  bottom-up from per-stock analyst consensus:
      g = ( sum(NP_i, E[cy+2]) / sum(NP_i, A[cy]) ) ** 0.5 - 1
  The one-year figure (E[cy+1]/A[cy]-1) is also computed and cached, but the
  table shows the 2-year CAGR: in December the "+1 year" consensus is nearly
  stale (the year is almost over), while the CAGR stays genuinely forward
  looking, and it smooths the single-year trough/rebound noise.
- PEG = P/E (TTM, the table's own column) / (g in percent), shown only when
  0 < g <= PEG_GROWTH_MAX: for negative growth PEG is undefined, and above
  ~100%/y the ratio is dominated by trough-base rebound effects and stops
  being comparable across rows.

SOURCES (all free, all verified live)
- A-share indices (csindex and cnindex rows + the CSI/CNI parts of the
  composite): full constituent lists from the OFFICIAL files the top-10
  table already uses - csindex month-end closeweight XLS and the cnindex
  sample-detail history XLSX (latest date only). Consensus EPS (last actual
  year + 3 forecast years + analyst counts) comes from Eastmoney's research
  consensus dataset RPT_WEB_RESPREDICT - the exact dataset behind
  data.eastmoney.com/report/profitforecast (~2.7k stocks, 6 pages of 500,
  EPS only). Total shares per stock = Tencent gtimg total market cap /
  price (one batched pass over the covered codes), so
  NP_i = EPS_i x shares_i; the aggregate ratio is what matters, share-count
  drift between years cancels out per stock.
- Hong Kong rows: full holdings of the tracker ETFs (the same lists their
  P/E uses) -> per-stock consensus from ET Net (etnet.com.hk 盈利预测, the
  source akshare wraps as stock_hk_profit_forecast_et): latest ACTUAL fiscal
  year profit + up to 3 forecast years, in the reporting currency (HKD/CNY/
  USD). Profits are converted to HKD with fixed rates and aligned to
  calendar years via the fiscal-year end month (FY ending Jul-Dec -> that
  calendar year, Jan-Jun -> the previous one, e.g. Alibaba's 03/2026 FY is
  treated as CY2025). Coverage is measured as the covered stocks' share of
  the ETF holdings' total TTM earnings (Tencent gtimg, the same quotes the
  P/E of these rows is built from).
- Composite row: each part's g -> forward P/E per part (PE_TTM / (1+g)) ->
  blended with the SAME weights and portfolio formula as its P/E
  (PE_fwd = 1 / sum(w_i / PE_fwd_i)) -> g_blend = PE_TTM_blend / PE_fwd_blend - 1.
- Manual overrides: a `growth_pct` column in the existing `wind_medians`
  tab (row key 'semi' / 'new_energy', index code '980017' or ETF code
  '159545'; Russian decimal commas accepted) beats every automatic source.
  Coverage does not apply to overrides.

Danjuan's published index PEG (danjuanfunds.com index valuation) was checked
too: it only covers 2 of this table's 13 rows (CSI 300, CSI 1000), so it is
not used - the bottom-up consensus above reproduces the same order of
magnitude for CSI 300 (~10-12%/y vs Danjuan's implied ~13%) while covering
every row.

SNAPSHOTS
Like the P/E itself, every computed value is appended (append-only, dedup
by day) to the `pe_cache` tab under the suffixed keys "<key>__growth"
(2-year CAGR), "<key>__growth1" (one-year) and "<key>__growthcov" (coverage
%); the next visitors of the day are served from the cache, so the ~60 s of
live requests normally run once per day after the 17:30 close refresh.
"""
from __future__ import annotations

import io
import re
import time
from datetime import datetime
from typing import Optional

import pandas as pd
import requests
import streamlit as st

from utils import sheets_db, data_fetch
from utils.index_valuation import (
    INDEX_PE_CONFIG,
    NEW_ENERGY_PARTS,
    NEW_ENERGY_LABEL,
    UA,
    WIND_MEDIAN_TAB,
    PE_TTM_FIELD_HK,
    _get,
    _after_close,
    _cnindex_pe,
    _csindex_pe,
    _composite_new_energy_pe,
    _gtimg_quotes,
    _hk_etf_constituents,
    _new_energy_weights,
    _read_pe_cache_cached,
)

# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #
GROWTH_SUFFIX = "__growth"        # pe_cache key: 2-year CAGR, percent
GROWTH1_SUFFIX = "__growth1"      # pe_cache key: one-year growth, percent
GROWTH_COV_SUFFIX = "__growthcov"  # pe_cache key: coverage, % of weight
GROWTH_MIN_COVERAGE = 30.0        # below this the row shows "-" (not representative)
PEG_GROWTH_MAX = 100.0            # PEG hidden when g > this (trough-rebound noise)
ETNET_PAUSE = 0.2                 # polite pacing between ET Net requests
ETNET_MAX_STOCKS = 120            # hard cap per ETF (full lists are ~50-90)
FX_TO_HKD = {"HKD": 1.0, "CNY": 1.087, "USD": 7.8}  # fixed, good enough for ratios


def _symlimit(code: str) -> str:
    """gtimg symbol for a 6-digit A-share code."""
    if code[0] in ("6", "9", "5"):
        return "sh" + code
    if code[0] in ("4", "8"):
        return "bj" + code
    return "sz" + code


def _norm_a_code(v) -> str:
    """'600519' / 600519 / '600519.SH' -> '600519'."""
    return str(v).split(".")[0].split(" ")[0].strip().zfill(6)


# --------------------------------------------------------------------------- #
# Eastmoney research consensus (bulk, all A-shares with analyst coverage)
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=21600, show_spinner=False)
def _respredict_all() -> pd.DataFrame:
    """DataFrame[SECURITY_CODE, EPS1..EPS4, YEAR1..YEAR4, RATING_ORG_NUM]
    for every stock with a published consensus (~2.7k). EPS1 is the LAST
    ACTUAL fiscal year, EPS2..EPS4 the next three consensus forecasts.
    Empty frame on failure (rows show '-')."""
    rows, page = [], 1
    try:
        while page <= 10:
            j = requests.get(
                "https://datacenter-web.eastmoney.com/api/data/v1/get",
                params={"reportName": "RPT_WEB_RESPREDICT",
                        "columns": "WEB_RESPREDICT",
                        "pageNumber": page, "pageSize": 500,
                        "sortTypes": "-1", "sortColumns": "RATING_ORG_NUM",
                        "source": "WEB", "client": "WEB"},
                headers={**UA,
                         "Referer": "https://data.eastmoney.com/report/profitforecast"},
                timeout=30,
            ).json()
            res = j.get("result") or {}
            data = res.get("data") or []
            if not data:
                break
            rows.extend(data)
            if page >= int(res.get("pages", 1) or 1):
                break
            page += 1
            time.sleep(0.3)
    except Exception:
        return pd.DataFrame()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).drop_duplicates(subset=["SECURITY_CODE"], keep="first")
    df["code"] = df["SECURITY_CODE"].astype(str).map(_norm_a_code)
    for c in ("EPS1", "EPS2", "EPS3", "EPS4"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


# --------------------------------------------------------------------------- #
# Total shares via Tencent gtimg (total mcap / price), batched with retries
# --------------------------------------------------------------------------- #
def _gtimg_shares(codes: list[str]) -> dict[str, float]:
    """{code: total shares} for the A-share codes that have a consensus.
    Shares = gtimg total market cap / price (units cancel in the growth
    ratio; only the per-stock relative weight matters)."""
    if not codes:
        return {}
    uniq = sorted(set(codes))
    out: dict[str, float] = {}
    chunk = 40
    for i in range(0, len(uniq), chunk):
        batch = [_symlimit(c) for c in uniq[i:i + chunk]]
        for attempt in range(3):
            got: dict[str, float] = {}
            try:
                r = requests.get("https://qt.gtimg.cn/q=" + ",".join(batch),
                                 timeout=15, headers=UA)
                r.encoding = "gbk"
                for line in r.text.strip().split(";"):
                    line = line.strip()
                    if "=" not in line or "~" not in line:
                        continue
                    sym = line.split("=")[0].replace("v_", "")
                    parts = line.split("=")[1].strip('"').split("~")
                    if len(parts) <= 45:
                        continue
                    try:
                        price = float(parts[3]) if parts[3] else None
                        mcap = float(parts[45]) if parts[45] else None
                    except ValueError:
                        continue
                    if price and mcap and price > 0 and mcap > 0:
                        code = sym[2:]
                        got[code] = mcap / price
            except Exception:
                pass
            out.update(got)
            if len(got) == len(batch):
                break
            time.sleep(1 + attempt)
        time.sleep(0.15)
    return out


# --------------------------------------------------------------------------- #
# Full constituent lists (the same official files the top-10 table uses)
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=21600, show_spinner=False)
def _csindex_members(code: str) -> pd.DataFrame:
    """All members of a CSI index with weights from the official month-end
    closeweight file. DataFrame[code, weight] (weight sums to ~100)."""
    try:
        r = _get("https://oss-ch.csindex.com.cn/static/html/csindex/public/"
                 f"uploads/file/autofile/closeweight/{code}closeweight.xls")
        if r is None:
            return pd.DataFrame()
        df = pd.read_excel(io.BytesIO(r.content))
        if len(df.columns) != 10:
            return pd.DataFrame()
        df = df.iloc[:, [4, 9]]
        df.columns = ["code", "weight"]
        df["code"] = df["code"].map(_norm_a_code)
        df["weight"] = pd.to_numeric(df["weight"], errors="coerce")
        df = df.dropna(subset=["weight"])
        df = df.drop_duplicates(subset=["code"], keep="first")
        return df.reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=21600, show_spinner=False)
def _cnindex_members(code: str) -> pd.DataFrame:
    """All members of a CNI index with weights from the official sample
    file (latest date). DataFrame[code, weight]."""
    try:
        # NB: index_valuation._get has no params kwarg - the query string
        # goes inline (index_holdings._fetch_cnindex does the same request)
        r = _get("https://www.cnindex.com.cn/sample-detail/download-history"
                 f"?indexcode={code}")
        if r is None:
            return pd.DataFrame()
        df = pd.read_excel(io.BytesIO(r.content))
        wcol = [c for c in df.columns if "权重" in str(c)]
        ccol = [c for c in df.columns if "样本代码" in str(c)]
        dcol = [c for c in df.columns if "日期" in str(c)]
        if not (wcol and ccol and dcol):
            return pd.DataFrame()
        df["_date"] = df[dcol[0]].map(lambda v: str(v).split(" ")[0]
                                      .replace("-", "")[:8])
        latest = df["_date"].max()
        df = df[df["_date"] == latest].copy()
        df["code"] = df[ccol[0]].map(_norm_a_code)
        df["weight"] = pd.to_numeric(df[wcol[0]], errors="coerce")
        df = df.dropna(subset=["weight"])
        df = df.drop_duplicates(subset=["code"], keep="first")
        return df[["code", "weight"]].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


# --------------------------------------------------------------------------- #
# A-share aggregation: NP_i = EPS_i x shares_i, growth of the aggregate
# --------------------------------------------------------------------------- #
def _a_share_growth(members: pd.DataFrame, cons: pd.DataFrame,
                    shares: dict[str, float]) -> tuple[Optional[float],
                                                       Optional[float],
                                                       float]:
    """(g1, g2_cagr, coverage_pct) for an A-share index.
    members: DataFrame[code, weight]; cons: the consensus frame;
    shares: {code: shares} for covered codes."""
    if members.empty or cons.empty:
        return None, None, 0.0
    m = members.merge(cons[["code", "EPS1", "EPS2", "EPS3"]],
                      on="code", how="left")
    m["shares"] = m["code"].map(shares)
    tot_w = float(m["weight"].sum())
    cov = m.dropna(subset=["EPS1", "EPS2", "shares"])
    if cov.empty or tot_w <= 0:
        return None, None, 0.0
    cov = cov.copy()
    base = float((cov["EPS1"] * cov["shares"]).sum())
    e1 = float((cov["EPS2"] * cov["shares"]).sum())
    cov2 = cov.dropna(subset=["EPS3"])
    e2 = float((cov2["EPS3"] * cov2["shares"]).sum()) if not cov2.empty else None
    cov_pct = float(cov["weight"].sum()) / tot_w * 100.0
    if base <= 0 or e1 <= 0:
        return None, None, cov_pct
    g1 = e1 / base - 1.0
    g2 = (e2 / base) ** 0.5 - 1.0 if (e2 and e2 > 0) else None
    return g1, g2, cov_pct


# --------------------------------------------------------------------------- #
# ET Net (HK): actual FY profit + up to 3 forecast years per stock
# --------------------------------------------------------------------------- #
def _etnet_forecast(code5: str) -> Optional[dict]:
    """One ET Net request. Returns
    {'cur', 'cy_act', 'np_act', 'fc': {calendar_year: np}}
    or None. Currency in {HKD, CNY, USD}; calendar alignment via the FY end
    month (Jul-Dec -> that year, Jan-Jun -> previous year)."""
    url = "https://www.etnet.com.hk/www/sc/stocks/realtime/quote_profit.php"
    for attempt in range(2):
        try:
            r = requests.get(url, params={"code": str(int(code5))},
                             headers=UA, timeout=15)
            r.encoding = "utf-8"
            tables = pd.read_html(io.StringIO(r.text))
            break
        except Exception:
            time.sleep(1 + attempt)
    else:
        return None

    full_text = " ".join(t.to_string(index=False) for t in tables)
    cur = "HKD"
    for c, mark in (("CNY", "人民币"), ("USD", "美元")):
        if mark in full_text:
            cur = c
            break

    out: dict = {"cur": cur, "cy_act": None, "np_act": None, "fc": {}}

    # --- actual fiscal year (table with 财政年度 12/2025 / 集团纯利 ...) ---
    fy_month = None
    for t in tables:
        txt = t.to_string(index=False)
        m = re.search(r"(\d{2})/(\d{4}).{0,120}?集团纯利\s+(-?[\d,\.]+)", txt, re.S)
        if m:
            fy_month = int(m.group(1))
            year = int(m.group(2))
            try:
                out["np_act"] = float(m.group(3).replace(",", ""))
            except ValueError:
                continue
            out["cy_act"] = year if fy_month >= 7 else year - 1
            break

    # --- consensus forecast years ---
    # Three tables on the page start with 财政年度: the actual-FY summary
    # (one non-year data row), the CONSENSUS table (one row per year, 3
    # years) and the per-broker table (many rows, years repeat). Only the
    # consensus table has >=2 distinct 4-digit years.
    for t in tables:
        if t.shape[0] < 3 or t.shape[1] < 2:
            continue
        if str(t.iloc[0, 0]).strip() != "财政年度":
            continue
        year_rows = [str(t.iloc[i, 0]).strip() for i in range(1, len(t))
                     if re.fullmatch(r"\d{4}", str(t.iloc[i, 0]).strip())]
        if len(year_rows) < 2 or len(set(year_rows)) != len(year_rows):
            continue
        for i in range(1, len(t)):
            yr = str(t.iloc[i, 0]).strip()
            if not re.fullmatch(r"\d{4}", yr):
                continue
            try:
                np_ = float(str(t.iloc[i, 1]).replace(",", ""))
            except (ValueError, IndexError):
                continue
            cy = int(yr) if (fy_month or 12) >= 7 else int(yr) - 1
            out["fc"][cy] = np_
        break

    if out["cy_act"] is None or not out["fc"]:
        return None
    return out


def _hk_growth(etf: str) -> tuple[Optional[float], Optional[float], float]:
    """(g1, g2_cagr, coverage_pct) for a HK row, built from the tracker
    ETF's full holdings: ET Net consensus per stock (profits -> HKD,
    calendar-aligned) + gtimg TTM earnings for the coverage measure."""
    codes: list[str] = []
    try:
        codes = _hk_etf_constituents(etf) or []
    except Exception:
        codes = []
    codes = codes[:ETNET_MAX_STOCKS]
    if not codes:
        return None, None, 0.0

    # TTM earnings per stock (HKD) for the coverage measure
    quotes = _gtimg_quotes(["hk" + c for c in codes], PE_TTM_FIELD_HK)
    earn: dict[str, float] = {}
    for sym, q in quotes.items():
        if q.get("mcap") and q.get("pe_ttm") and q["pe_ttm"] != 0:
            e = q["mcap"] / q["pe_ttm"]
            if e > 0:
                earn[sym[2:]] = e
    tot_earn = sum(earn.values())

    base = 0.0
    fc_sums: dict[int, float] = {}
    cov_earn = 0.0
    cy_acts: list[int] = []
    for c in codes:
        d = _etnet_forecast(c)
        time.sleep(ETNET_PAUSE)
        if not d or d["np_act"] is None:
            continue
        fx = FX_TO_HKD.get(d["cur"], 1.0)
        base += d["np_act"] * fx
        cov_earn += earn.get(c, 0.0)
        cy_acts.append(d["cy_act"])
        for cy, np_ in d["fc"].items():
            fc_sums[cy] = fc_sums.get(cy, 0.0) + np_ * fx

    if base <= 0 or not fc_sums or not cy_acts:
        return None, None, 0.0
    # anchor year: the most common actual calendar year among the covered
    # stocks (a laggard reporter must not shift the whole aggregate)
    base_cy = pd.Series(cy_acts).mode().iloc[0]
    g1 = (fc_sums[base_cy + 1] / base - 1.0) if fc_sums.get(base_cy + 1) else None
    g2 = None
    if fc_sums.get(base_cy + 2):
        ratio = fc_sums[base_cy + 2] / base
        if ratio > 0:
            g2 = ratio ** 0.5 - 1.0
    cov_pct = (cov_earn / tot_earn * 100.0) if tot_earn > 0 else 0.0
    return g1, g2, cov_pct


# --------------------------------------------------------------------------- #
# Manual overrides: growth_pct column of the wind_medians tab
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=1800, show_spinner=False)
def _wind_growth_overrides() -> dict[str, float]:
    """{key_or_code: growth_pct} from the `wind_medians` tab (the same tab
    the P/E medians use; the growth_pct column is optional). Row key
    ('semi', 'new_energy'), index code ('980017') or ETF code ('159545')
    all work; values are percents (13.2 or '13,2')."""
    out: dict[str, float] = {}
    try:
        df = sheets_db.read_df(WIND_MEDIAN_TAB)
    except Exception:
        return out
    if df is None or df.empty or "key" not in df.columns:
        return out
    if "growth_pct" not in df.columns:
        return out
    for _, row in df.iterrows():
        try:
            key = str(row.get("key", "")).strip()
            raw = str(row.get("growth_pct", "")).strip().replace(",", ".")
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if key and val > -100:
            out[key] = val
    return out


# --------------------------------------------------------------------------- #
# Composite row: forward-P/E blend of its three parts
# --------------------------------------------------------------------------- #
def _composite_growth(cons: pd.DataFrame,
                      shares: dict[str, float]
                      ) -> tuple[Optional[float], Optional[float], float]:
    """g of the composite via its parts: two-year forward P/E per part
    (PE_TTM / (1+g2)^2), blended with the same weights/formula as its P/E,
    then g_blend = sqrt(PE_TTM_blend / PE_fwd_blend) - 1."""
    weights = _new_energy_weights() or [1.0 / 3.0] * len(NEW_ENERGY_PARTS)
    pe_blend = _composite_new_energy_pe()
    if not pe_blend or pe_blend <= 0:
        return None, None, 0.0
    inv_sum = 0.0
    covs = []
    for part, w in zip(NEW_ENERGY_PARTS, weights):
        pe = None
        try:
            if part["source"] == "csindex":
                pe = _csindex_pe(part["code"])
            elif part["source"] == "cnindex":
                pe = _cnindex_pe(part["code"])
        except Exception:
            pe = None
        if not pe or pe <= 0:
            return None, None, 0.0
        members = (_csindex_members(part["code"]) if part["source"] == "csindex"
                   else _cnindex_members(part["code"]))
        g1, g2, cov = _a_share_growth(members, cons, shares)
        covs.append(cov)
        # the table shows the 2-year CAGR, so build a TWO-year forward P/E:
        # (1+g2)^2 = E[t+2]/E[t]; without a 2-year consensus the composite
        # stays "-" rather than mixing spans
        if g2 is None or g2 <= -1:
            return None, None, min(covs) if covs else 0.0
        pe_fwd2y = pe / (1.0 + g2) ** 2
        if pe_fwd2y <= 0:
            return None, None, min(covs) if covs else 0.0
        inv_sum += w / pe_fwd2y
    if inv_sum <= 0:
        return None, None, min(covs) if covs else 0.0
    pe_fwd_blend = 1.0 / inv_sum
    # blend spans two years as well -> CAGR = sqrt of the cumulative change
    g_blend = (pe_blend / pe_fwd_blend) ** 0.5 - 1.0
    return g_blend, g_blend, (min(covs) if covs else 0.0)


# --------------------------------------------------------------------------- #
# pe_cache snapshot (append-only, dedup by day) - same pattern as the P/E
# --------------------------------------------------------------------------- #
def _read_growth_cache(cache_df: pd.DataFrame, target_date: str
                       ) -> dict[str, dict]:
    """{'<key>': {'cagr': x, 'g1': y, 'cov': z}} for rows already stored
    for target_date under the __growth suffixed keys."""
    out: dict[str, dict] = {}
    try:
        if cache_df.empty or "date" not in cache_df.columns:
            return out
        cached = cache_df[cache_df["date"].astype(str).str.strip() == target_date]
        for _, r in cached.iterrows():
            k = str(r["index_key"]).strip()
            try:
                v = float(r["pe"])
            except (ValueError, TypeError):
                continue
            if k.endswith(GROWTH_SUFFIX):
                out.setdefault(k[:-len(GROWTH_SUFFIX)], {})["cagr"] = v
            elif k.endswith(GROWTH1_SUFFIX):
                out.setdefault(k[:-len(GROWTH1_SUFFIX)], {})["g1"] = v
            elif k.endswith(GROWTH_COV_SUFFIX):
                out.setdefault(k[:-len(GROWTH_COV_SUFFIX)], {})["cov"] = v
    except Exception:
        return out
    return out


def _append_growth_snapshot(target_date: str,
                            rows_by_key: dict[str, dict]) -> None:
    """Append today's growth values to `pe_cache` (append-only, dedup)."""
    try:
        cached = sheets_db.read_df("pe_cache")
        existing: set = set()
        if not cached.empty:
            existing = set(zip(cached["date"].astype(str).str.strip(),
                               cached["index_key"].astype(str).str.strip()))
        rows = []
        for cfg in INDEX_PE_CONFIG:
            d = rows_by_key.get(cfg["key"]) or {}
            for suffix, field in ((GROWTH_SUFFIX, "cagr"),
                                  (GROWTH1_SUFFIX, "g1"),
                                  (GROWTH_COV_SUFFIX, "cov")):
                v = d.get(field)
                if v is not None and (target_date, cfg["key"] + suffix) not in existing:
                    rows.append({"date": target_date,
                                 "index_key": cfg["key"] + suffix,
                                 "pe": f"{float(v):.4f}"})
        if rows:
            sheets_db.append_rows("pe_cache", rows)
            _read_pe_cache_cached.clear()
    except Exception:
        pass  # best-effort snapshot, never break the dashboard


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=3600, show_spinner=False)
def get_growth_table() -> pd.DataFrame:
    """
    DataFrame[index_key, label, growth_cagr, growth_1y, coverage]:
    bottom-up consensus expected net-profit growth for every row of the P/E
    table. growth_cagr is the 2-year CAGR in PERCENT (11.8 = +11.8%/y),
    growth_1y the one-year figure, coverage the % of index weight (A-share
    rows) or of holdings' TTM earnings (HK rows) the consensus covers.
    None -> the UI shows '-'. Wind overrides (growth_pct of wind_medians)
    beat everything; a cached pe_cache snapshot for the last completed
    trading day is served when present, and a fresh one is appended after
    the close so the slow part runs once per day.
    """
    try:
        target = data_fetch._get_last_trading_day()
    except Exception:
        target = None
    if not target:
        target = datetime.now().strftime("%Y-%m-%d")

    cache_df = _read_pe_cache_cached()
    try:
        cached = _read_growth_cache(cache_df, target) if target else {}
    except Exception:
        cached = {}

    # --- shared A-share inputs (one pass for all rows) ---
    cons = _respredict_all()
    shares: dict[str, float] = {}
    if not cons.empty:
        a_share_codes: list[str] = []
        for cfg in INDEX_PE_CONFIG:
            if cfg.get("source") == "csindex":
                a_share_codes += _csindex_members(cfg["code"])["code"].tolist()
            elif cfg.get("source") == "cnindex":
                a_share_codes += _cnindex_members(cfg["code"])["code"].tolist()
        for part in NEW_ENERGY_PARTS:
            if part["source"] == "csindex":
                a_share_codes += _csindex_members(part["code"])["code"].tolist()
            elif part["source"] == "cnindex":
                a_share_codes += _cnindex_members(part["code"])["code"].tolist()
        covered = [c for c in set(a_share_codes)
                   if c in set(cons["code"])]
        try:
            shares = _gtimg_shares(covered)
        except Exception:
            shares = {}

    wind = _wind_growth_overrides()

    rows_by_key: dict[str, dict] = {}
    for cfg in INDEX_PE_CONFIG:
        key = cfg["key"]
        if key in cached and cached[key].get("cagr") is not None:
            rows_by_key[key] = cached[key]
            continue
        g1 = g2 = None
        cov = 0.0
        try:
            src = cfg.get("source")
            if src in ("csindex", "cnindex"):
                members = (_csindex_members(cfg["code"]) if src == "csindex"
                           else _cnindex_members(cfg["code"]))
                g1, g2, cov = _a_share_growth(members, cons, shares)
            elif src in ("hk_etf", "danjuan"):
                etf = cfg.get("etf") or cfg.get("etf_fallback")
                if etf:
                    g1, g2, cov = _hk_growth(etf)
            elif src == "composite":
                g1, g2, cov = _composite_growth(cons, shares)
        except Exception:
            g1 = g2 = None
            cov = 0.0
        # sources return fractions; the table/cache/PEG work in percent
        if g1 is not None:
            g1 = g1 * 100.0
        if g2 is not None:
            g2 = g2 * 100.0
        rows_by_key[key] = {"cagr": g2, "g1": g1, "cov": cov}

    # --- wind overrides beat everything ---
    for cfg in INDEX_PE_CONFIG:
        key = cfg["key"]
        code = str(cfg.get("code") or "")
        etf = str(cfg.get("etf") or cfg.get("etf_fallback") or "")
        val = wind.get(key)
        if val is None and code and code in wind:
            val = wind[code]
        if val is None and etf and etf in wind:
            val = wind[etf]
        if val is not None:
            rows_by_key[key] = {"cagr": val, "g1": val, "cov": 100.0}

    # --- coverage gate: below GROWTH_MIN_COVERAGE the row shows '-' ---
    for cfg in INDEX_PE_CONFIG:
        d = rows_by_key.get(cfg["key"]) or {}
        cov = d.get("cov") or 0.0
        if cov < GROWTH_MIN_COVERAGE:
            rows_by_key[cfg["key"]] = {"cagr": None, "g1": None, "cov": cov}

    if _after_close() and target:
        _append_growth_snapshot(target, rows_by_key)

    rows = []
    for cfg in INDEX_PE_CONFIG:
        d = rows_by_key.get(cfg["key"]) or {}
        cagr = d.get("cagr")
        if cagr is None:
            # rare: no 2-year consensus available -> show the 1-year figure
            cagr = d.get("g1")
        rows.append({"index_key": cfg["key"], "label": cfg["label"],
                     "growth_cagr": cagr,
                     "growth_1y": d.get("g1"),
                     "coverage": d.get("cov")})
    return pd.DataFrame(rows, columns=["index_key", "label", "growth_cagr",
                                       "growth_1y", "coverage"])


def peg_from(pe: Optional[float], growth_pct: Optional[float]) -> Optional[float]:
    """PEG = P/E (TTM) / growth(%). None when either input is missing, the
    growth is not positive, or it exceeds PEG_GROWTH_MAX (above that the
    trough-rebound effect makes the ratio incomparable)."""
    if pe is None or growth_pct is None:
        return None
    if not (0.0 < growth_pct <= PEG_GROWTH_MAX):
        return None
    if pe <= 0:
        return None
    return pe / growth_pct
