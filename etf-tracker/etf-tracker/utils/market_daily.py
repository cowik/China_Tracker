# -*- coding: utf-8 -*-
"""
Ежедневный обзор китайского рынка (A-shares) для главной страницы.

Архитектура:
1. Структурированные данные (AKShare) — точные цифры по индексам,
   объёмам, лимитам. Используются для блоков «Индексы» и «Ключевые
   события рынка».
2. Обзоры из RSS (ten2net + Shanghai Securities News) — текстовый
   контекст для блоков «Фон», «Макроновости», «Корпоративные события».
3. Gemini синтезирует отчёт, строго разделяя источники данных.
"""
from __future__ import annotations

import datetime as dt
import re

import akshare as ak
import feedparser
import pandas as pd
import requests
import streamlit as st

from utils import sheets_db

# ---------------- настройки блока -----------------------------------------
SHEET_TAB = "market_daily"
SHEET_HEADERS = ["date", "created_at", "summary", "sources"]

TZ_CN = dt.timezone(dt.timedelta(hours=8))
GENERATE_AFTER_BJT_HOUR = 16
READ_TTL = 300

RU_WEEKDAYS = ["понедельник", "вторник", "среда", "четверг",
               "пятница", "суббота", "воскресенье"]

GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-latest",
]
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "{model}:generateContent")
GEMINI_TIMEOUT = 120
MAX_OUTPUT_TOKENS = 16384

# RSS-источники обзоров (текстовый контекст)
RSS_FEEDS = [
    "https://ten2net.github.io/rss.xml",
    "https://dedicated.wallstreetcn.com/rss.xml",
]
RSS_TIMEOUT = 20
RSS_MAX_ENTRIES = 8

# Индексы для AKShare: (symbol, отображаемое имя)
INDEX_SYMBOLS = [
    ("sh000300", "CSI 300"),
    ("sh000001", "Shanghai Composite"),
    ("sz399006", "ChiNext"),
    ("sh000688", "STAR 50"),
]

PROMPT_TMPL = (
    "<role>\n"
    "Ты — аналитик, который составляет обзор строго на основе "
    "предоставленных данных. Категорически запрещено добавлять любую "
    "информацию из своих общих знаний, придумывать цифры или делать "
    "выводы, которых нет в тексте.\n"
    "</role>\n\n"
    "<instructions>\n"
    "1. Строгое следование данным: используй ТОЛЬКО факты, цифры и "
    "события из блоков <market_data> и <context>. Если чего-то нет — "
    "не упоминай это вообще.\n"
    "2. Приоритет источников: блоки «Индексы» и «Ключевые события "
    "рынка» заполняй ИСКЛЮЧИТЕЛЬНО из <market_data>. Блоки «Фон», "
    "«Макроновости» и «Корпоративные события» — из <context>. Не "
    "смешивай источники.\n"
    "3. Никаких домыслов: не интерпретируй события и не делай выводов, "
    "если они не следуют напрямую из данных.\n"
    "4. Работа с датами: если сегодня торгов не было (выходной или "
    "праздник), сделай обзор за последний завершённый торговый день и "
    "явно назови его дату, если она есть в данных.\n"
    "5. Язык и символы: ответ на русском языке. Китайские иероглифы "
    "ЗАПРЕЩЕНЫ ПОЛНОСТЬЮ. Названия компаний и индексов передавай "
    "по-русски или латиницей. Если в контексте есть китайское название "
    "компании, переведи его или передай латиницей.\n"
    "6. Стиль: плотный, фактический, без вводных фраз и маркетинга.\n"
    "</instructions>\n\n"
    "<output_format>\n"
    "Ответ — аналитический отчёт за торговый день в формате Markdown. "
    "Структура строго по блокам ниже. Каждый блок начинается с жирного "
    "заголовка (**Заголовок**) на отдельной строке, между блоками — "
    "пустая строка. Если данных для блока нет — блок пропусти целиком.\n\n"
    "**Итог дня**\n"
    "Одно-два предложения: как в целом прошла сессия, общий тон рынка.\n\n"
    "**Индексы**\n"
    "Буллеты (строка начинается с «- »), по одному на индекс из "
    "<market_data>: CSI 300, Shanghai Composite, ChiNext, STAR 50. "
    "Указывай значение и процент изменения.\n\n"
    "**Фон и настроения**\n"
    "Два-четыре предложения из <context>: что определяло настроения.\n\n"
    "**Ключевые события рынка**\n"
    "Три-пять буллетов из <market_data>: секторы-лидеры и аутсайдеры, "
    "объёмы, потоки капитала, широта рынка, лимиты.\n\n"
    "**Макроновости**\n"
    "Один-три буллета из <context>: важные макроэкономические события.\n\n"
    "**Корпоративные события**\n"
    "Один-три буллета из <context>: заметные корпоративные новости.\n\n"
    "Правила: заголовки — только **...**, буллеты — через «- », объём "
    "250-400 слов, китайские иероглифы запрещены.\n"
    "</output_format>\n\n"
    "<market_data>\n"
    "{market_data}\n"
    "</market_data>\n\n"
    "<context>\n"
    "{news_context}\n"
    "</context>\n\n"
    "<task>\n"
    "Сегодня {date_ru} ({weekday_ru}), пекинское время {time}. "
    "На основе <market_data> и <context> составь аналитический обзор "
    "китайского фондового рынка (A-shares) за последний торговый день.\n"
    "</task>"
)

