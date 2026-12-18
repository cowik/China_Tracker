"""
Consensus earnings-growth forecasts and PEG for the P/E table (extra columns).

WHAT IS COMPUTED
- The table's growth columns are YEAR-SPECIFIC: the expected growth of the
  AGGREGATE net profit of the index in EACH of its consensus forecast
  years (2026, 2027 and 2028 when the last actual year is 2025), built
  bottom-up from per-stock analyst consensus:
      g_y1 = E[cy+1]/A[cy] - 1,  g_y2 = sum(E[cy+2])/sum(E[cy+1]) - 1,
      g_y3 = sum(E[cy+3])/sum(E[cy+2]) - 1
  where each ratio sums only over the stocks that have BOTH of its years,
  so it always compares like with like. The 2-year CAGR
  ((E[cy+2]/A[cy])**0.5-1) is also computed and cached (Manage reference).
  Since v18 the THIRD forecast year (2028) is fetched too: Eastmoney
  carries it in the same dataset (YEAR4/EPS4, ~98% of covered stocks) and
  ET Net's consensus table shows three forecast years (Mar-FYE reporters
  like Alibaba are calendar-shifted, FY2029 -> CY2028).
- Calendar years are exact, not assumed: A-shares carry them in the
  Eastmoney dataset (YEAR1..YEAR4), HK stocks get them from the fiscal-year
  end month (FY ending Jul-Dec -> that calendar year, Jan-Jun -> the
  previous one) with the modal actual year as the anchor.
- PEG = P/E (TTM, the table's own column) / (the PEG growth basis, in
  percent). Since v19 the basis is the CAGR of ALL the forecast years the
  table shows - today the THREE years 2026-2028:
  CAGR 2026-2028 = ((1+g_y1)*(1+g_y2)*(1+g_y3))**(1/3)-1, the annualised
  path A[2025] -> E[2028] (the 2026 'rebound year' is part of the span on
  purpose: the user's chosen definition). When some years are missing the
  basis falls back to the CAGR of the LONGEST run of consecutive years
  available (two years -> their CAGR, one year -> that year's growth).
  Shown only when 0 < basis <= PEG_GROWTH_MAX: for negative growth PEG is
  undefined, and above ~100%/y the ratio is dominated by trough-base
  rebound effects and stops being comparable across rows.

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
  Coverage does not apply to overrides. An optional `growth_date` column
  (e.g. 2026-12-17) records when the Wind value was taken; it is shown on
  the Manage page and in the dashboard caption. An override hides the
  cached value for that row completely.

Danjuan's published index PEG (danjuanfunds.com index valuation) was checked
too: it only covers 2 of this table's 13 rows (CSI 300, CSI 1000), so it is
not used - the bottom-up consensus above reproduces the same order of
magnitude for CSI 300 (~10-12%/y vs Danjuan's implied ~13%) while covering
every row.

STATIC CACHE MODEL (v15; year keys since v17; three years in v18; 3-year
CAGR PEG basis in v19)
Growth forecasts drift over weeks, but the live bottom-up computation takes
minutes (the HK rows alone are one HTTP request per stock on ET Net), and it
used to run inside the dashboard render on every cold start / cache expiry -
visitors waited several minutes for the table. Since v15 the growth values
are STATIC and the dashboard never fetches them live:
- get_growth_table() only READS. Wind overrides (wind_medians.growth_pct)
  beat the newest snapshot stored in the `pe_cache` tab under "<key>__growth"
  (2-year CAGR), "<key>__growth1" (first forecast year), "<key>__growthcov"
  (coverage %) and - since v17 - "<key>__growth<YYYY>" (growth of that
  calendar year, e.g. hk_div__growth2027, hk_div__growth2028); the newest
  stored date per key wins, whatever its age. The main page shows the
  NEWEST three year keys found (2026 / 2027 / 2028 today; after the next
  April reporting season the window slides to 2027/2028/2029 by itself);
  the PEG denominator is the CAGR of ALL the shown years (CAGR 2026-2028
  today), falling back to the longest run of consecutive years available
  when some years are missing; a Wind override replaces the PEG
  denominator entirely (the year columns keep their cached values). Rows
  that only have the old v15 keys are approximated from CAGR + first-year
  growth with an assumed year label.
- compute_growth_live() is the slow live path (2-4 min). It is called ONLY
  from the "Пересчитать" button on the Manage page (which appends a fresh
  snapshot to pe_cache; append-only, same-day re-runs append again and the
  newest row wins) or offline from a script.
- The dashboard PEG therefore combines the DAILY P/E (updated as before)
  with the STATIC cached growth basis - exactly the requested behaviour.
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

from utils import sheets_db
from utils.index_valuation import (
    INDEX_PE_CONFIG,
    NEW_ENERGY_PARTS,
    NEW_ENERGY_LABEL,
    UA,
    WIND_MEDIAN_TAB,
    PE_TTM_FIELD_HK,
    BEIJING_TZ,
    _get,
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
N_TABLE_ROWS = len(INDEX_PE_CONFIG)  # rows of the P/E table (for reports)
ETNET_PAUSE = 0.2                 # polite pacing between ET Net requests
ETNET_MAX_STOCKS = 120            # hard cap per ETF (full lists are ~50-90)
FX_TO_HKD = {"HKD": 1.0, "CNY": 1.087, "USD": 7.8}  # fixed, good enough for ratios


def _empty_growth() -> dict:
    """The canonical empty growth row (every growth field None, zero
    coverage). One helper so every code path - A-shares, HK, composite,
    the live pipeline's error/reset branches - returns the same shape:
    {'g1', 'g2y', 'g3y', 'cagr', 'cov', 'y1', 'y2', 'y3'}."""
    return {"g1": None, "g2y": None, "g3y": None, "cagr": None,
            "cov": 0.0, "y1": None, "y2": None, "y3": None}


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
    ACTUAL fiscal year, EPS2..EPS4 the next three consensus forecasts
    (YEAR4/EPS4 is the 2028 column, populated for ~98% of the stocks).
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
    for c in ("YEAR1", "YEAR2", "YEAR3", "YEAR4"):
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
                    shares: dict[str, float]) -> dict:
    """{'g1': growth in y1 (E[cy+1]/A[cy]-1), 'g2y': growth in y2
    (E[cy+2]/E[cy+1]-1, both sums over the SAME stocks), 'g3y': growth in
    y3 (E[cy+3]/E[cy+2]-1, same like-for-like rule over the stocks that
    have BOTH years), 'cagr': 2-year CAGR (actual -> y2), 'cov': coverage
    %, 'y1'/'y2'/'y3': exact calendar years of the three forecast years
    (modal YEAR2/YEAR3/YEAR4 of the covered stocks)} for an A-share index.
    Growth values are FRACTIONS. members: DataFrame[code, weight]; cons:
    the consensus frame; shares: {code: shares}."""
    empty = _empty_growth()
    if members.empty or cons.empty:
        return empty
    m = members.merge(cons[["code", "EPS1", "EPS2", "EPS3", "EPS4",
                            "YEAR2", "YEAR3", "YEAR4"]],
                      on="code", how="left")
    m["shares"] = m["code"].map(shares)
    tot_w = float(m["weight"].sum())
    cov = m.dropna(subset=["EPS1", "EPS2", "shares"])
    if cov.empty or tot_w <= 0:
        return empty
    cov = cov.copy()
    base = float((cov["EPS1"] * cov["shares"]).sum())
    e1 = float((cov["EPS2"] * cov["shares"]).sum())
    cov2 = cov.dropna(subset=["EPS3"])
    e2 = float((cov2["EPS3"] * cov2["shares"]).sum()) if not cov2.empty else None
    cov3 = cov2.dropna(subset=["EPS4"]) if not cov2.empty else cov2
    # exact calendar years: modal among the covered stocks (the dataset is
    # uniform, but one laggard reporter must not shift the whole row)
    y1 = y2 = y3 = None
    if not cov["YEAR2"].dropna().empty:
        y1 = int(pd.Series(cov["YEAR2"].dropna()).mode().iloc[0])
    if not cov2.empty and not cov2["YEAR3"].dropna().empty:
        y2 = int(pd.Series(cov2["YEAR3"].dropna()).mode().iloc[0])
    if not cov3.empty and not cov3["YEAR4"].dropna().empty:
        y3 = int(pd.Series(cov3["YEAR4"].dropna()).mode().iloc[0])
    if y2 is None and y1 is not None:
        y2 = y1 + 1
    if y3 is None and y2 is not None and not cov3.empty:
        y3 = y2 + 1
    cov_pct = float(cov["weight"].sum()) / tot_w * 100.0
    out = dict(empty)
    out["cov"] = cov_pct
    out["y1"], out["y2"], out["y3"] = y1, y2, y3
    if base <= 0 or e1 <= 0:
        return out
    out["g1"] = e1 / base - 1.0
    # second-year growth: like-for-like sums over stocks with BOTH years
    if not cov2.empty:
        e1b = float((cov2["EPS2"] * cov2["shares"]).sum())
        if e2 is not None and e2 > 0 and e1b > 0:
            out["g2y"] = e2 / e1b - 1.0
    # third-year growth: like-for-like sums over stocks with years y2 AND y3
    if not cov3.empty:
        e2b = float((cov3["EPS3"] * cov3["shares"]).sum())
        e3 = float((cov3["EPS4"] * cov3["shares"]).sum())
        if e2b > 0 and e3 > 0:
            out["g3y"] = e3 / e2b - 1.0
    if e2 is not None and e2 > 0:
        out["cagr"] = (e2 / base) ** 0.5 - 1.0
    return out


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


def _hk_growth(etf: str) -> dict:
    """Same shape as _a_share_growth for a HK row, built from the tracker
    ETF's full holdings: ET Net consensus per stock (profits -> HKD,
    calendar-aligned) + gtimg TTM earnings for the coverage measure.
    g2y = E[base_cy+2]/E[base_cy+1]-1 and g3y = E[base_cy+3]/
    E[base_cy+2]-1, each over the stocks that have BOTH of its years
    (ET Net shows three forecast years; Mar-FYE reporters are shifted to
    calendar years, so the third year is CY2028 today)."""
    empty = _empty_growth()
    codes: list[str] = []
    try:
        codes = _hk_etf_constituents(etf) or []
    except Exception:
        codes = []
    codes = codes[:ETNET_MAX_STOCKS]
    if not codes:
        return empty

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
    recs: list[tuple[float, dict[int, float]]] = []   # (np_act_hkd, fc_hkd)
    for c in codes:
        d = _etnet_forecast(c)
        time.sleep(ETNET_PAUSE)
        if not d or d["np_act"] is None:
            continue
        fx = FX_TO_HKD.get(d["cur"], 1.0)
        base += d["np_act"] * fx
        cov_earn += earn.get(c, 0.0)
        cy_acts.append(d["cy_act"])
        fc_hkd = {cy: np_ * fx for cy, np_ in d["fc"].items()}
        recs.append((d["np_act"] * fx, fc_hkd))
        for cy, np_ in fc_hkd.items():
            fc_sums[cy] = fc_sums.get(cy, 0.0) + np_

    if base <= 0 or not fc_sums or not cy_acts:
        return empty
    # anchor year: the most common actual calendar year among the covered
    # stocks (a laggard reporter must not shift the whole aggregate)
    base_cy = int(pd.Series(cy_acts).mode().iloc[0])
    y1, y2, y3 = base_cy + 1, base_cy + 2, base_cy + 3
    out = dict(empty)
    out["y1"], out["y2"], out["y3"] = y1, y2, y3
    out["cov"] = (cov_earn / tot_earn * 100.0) if tot_earn > 0 else 0.0
    if fc_sums.get(y1):
        out["g1"] = fc_sums[y1] / base - 1.0
    if fc_sums.get(y2) and fc_sums[y2] > 0:
        out["cagr"] = (fc_sums[y2] / base) ** 0.5 - 1.0
    # like-for-like second-year growth over stocks with BOTH forecast years
    e1b = sum(fc[y1] for _, fc in recs if y1 in fc and y2 in fc)
    e2b = sum(fc[y2] for _, fc in recs if y1 in fc and y2 in fc)
    if e1b > 0 and e2b > 0:
        out["g2y"] = e2b / e1b - 1.0
    # like-for-like third-year growth over stocks with years y2 AND y3
    e2c = sum(fc[y2] for _, fc in recs if y2 in fc and y3 in fc)
    e3c = sum(fc[y3] for _, fc in recs if y2 in fc and y3 in fc)
    if e2c > 0 and e3c > 0:
        out["g3y"] = e3c / e2c - 1.0
    return out


# --------------------------------------------------------------------------- #
# Manual overrides: growth_pct column of the wind_medians tab
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=1800, show_spinner=False)
def _wind_growth_overrides() -> dict[str, dict]:
    """{key_or_code: {'pct': growth_pct, 'date': 'YYYY-MM-DD' or None}} from
    the `wind_medians` tab (the same tab the P/E medians use; the growth_pct
    and growth_date columns are optional). Row key ('semi', 'new_energy'),
    index code ('980017') or ETF code ('159545') all work; values are
    percents (13.2 or '13,2'), the date is free-form text shown as-is."""
    out: dict[str, dict] = {}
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
        if not key or val <= -100:
            continue
        d = row.get("growth_date", None)
        dtext = str(d).strip() if d is not None else ""
        if dtext.lower() in ("", "nan", "none", "nat"):
            dtext = ""
        out[key] = {"pct": val, "date": dtext or None}
    return out


# --------------------------------------------------------------------------- #
# Composite row: forward-P/E blend of its three parts
# --------------------------------------------------------------------------- #
def _composite_growth(cons: pd.DataFrame,
                      shares: dict[str, float]) -> dict:
    """Year-specific growth of the composite via its parts: per part the
    ONE-, TWO- and THREE-year forward P/E (PE_TTM/(1+g1), PE_TTM/
    ((1+g1)*(1+g2y)) and that divided by (1+g3y) again), each blended
    harmonically with the same weights/formula as its P/E, then the
    blended year growths implied by the blends: g1 = PE_blend/
    PE_fwd1_blend-1, g2y = PE_fwd1_blend/PE_fwd2_blend-1, g3y =
    PE_fwd2_blend/PE_fwd3_blend-1, cagr = sqrt(PE_blend/PE_fwd2_blend)-1.
    A part without a 2-year consensus degrades the whole composite to
    '-'; a part without the third year only drops the composite's g3y
    (its PEG then falls back to the newest single year)."""
    empty = _empty_growth()
    weights = _new_energy_weights() or [1.0 / 3.0] * len(NEW_ENERGY_PARTS)
    pe_blend = _composite_new_energy_pe()
    if not pe_blend or pe_blend <= 0:
        return empty
    inv1 = inv2 = inv3 = 0.0
    covs: list[float] = []
    years_seen: set = set()
    g3y_ok = True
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
            return empty
        members = (_csindex_members(part["code"]) if part["source"] == "csindex"
                   else _cnindex_members(part["code"]))
        d = _a_share_growth(members, cons, shares)
        covs.append(d["cov"])
        for y in (d["y1"], d["y2"], d["y3"]):
            if y is not None:
                years_seen.add(int(y))
        g1, g2y, g3y = d["g1"], d["g2y"], d["g3y"]
        # two-year forward P/E: (1+g1)*(1+g2y) = E[y2]/E[actual]; without a
        # 2-year consensus the composite stays "-" rather than mixing spans
        if g2y is None or g2y <= -1 or g1 is None or g1 <= -1:
            if d["cagr"] is not None and d["cagr"] > -1:
                pe_fwd2y = pe / (1.0 + d["cagr"]) ** 2
            else:
                return empty
        else:
            pe_fwd2y = pe / (1.0 + g1) / (1.0 + g2y)
        if pe_fwd2y <= 0:
            return empty
        inv2 += w / pe_fwd2y
        if g1 is not None and g1 > -1:
            inv1 += w / (pe / (1.0 + g1))
        # three-year forward P/E = two-year / (1+g3y); works in both the
        # chain and the cagr-fallback branch. A part without the third
        # year only drops the composite's g3y, not the whole row.
        if g3y_ok and g3y is not None and g3y > -1:
            pe_fwd3y = pe_fwd2y / (1.0 + g3y)
            if pe_fwd3y <= 0:
                g3y_ok = False
            else:
                inv3 += w / pe_fwd3y
        else:
            g3y_ok = False
    out = dict(empty)
    out["cov"] = min(covs) if covs else 0.0
    if years_seen:
        ys = sorted(years_seen)
        out["y1"] = ys[0]
        out["y2"] = ys[1] if len(ys) > 1 else ys[0] + 1
        if len(ys) >= 3:
            out["y3"] = ys[2]
    if inv2 <= 0:
        return out
    pe_fwd2_blend = 1.0 / inv2
    out["cagr"] = (pe_blend / pe_fwd2_blend) ** 0.5 - 1.0
    if inv1 > 0:
        pe_fwd1_blend = 1.0 / inv1
        out["g1"] = pe_blend / pe_fwd1_blend - 1.0
        out["g2y"] = pe_fwd1_blend / pe_fwd2_blend - 1.0
    if g3y_ok and inv3 > 0:
        pe_fwd3_blend = 1.0 / inv3
        out["g3y"] = pe_fwd2_blend / pe_fwd3_blend - 1.0
    return out


# --------------------------------------------------------------------------- #
# pe_cache snapshot (append-only; the newest row per key wins)
# --------------------------------------------------------------------------- #
def _read_growth_cache(cache_df: pd.DataFrame) -> dict[str, dict]:
    """{'<key>': {'cagr': x, 'g1': y, 'cov': z, 'date': 'YYYY-MM-DD',
    'by_year': {2026: g1_pct, 2027: g2y_pct}}} - the NEWEST stored snapshot
    for every growth key, whatever its date (growth values are static
    between refreshes). '<key>__growth2027' rows land in by_year. When the
    same (date, key) appears more than once (a same-day re-run) the last
    sheet row wins."""
    out: dict[str, dict] = {}
    year_re = re.compile(r"^(.+?)__growth(\d{4})$")
    try:
        if cache_df.empty or "date" not in cache_df.columns:
            return out
        df = cache_df.copy()
        df["_d"] = df["date"].astype(str).str.strip().str.split(" ").str[0]
        # stable sort: sheet order is kept within one date, so iterating in
        # order makes the LAST appended row win; the date sort makes a newer
        # snapshot beat an older one wherever it sits in the sheet
        df = df.sort_values("_d", kind="stable")
        for _, r in df.iterrows():
            k = str(r.get("index_key", "")).strip()
            try:
                v = float(r["pe"])
            except (ValueError, TypeError, KeyError):
                continue
            d = str(r["_d"])
            # year keys first: "<key>__growth2027" -> by_year[2027]
            my = year_re.match(k)
            if my:
                e = out.setdefault(my.group(1), {})
                e.setdefault("by_year", {})[int(my.group(2))] = v
                if d >= e.get("_d", ""):
                    e["_d"] = d
                continue
            for suffix, field in ((GROWTH_SUFFIX, "cagr"),
                                  (GROWTH1_SUFFIX, "g1"),
                                  (GROWTH_COV_SUFFIX, "cov")):
                if not k.endswith(suffix):
                    continue
                e = out.setdefault(k[:-len(suffix)], {})
                e[field] = v
                if d >= e.get("_d", ""):
                    e["_d"] = d
                break
    except Exception:
        return out
    for e in out.values():
        e["date"] = e.pop("_d", None)
    return out


def _append_growth_snapshot(target_date: str,
                            rows_by_key: dict[str, dict],
                            force: bool = False) -> int:
    """Append growth values to `pe_cache` (append-only); returns the number
    of rows appended. Without force a (date, key) pair is written only
    once; with force=True (the Manage re-run) rows are appended again and
    _read_growth_cache's last-row-wins makes the newest values win. Writes
    the classic keys (__growth, __growth1, __growthcov) AND the year keys
    (<key>__growth2026 / <key>__growth2027 / <key>__growth2028) so both
    the old and the new readers work.

    A FAILED WRITE IS NO LONGER SILENT (v19): it raises RuntimeError so the
    Manage button can show it - a silent no-op here used to look exactly
    like a successful refresh ("nothing appeared after the click"). Only
    the read of the existing cache stays best-effort: duplicates are
    harmless because the newest appended row wins anyway."""
    existing: set = set()
    try:
        cached = sheets_db.read_df("pe_cache")
        if not cached.empty:
            existing = set(zip(cached["date"].astype(str).str.strip(),
                               cached["index_key"].astype(str).str.strip()))
    except Exception:
        existing = set()
    rows = []
    for cfg in INDEX_PE_CONFIG:
        d = rows_by_key.get(cfg["key"]) or {}
        wanted = [(GROWTH_SUFFIX, "cagr"),
                  (GROWTH1_SUFFIX, "g1"),
                  (GROWTH_COV_SUFFIX, "cov")]
        # year keys: <key>__growth<y1> = first-year growth,
        # <key>__growth<y2> = second-year, <key>__growth<y3> =
        # third-year (2028) growth
        if d.get("y1") and d.get("g1") is not None:
            wanted.append((f"__growth{int(d['y1'])}", "g1"))
        if d.get("y2") and d.get("g2y") is not None:
            wanted.append((f"__growth{int(d['y2'])}", "g2y"))
        if d.get("y3") and d.get("g3y") is not None:
            wanted.append((f"__growth{int(d['y3'])}", "g3y"))
        for suffix, field in wanted:
            v = d.get(field)
            if v is None:
                continue
            k = cfg["key"] + suffix
            if force or (target_date, k) not in existing:
                rows.append({"date": target_date,
                             "index_key": k,
                             "pe": f"{float(v):.4f}"})
    if not rows:
        return 0
    try:
        sheets_db.append_rows("pe_cache", rows)
    except Exception as e:
        raise RuntimeError(
            f"Не удалось записать прогнозы в Google-таблицу (вкладка "
            f"pe_cache): {e}") from e
    try:
        _read_pe_cache_cached.clear()
    except Exception:
        pass
    return len(rows)


# --------------------------------------------------------------------------- #
# Live computation - SLOW (2-4 min), Manage page / offline scripts only,
# never the dashboard render
# --------------------------------------------------------------------------- #
def compute_growth_live(issues: Optional[list] = None) -> dict[str, dict]:
    """{key: {'cagr': pct, 'g1': pct, 'g2y': pct, 'g3y': pct, 'cov': pct,
    'y1': year, 'y2': year, 'y3': year}} - the LIVE bottom-up consensus for
    every row of the P/E table (growth in PERCENT, years are exact calendar
    years; coverage-gated: rows below GROWTH_MIN_COVERAGE come back with the
    growth fields None). One pass over Eastmoney's consensus pages, the
    official constituent lists, gtimg shares and one ET Net request per HK
    stock. Refresh it via the Manage page button or an offline script; the
    dashboard only reads snapshots.

    `issues` (v19): an optional list; when passed, human-readable notes are
    appended (source failures, rows without data) so the Manage button can
    SHOW why a refresh produced nothing instead of failing silently."""
    def _note(msg: str):
        if issues is not None:
            issues.append(msg)

    # --- shared A-share inputs (one pass for all rows) ---
    cons = _respredict_all()
    if cons.empty:
        # one big request; a transient failure must not blank every A-share
        # row (and stay cached for hours) - pause and retry once
        time.sleep(20)
        try:
            _respredict_all.clear()
        except Exception:
            pass
        cons = _respredict_all()
    if cons.empty:
        _note("Консенсус Eastmoney не получен (пустой ответ после повторной "
              "попытки) — строки A-акций и «Новая энергетика» без данных; "
              "Гонконг считается дальше")
    shares: dict[str, float] = {}
    if not cons.empty:
        a_share_codes: list[str] = []
        for cfg in INDEX_PE_CONFIG:
            src = cfg.get("source")
            if src not in ("csindex", "cnindex"):
                continue
            try:
                mm = (_csindex_members(cfg["code"]) if src == "csindex"
                      else _cnindex_members(cfg["code"]))
                if not mm.empty:
                    a_share_codes += mm["code"].tolist()
            except Exception:
                pass  # a failed member list must not kill the whole run
        for part in NEW_ENERGY_PARTS:
            try:
                mm = (_csindex_members(part["code"]) if part["source"] == "csindex"
                      else _cnindex_members(part["code"]))
                if not mm.empty:
                    a_share_codes += mm["code"].tolist()
            except Exception:
                pass
        covered = [c for c in set(a_share_codes)
                   if c in set(cons["code"])]
        try:
            shares = _gtimg_shares(covered)
        except Exception:
            shares = {}

    rows_by_key: dict[str, dict] = {}
    for cfg in INDEX_PE_CONFIG:
        key = cfg["key"]
        d: dict = _empty_growth()
        try:
            src = cfg.get("source")
            if src in ("csindex", "cnindex"):
                members = (_csindex_members(cfg["code"]) if src == "csindex"
                           else _cnindex_members(cfg["code"]))
                d = _a_share_growth(members, cons, shares)
            elif src in ("hk_etf", "danjuan"):
                etf = cfg.get("etf") or cfg.get("etf_fallback")
                if etf:
                    d = _hk_growth(etf)
            elif src == "composite":
                d = _composite_growth(cons, shares)
        except Exception as e:
            d = _empty_growth()
            _note(f"{cfg['label']}: живой расчёт не удался ({e})")
        # sources return fractions; the table/cache/PEG work in percent
        for f in ("g1", "g2y", "g3y", "cagr"):
            if d.get(f) is not None:
                d[f] = d[f] * 100.0
        rows_by_key[key] = d

    # --- one retry for index rows that came back empty: a transient member
    # list / consensus fetch must not blank the row until the next re-run ---
    for cfg in INDEX_PE_CONFIG:
        d = rows_by_key.get(cfg["key"]) or {}
        if (d.get("cov") or 0.0) >= GROWTH_MIN_COVERAGE:
            continue
        if cfg.get("source") not in ("csindex", "cnindex") or cons.empty:
            continue
        try:
            _csindex_members.clear()
            _cnindex_members.clear()
        except Exception:
            pass
        try:
            members = (_csindex_members(cfg["code"])
                       if cfg["source"] == "csindex"
                       else _cnindex_members(cfg["code"]))
            if members.empty:
                continue
            # shares for this row's codes may have been lost to a transient
            # gtimg failure in the main pass - refetch them
            row_shares = shares
            try:
                covered = [c for c in set(members["code"])
                           if c in set(cons["code"])]
                fresh = _gtimg_shares(covered)
                if fresh:
                    row_shares = {**shares, **fresh}
            except Exception:
                pass
            d2 = _a_share_growth(members, cons, row_shares)
            if (d2.get("cov") or 0.0) > (d.get("cov") or 0.0):
                for f in ("g1", "g2y", "g3y", "cagr"):
                    if d2.get(f) is not None:
                        d2[f] = d2[f] * 100.0
                rows_by_key[cfg["key"]] = d2
        except Exception:
            pass

    # --- coverage gate: below GROWTH_MIN_COVERAGE the row shows '-' ---
    gated: list[str] = []
    for cfg in INDEX_PE_CONFIG:
        d = rows_by_key.get(cfg["key"]) or {}
        cov = d.get("cov") or 0.0
        if cov < GROWTH_MIN_COVERAGE:
            gated.append(cfg["label"])
            gated_row = _empty_growth()
            gated_row["cov"] = cov
            rows_by_key[cfg["key"]] = gated_row
    if gated:
        _note("Без прогноза (источник не ответил или покрытие < "
              f"{GROWTH_MIN_COVERAGE:.0f}%): {', '.join(gated)} — для этих "
              "строк можно вписать значение из Wind")
    return rows_by_key


def refresh_growth_from_sources() -> dict:
    """Manage-page entry point: run the live computation ONCE and snapshot
    the result into pe_cache under today's (Beijing) date. force=True, so
    clicking again the same day appends a newer row that wins. Returns
    {'rows': rows_by_key, 'written': n_rows_appended_to_pe_cache,
    'issues': [str, ...]} and RAISES RuntimeError when the pe_cache write
    fails - the Manage button shows it (v18 swallowed the write error,
    which looked exactly like a successful refresh that changed nothing)."""
    issues: list[str] = []
    rows = compute_growth_live(issues=issues)
    today = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
    written = _append_growth_snapshot(today, rows, force=True)
    return {"rows": rows, "written": written, "issues": issues}


# --------------------------------------------------------------------------- #
# What the dashboard calls: Wind overrides + newest pe_cache snapshot.
# No network requests at all - the table is instant.
# --------------------------------------------------------------------------- #
def _peg_basis_from_years(pairs: list[tuple[int, float]]) -> tuple[Optional[float],
                                                                     Optional[str]]:
    """The PEG denominator (v19) from the shown (year, growth%) pairs:
    the CAGR of the LONGEST run of CONSECUTIVE years - today all three
    forecast years, CAGR 2026-2028 = ((1+g26)*(1+g27)*(1+g28))**(1/3)-1,
    the annualised path A[2025] -> E[2028]. Two years -> their 2-year CAGR;
    a single year (or a gap) -> that year's growth. Returns
    (basis_pct or None, human label or None)."""
    clean = sorted((int(y), float(g)) for y, g in pairs if g is not None)
    if not clean:
        return None, None
    runs: list[list[tuple[int, float]]] = []
    for y, g in clean:
        if runs and runs[-1][-1][0] == y - 1:
            runs[-1].append((y, g))
        else:
            runs.append([(y, g)])
    # longest run first, the newest one wins ties
    run = max(runs, key=lambda r: (len(r), r[-1][0]))
    if len(run) == 1:
        return run[0][1], f"рост {run[0][0]}"
    prod = 1.0
    for _, g in run:
        prod *= 1.0 + g / 100.0
    basis = (prod ** (1.0 / len(run)) - 1.0) * 100.0
    return basis, f"CAGR {run[0][0]}–{run[-1][0]}"


@st.cache_data(ttl=3600, show_spinner=False)
def get_growth_table() -> pd.DataFrame:
    """
    DataFrame[index_key, label, growth_prev, growth_prev_year, growth,
    growth_year, growth_next, growth_next_year, peg_growth, peg_basis,
    cagr_2y, coverage, growth_date, source] - the STATIC consensus growth
    the P/E table uses.

    growth_prev / growth / growth_next are the YEAR-SPECIFIC forecasts in
    PERCENT for the first / second / third consensus forecast years
    (today 2026 / 2027 / 2028; the NEWEST three year keys found - after
    the next April reporting season the window slides forward by itself).
    +12.0 = the aggregate net profit of the index is expected to grow 12%
    in that year. cagr_2y is the classic 2-year CAGR (actual -> second
    year), kept for the Manage reference table. coverage is the % of index
    weight (A-share rows) or of holdings' TTM earnings (HK rows) the
    consensus covers; growth_date the snapshot / Wind date; source 'wind'
    or 'cache' (None when the row has no value at all -> the UI shows '-').

    peg_growth is the PEG DENOMINATOR and peg_basis a short human label
    of it (v19): the CAGR of ALL the shown forecast years - today the
    three years 2026-2028, CAGR 2026-2028 =
    ((1+g_y1)*(1+g_y2)*(1+g_y3))**(1/3)-1, the annualised A[2025] ->
    E[2028] path. When some years are missing the basis is the CAGR of
    the longest run of consecutive years available (a single year -> that
    year's growth).

    Priority per row: (1) a Wind override (growth_pct of wind_medians)
    replaces peg_growth ENTIRELY (peg_basis 'Wind'; the year columns keep
    their cached values); (2) the newest '<key>__growth<YYYY>' keys in
    pe_cache - shown per calendar year; (3) rows that only have the old
    v15 keys (__growth CAGR + __growth1) are approximated as
    (1+cagr)^2/(1+g1)-1 with an assumed year label (exact for the
    A-share rows, where all three sums cover the same stocks). This
    function NEVER runs the live computation - that is
    compute_growth_live() via the Manage page - so the dashboard table is
    instant even on a cold start.
    """
    cache_df = _read_pe_cache_cached()
    try:
        cached = _read_growth_cache(cache_df)
    except Exception:
        cached = {}
    wind = _wind_growth_overrides()
    # assumed second-forecast-year label for rows with only the old keys:
    # after the April reporting season the last actual year is the previous
    # calendar year, so the second forecast year is current+1
    now = datetime.now(BEIJING_TZ)
    assumed_y2 = now.year + 1 if now.month >= 5 else now.year

    rows = []
    for cfg in INDEX_PE_CONFIG:
        key = cfg["key"]
        code = str(cfg.get("code") or "")
        etf = str(cfg.get("etf") or cfg.get("etf_fallback") or "")
        w = wind.get(key)
        if w is None and code and code in wind:
            w = wind[code]
        if w is None and etf and etf in wind:
            w = wind[etf]
        d = cached.get(key) or {}
        base_row = {"index_key": key, "label": cfg["label"],
                    "growth_prev": None, "growth_prev_year": None,
                    "growth": None, "growth_year": None,
                    "growth_next": None, "growth_next_year": None,
                    "peg_growth": None, "peg_basis": None,
                    "cagr_2y": d.get("cagr"),
                    "coverage": d.get("cov"), "growth_date": d.get("date"),
                    "source": None}
        by_year = d.get("by_year") or {}
        if by_year:
            years = sorted(by_year)
            if len(years) == 1:
                # a single year key: show it as the newest year column
                base_row["growth"] = by_year[years[0]]
                base_row["growth_year"] = years[0]
            else:
                # the NEWEST three forecast years; when a fourth year key
                # appears (after the next April reporting season) the
                # window slides forward by itself
                shown = years[-3:]
                base_row["growth_prev"] = by_year[shown[0]]
                base_row["growth_prev_year"] = shown[0]
                base_row["growth"] = by_year[shown[1]]
                base_row["growth_year"] = shown[1]
                if len(shown) >= 3:
                    base_row["growth_next"] = by_year[shown[2]]
                    base_row["growth_next_year"] = shown[2]
            base_row["source"] = "cache"
        elif d.get("g1") is not None:
            # old v15 snapshot: derive the second-year growth
            g1 = d["g1"]
            base_row["growth_prev"] = g1
            base_row["growth_prev_year"] = assumed_y2 - 1
            if d.get("cagr") is not None:
                c = d["cagr"]
                base_row["growth"] = ((1.0 + c / 100.0) ** 2
                                      / (1.0 + g1 / 100.0) - 1.0) * 100.0
                base_row["growth_year"] = assumed_y2
            else:
                base_row["growth"] = g1
                base_row["growth_year"] = assumed_y2 - 1
            base_row["source"] = "cache"
        # --- the PEG denominator (v19): the CAGR of ALL the shown forecast
        # years (CAGR 2026-2028 today); when years are missing - the CAGR
        # of the longest run of consecutive years, a single year -> itself
        if w is not None:
            base_row["peg_growth"] = w["pct"]
            base_row["peg_basis"] = "Wind"
            base_row["coverage"] = 100.0
            base_row["growth_date"] = w.get("date")
            base_row["source"] = "wind"
        else:
            pairs = []
            for vcol, ycol in (("growth_prev", "growth_prev_year"),
                               ("growth", "growth_year"),
                               ("growth_next", "growth_next_year")):
                y, v = base_row.get(ycol), base_row.get(vcol)
                if y is not None and v is not None:
                    pairs.append((int(y), float(v)))
            peg_g, peg_lbl = _peg_basis_from_years(pairs)
            base_row["peg_growth"] = peg_g
            base_row["peg_basis"] = peg_lbl
        rows.append(base_row)
    return pd.DataFrame(rows, columns=[
        "index_key", "label", "growth_prev", "growth_prev_year", "growth",
        "growth_year", "growth_next", "growth_next_year", "peg_growth",
        "peg_basis", "cagr_2y", "coverage", "growth_date", "source"])


def peg_from(pe: Optional[float], growth_pct: Optional[float]) -> Optional[float]:
    """PEG = P/E (TTM) / growth(%). Called with the PEG basis of the row
    (the CAGR of all the shown forecast years, or a Wind override). None
    when either input is missing, the growth is not positive, or it
    exceeds PEG_GROWTH_MAX (above that the trough-rebound effect makes the
    ratio incomparable)."""
    if pe is None or growth_pct is None:
        return None
    if not (0.0 < growth_pct <= PEG_GROWTH_MAX):
        return None
    if pe <= 0:
        return None
    return pe / growth_pct