_LAST_ERROR: list = [""]
_LAST_DEBUG: list = [""]
FAIL_FLAG = "md_fail_date"
MODEL_FLAG = "md_working_model"


# ---------------- секреты и время -----------------------------------------
def _get_api_key() -> str:
    try:
        val = st.secrets["gemini_api_key"]
        return str(val).strip() if val is not None else ""
    except Exception:
        return ""


def _now_cn() -> dt.datetime:
    return dt.datetime.now(TZ_CN)


def _is_workday(d) -> bool:
    return d.weekday() < 5


def _norm_date(value: str) -> str:
    s = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%d.%m.%Y", "%d.%m.%y"):
        try:
            return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def _fmt_date(date_str: str) -> str:
    try:
        d = dt.datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return date_str or "—"
    return f"{RU_WEEKDAYS[d.weekday()]}, {d.day:02d}.{d.month:02d}"


def _strip_html(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"<[^>]+>", "", text).strip()


# ---------------- структурированные данные (AKShare) ----------------------
def _fetch_market_data() -> str:
    """
    Получает точные цифры по индексам через AKShare.
    Возвращает текстовый блок для промпта или пустую строку.
    """
    lines = []
    try:
        for symbol, name in INDEX_SYMBOLS:
            df = ak.stock_zh_index_daily(symbol=symbol)
            if df is None or df.empty:
                continue
            last = df.iloc[-1]
            prev = df.iloc[-2] if len(df) > 1 else last
            close = float(last["close"])
            prev_close = float(prev["close"])
            change = close - prev_close
            pct = (change / prev_close * 100) if prev_close else 0.0
            lines.append(
                f"- {name}: {close:.2f} пункта, "
                f"{'+' if pct >= 0 else ''}{pct:.2f}%"
            )
    except Exception as e:
        print(f"AKShare failed: {e}")
        return ""

    if not lines:
        return ""

    return "Данные по индексам (AKShare):\n" + "\n".join(lines)


# ---------------- сбор контекста новостей ---------------------------------
def _fetch_via_rss() -> tuple[str, list]:
    all_parts, all_sources = [], []
    seen_links = set()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ChinaTracker/1.0)"}
    debug = []

    for rss_url in RSS_FEEDS:
        try:
            resp = requests.get(rss_url, timeout=RSS_TIMEOUT, headers=headers)
            if resp.status_code != 200:
                debug.append(f"{rss_url} -> HTTP {resp.status_code}")
                continue
            feed = feedparser.parse(resp.content)
            entries = feed.entries[:RSS_MAX_ENTRIES]
            debug.append(f"{rss_url} -> {len(entries)} записей")
            if not entries:
                continue

            for entry in entries:
                link = (entry.get("link") or "").strip()
                if not link or link in seen_links:
                    continue
                seen_links.add(link)
                title = (entry.get("title") or "Без заголовка").strip()
                summary = _strip_html(
                    entry.get("summary") or entry.get("description") or ""
                )
                all_sources.append(f"{title}|{link}")
                all_parts.append(
                    f"- {title}\n  {summary}\n  Источник: {link}"
                )
        except Exception as e:
            debug.append(f"{rss_url} -> ошибка: {type(e).__name__}: {e}")
            continue

    _LAST_DEBUG[0] = "; ".join(debug) if debug else "ленты не проверялись"

    if not all_parts:
        return "", []

    header = "Обзоры рынка A-shares (RSS):\n"
    return header + "\n".join(all_parts), all_sources


# ---------------- вызов Gemini --------------------------------------------
def _parse_gemini_response(data: dict):
    cand = (data.get("candidates") or [{}])[0]
    parts = ((cand.get("content") or {}).get("parts")) or []
    text = "\n".join(p.get("text", "") for p in parts
                     if not p.get("thought")).strip()
    if not text:
        raise ValueError("пустой ответ модели "
                          f"(finishReason={cand.get('finishReason', '—')})")
    return text, []


def _gemini_request(api_key: str, model: str, market_data: str,
                    news_context: str):
    now = _now_cn()
    prompt = PROMPT_TMPL.format(
        market_data=market_data or "Данные по индексам недоступны.",
        news_context=news_context or "Обзоры недоступны.",
        date_ru=now.strftime("%d.%m.%Y"),
        weekday_ru=RU_WEEKDAYS[now.weekday()],
        time=now.strftime("%H:%M"),
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": MAX_OUTPUT_TOKENS},
    }
    url = GEMINI_URL.format(model=model)
    variants = (
        (url, {"x-goog-api-key": api_key, "Content-Type": "application/json"}),
        (f"{url}?key={api_key}", {"Content-Type": "application/json"}),
    )
    last_err = ""
    for u, headers in variants:
        resp = requests.post(u, json=payload, headers=headers,
                            timeout=GEMINI_TIMEOUT)
        if resp.status_code == 200:
            return _parse_gemini_response(resp.json())
        last_err = f"HTTP {resp.status_code}: {resp.text[:180]}"
        if resp.status_code in (400, 401, 403):
            continue
        raise RuntimeError(last_err)
    raise RuntimeError(last_err)


def _auth_problem_hint() -> str:
    err = _LAST_ERROR[0].lower()
    markers = ("api key not valid", "invalid authentication credentials",
               "access_token_type_unsupported", "http 401", "http 403")
    if any(m in err for m in markers):
        return (" Похоже, проблема с ключом: пересоздайте его в Google AI "
                "Studio (удалив старые ключи) и замените gemini_api_key в "
                "секретах приложения.")
    return ""


def _rate_limit_hint() -> str:
    err = _LAST_ERROR[0].lower()
    if "429" in err or "quota" in err:
        return (" Похоже, превышен лимит бесплатного тарифа для выбранной "
                "модели. Подождите немного или переключитесь на другую "
                "модель (например, gemini-3.5-flash-lite с более высокими "
                "лимитами).")
    return ""


def _problem_hints() -> str:
    return _auth_problem_hint() + _rate_limit_hint()


def _generate():
    # Слой 1: структурированные данные
    market_data = _fetch_market_data()

    # Слой 2: обзоры из RSS
    news_context, sources = _fetch_via_rss()

    if not market_data and not news_context:
        _LAST_ERROR[0] = ("нет данных: ни AKShare, ни RSS не вернули "
                          f"результатов. Диагностика: {_LAST_DEBUG[0][:300]}")
        return None

    api_key = _get_api_key()
    if not api_key:
        _LAST_ERROR[0] = "в секретах приложения не задан gemini_api_key"
        return None

    remembered = st.session_state.get(MODEL_FLAG)
    models = []
    for m in [remembered] + GEMINI_MODELS:
        if m and m not in models:
            models.append(m)

    errors = []
    for model in models:
        try:
            text, _ = _gemini_request(api_key, model, market_data,
                                       news_context)
        except Exception as e:
            errors.append(f"{model}: {e}")
            continue
        st.session_state[MODEL_FLAG] = model
        return text, sources

    _LAST_ERROR[0] = "; ".join(errors) or "не найдено ни одной модели"
    return None


# ---------------- работа с листом market_daily ----------------------------
@st.cache_data(ttl=READ_TTL, show_spinner=False)
def _read_rows() -> list:
    try:
        ws = sheets_db._get_or_create_worksheet(SHEET_TAB)
        values = sheets_db._retry_api_call(ws.get_all_values)
    except Exception:
        return []
    if not values:
        return []
    header = [str(h).strip() for h in values[0]]
    col = {h: i for i, h in enumerate(header)}

    def cell(row: list, name: str) -> str:
        i = col.get(name, -1)
        return str(row[i]) if 0 <= i < len(row) else ""

    rows = []
    for v in values[1:]:
        if not any(str(c).strip() for c in v):
            continue
        rows.append({
            "date": _norm_date(cell(v, "date")),
            "created_at": cell(v, "created_at").strip(),
            "summary": cell(v, "summary").strip(),
            "sources": cell(v, "sources").strip(),
        })
    return rows


def _append_row(summary: str, sources: list) -> None:
    ws = sheets_db._get_or_create_worksheet(SHEET_TAB)
    now = _now_cn()
    sheets_db._retry_api_call(
        ws.append_row,
        [now.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d %H:%M"),
         summary, "\n".join(sources)],
        value_input_option="RAW",
    )
    _read_rows.clear()


def _delete_rows_for(date_str: str) -> None:
    try:
        ws = sheets_db._get_or_create_worksheet(SHEET_TAB)
        values = sheets_db._retry_api_call(ws.get_all_values)
    except Exception:
        return
    to_delete = [i + 1 for i, v in enumerate(values[1:])
                 if v and _norm_date(str(v[0])) == date_str]
    for row_num in sorted(to_delete, reverse=True):
        try:
            sheets_db._retry_api_call(ws.delete_rows, row_num)
        except Exception:
            break
    _read_rows.clear()


def _row_for(rows: list, date_str: str):
    row = None
    for r in rows:
        if r.get("date") == date_str and r.get("summary"):
            row = r
    return row


def _latest_row(rows: list):
    for r in reversed(rows):
        if r.get("summary"):
            return r
    return None


# ---------------- отрисовка ------------------------------------------------
def _render_text(summary: str) -> None:
    text = (summary or "").strip()
    if text:
        st.markdown(text)


def _render_sources(sources_cell: str) -> None:
    items = []
    for line in sources_cell.split("\n"):
        line = line.strip()
        if not line or "|" not in line:
            continue
        title, uri = line.split("|", 1)
        title = title.strip() or uri.strip()
        items.append((title, uri.strip()))
    if not items:
        return
    with st.expander(f"Источники ({len(items)})"):
        for title, uri in items:
            st.markdown(f"- [{title}]({uri})")


def _hint_no_key() -> str:
    return (
        "Обзор не настроен: добавьте `gemini_api_key` в секреты приложения "
        "(Settings → Secrets на Streamlit Cloud) — строкой ВЫШЕ заголовка "
        "`[gcp_service_account]`. Подходит ключ из Google AI Studio любого "
        "формата — и старый AIza…, и новый AQ… — вставляется как есть."
    )


def render_market_review() -> None:
    now = _now_cn()
    today_str = now.strftime("%Y-%m-%d")
    api_key = _get_api_key()
    rows = _read_rows()
    row = _row_for(rows, today_str)
    failed_today = st.session_state.get(FAIL_FLAG) == today_str
    generated_failed = False

    with st.container(border=True):
        st.subheader(f"Обзор рынка Китая: {_fmt_date(today_str)}")

        if (row is None and api_key and not failed_today
                and _is_workday(now) and now.hour >= GENERATE_AFTER_BJT_HOUR):
            with st.spinner("Собираю обзор рынка…"):
                result = _generate()
            if result is not None:
                _read_rows.clear()
                fresh = _row_for(_read_rows(), today_str)
                if fresh is not None:
                    row = fresh
                else:
                    _append_row(result[0], result[1])
                    row = {
                        "date": today_str,
                        "created_at": now.strftime("%Y-%m-%d %H:%M"),
                        "summary": result[0],
                        "sources": "\n".join(result[1]),
                    }
                st.session_state[FAIL_FLAG] = None
            else:
                generated_failed = True
                st.session_state[FAIL_FLAG] = today_str

        if row is None:
            row = _latest_row(rows)
            if row is not None:
                if generated_failed or failed_today:
                    reason = "Сегодняшний обзор собрать не удалось — показан предыдущий"
                elif _is_workday(now) and now.hour < GENERATE_AFTER_BJT_HOUR:
                    reason = "Сегодняшний обзор появится после закрытия рынка — показан предыдущий"
                else:
                    reason = "Обзора за сегодня нет"
                st.caption(f"{reason} ({_fmt_date(row['date'])}).")

        if row is not None and row.get("summary"):
            _render_text(row["summary"])
            _render_sources(row.get("sources", ""))
            st.caption(
                f"Собрано Gemini {row.get('created_at', '')} (Пекин). "
                "Текст можно поправить прямо в листе market_daily — "
                "изменения появятся здесь в течение нескольких минут."
            )
        else:
            if not api_key:
                st.caption(_hint_no_key())
            elif not _is_workday(now):
                st.caption("Сегодня выходной — обзор соберётся в ближайший рабочий день.")
            elif now.hour < GENERATE_AFTER_BJT_HOUR:
                st.caption(
                    "Сегодняшний обзор появится после закрытия рынка в "
                    f"Китае (после {GENERATE_AFTER_BJT_HOUR}:00 по Пекину)."
                )
            else:
                st.info(
                    "Не удалось собрать обзор прямо сейчас. Причина: "
                    f"{_LAST_ERROR[0][:400] or 'неизвестна'}."
                    f"{_problem_hints()} Попробуйте кнопку ниже."
                )

        with st.expander("Управление обзором"):
            if api_key:
                st.caption(
                    "Кнопка удаляет сегодняшнюю строку в market_daily и "
                    "собирает обзор заново."
                )
                if st.button("Пересобрать обзор за сегодня"):
                    _delete_rows_for(today_str)
                    with st.spinner("Собираю обзор заново…"):
                        result = _generate()
                    if result is not None:
                        _append_row(result[0], result[1])
                        st.session_state[FAIL_FLAG] = None
                        st.rerun()
                    else:
                        st.error(f"Не удалось пересобрать обзор: "
                                 f"{_LAST_ERROR[0][:400]}."
                                 f"{_problem_hints()}")
            else:
                st.caption(_hint_no_key())
