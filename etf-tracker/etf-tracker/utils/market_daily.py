# -*- coding: utf-8 -*-
"""
Ежедневный обзор китайского рынка (A-shares) для главной страницы.

Схема работы:
1. При загрузке главной страницы читается лист `market_daily`. Если на
   сегодня (по пекинскому времени) уже есть строка — показываем её.
2. Если строки нет, сегодня рабочий день и по Пекину уже позже
   GENERATE_AFTER_BJT_HOUR — собирается контекст новостей из RSS-лент
   китайских финансовых порталов (через сервис RSSHub: ленты агентства
   CLS и Wallstreetcn). Ленты загружаются по очереди, результаты
   объединяются и дедуплицируются по ссылке.
3. Полученный контекст передаётся в Gemini API с жёстким промптом
   (grounding): модель обязана опираться ТОЛЬКО на предоставленные
   новости и категорически не должна использовать собственные знания.
   Задача — пересказ и структурирование фактов, а не генерация.
4. Встроенный в Gemini инструмент `google_search` (grounding) НЕ
   используется: на бесплатном тарифе Google он недоступен для
   моделей 3+ и вызывает HTTP 429. Поиск вынесен наружу.
5. Неудачная попытка в этой сессии повторно не запускается;
   вручную можно пересобрать кнопкой «Пересобрать обзор».
6. Выходные и праздники: показываем последний сохранённый обзор
   с явной пометкой его даты.

Модели Gemini на бесплатном тарифе (декабрь 2026):
- gemini-4-hydrogen — самая умная из бесплатных, лимиты ~20 запросов/день;
- gemini-3.8-flash — стабильная, также бесплатная;
- gemini-3.5-flash-lite — лёгкая, с более высокими лимитами.
Hydrogen стоит первой; при 429 автоматически переходим к следующей.
"""
from __future__ import annotations

import datetime as dt
import re

import feedparser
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

# Очередь моделей: первая — самая умная из доступных бесплатно.
# При 429 (превышение лимита) автоматически пробуем следующую.
GEMINI_MODELS = [
    "gemini-4-hydrogen",     # самая умная, ~20 запросов/день на free tier
    "gemini-3.8-flash",      # стабильная, также бесплатная
    "gemini-3.5-flash-lite", # лёгкая, лимиты выше
    "gemini-3.1-flash-lite",
    "gemini-flash-latest",
]
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "{model}:generateContent")
GEMINI_TIMEOUT = 120
MAX_OUTPUT_TOKENS = 16384

# RSS-ленты, которые пробуем по очереди. Все URL — ASCII, без китайских
# символов. Используется RSSHub как мост к китайским финпорталам.
RSS_FEEDS = [
    "https://rsshub.app/cls/telegraph",       # оперативные новости CLS
    "https://rsshub.app/cls/depth/1003",      # CLS: раздел фондового рынка
    "https://rsshub.app/cls/depth/1000",      # CLS: важные новости
    "https://rsshub.app/wallstreetcn/live/global",  # Wallstreetcn: live
]
RSS_TIMEOUT = 20          # сек на загрузку одной ленты
RSS_MAX_ENTRIES = 10      # сколько последних записей брать из каждой ленты

# Жёсткий промпт-grounding: запрещает модели добавлять собственные знания.
PROMPT_TMPL = (
    "<role>\n"
    "Ты — аналитик, который составляет обзор строго на основе "
    "предоставленных новостей. Твоя задача — пересказать и "
    "структурировать факты, содержащиеся в контексте. Категорически "
    "запрещено добавлять любую информацию из своих общих знаний, "
    "придумывать цифры или делать выводы, которых нет в тексте.\n"
    "</role>\n\n"
    "<instructions>\n"
    "1. Строгое следование контексту: используй ТОЛЬКО факты, цифры и "
    "события, которые прямо упомянуты в блоке <context>. Если чего-то "
    "нет в контексте — не упоминай это вообще.\n"
    "2. Никаких домыслов: не интерпретируй события и не делай выводов, "
    "если они не следуют напрямую из текста новостей. Твоя задача — "
    "компиляция, а не анализ.\n"
    "3. Работа с датами: если в контексте указано, что сегодня торгов "
    "не было (выходной или праздник), сделай обзор за последний "
    "завершённый торговый день и явно назови его дату, если она есть "
    "в источниках.\n"
    "4. Структура: составь связный текст из 5-7 предложений на русском "
    "языке. Покрой динамику ключевых индексов (если есть), основные "
    "драйверы и заметные секторы.\n"
    "5. Стиль: плотный, фактический, без вводных фраз и маркетинга.\n"
    "</instructions>\n\n"
    "<context>\n"
    "{news_context}\n"
    "</context>\n\n"
    "<task>\n"
    "Сегодня {date_ru} ({weekday_ru}), пекинское время {time}. "
    "На основе ТОЛЬКО предоставленного выше контекста составь краткий "
    "аналитический обзор китайского фондового рынка (A-shares) за "
    "последний торговый день.\n"
    "</task>"
)

_LAST_ERROR: list = [""]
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
    """Убирает HTML-теги из текста новости."""
    if not text:
        return ""
    return re.sub(r"<[^>]+>", "", text).strip()


# ---------------- сбор контекста новостей ---------------------------------
def _fetch_via_rss() -> tuple[str, list]:
    """
    Последовательно пробует RSS-ленты из списка RSS_FEEDS.
    Возвращает объединённый контекст и список источников.
    """
    all_parts, all_sources = [], []
    seen_links = set()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ChinaTracker/1.0)"}

    for rss_url in RSS_FEEDS:
        try:
            resp = requests.get(rss_url, timeout=RSS_TIMEOUT, headers=headers)
            if resp.status_code != 200:
                print(f"RSS {rss_url}: HTTP {resp.status_code}")
                continue
            feed = feedparser.parse(resp.content)
        except Exception as e:
            print(f"RSS {rss_url} failed: {e}")
            continue

        entries = feed.entries[:RSS_MAX_ENTRIES]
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

    if not all_parts:
        return "", []

    header = "Новости с китайских финансовых порталов (RSS):\n"
    return header + "\n".join(all_parts), all_sources


def _collect_news() -> tuple[str, list]:
    """Собирает контекст новостей из RSS-лент."""
    return _fetch_via_rss()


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


def _gemini_request(api_key: str, model: str, news_context: str):
    now = _now_cn()
    prompt = PROMPT_TMPL.format(
        news_context=news_context,
        date_ru=now.strftime("%d.%m.%Y"),
        weekday_ru=RU_WEEKDAYS[now.weekday()],
        time=now.strftime("%H:%M"),
    )
    payload = {
        "contents": [
            {"role": "user", "parts": [{"text": prompt}]}
        ],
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
    """Сбор контекста -> перебор моделей Gemini -> (текст, источники)."""
    news_context, sources = _collect_news()

    if not news_context:
        _LAST_ERROR[0] = ("новости не найдены: ни одна RSS-лента не "
                          "вернула записей")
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
            text, _ = _gemini_request(api_key, model, news_context)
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
    for para in (p.strip() for p in summary.split("\n")):
        if para:
            st.markdown(para)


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
        "`[gcp_service_account]`; строка, стоящая ПОД заголовком секции, "
        "относится к секции, и приложение её не увидит. Подходит ключ из "
        "Google AI Studio любого формата — и старый AIza…, и новый AQ… — "
        "вставляется как есть. Подробная инструкция — в CHANGES.md."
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
        st.caption(
            "Короткий обзор A-shares за день: один раз в рабочий день после "
            "закрытия торгов собирается из новостей китайских финансовых "
            "порталов (по RSS) через Gemini в режиме строгого следования "
            "контексту и сохраняется в лист market_daily."
        )

        if (row is None and api_key and not failed_today
                and _is_workday(now) and now.hour >= GENERATE_AFTER_BJT_HOUR):
            with st.spinner(
                    "Собираю сегодняшний обзор рынка "
                    "(RSS + Gemini, ~10-40 с)…"):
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
                    reason = ("Сегодняшний обзор собрать не удалось "
                              f"({_LAST_ERROR[0][:160]})" if generated_failed
                              else "Сегодняшний обзор собрать не удалось")
                elif _is_workday(now) and now.hour < GENERATE_AFTER_BJT_HOUR:
                    reason = ("Сегодняшний обзор соберётся после закрытия "
                              f"рынка (после {GENERATE_AFTER_BJT_HOUR}:00 "
                              "по Пекину)")
                else:
                    reason = "Обзора за сегодня нет"
                st.caption(f"{reason} — показан предыдущий "
                           f"({_fmt_date(row['date'])}).")

        if row is not None and row.get("summary"):
            _render_text(row["summary"])
            _render_sources(row.get("sources", ""))
            st.caption(
                f"Собрано Gemini {row.get('created_at', '')} (Пекин) на основе "
                "новостей китайских финансовых порталов. Текст можно "
                "поправить прямо в листе market_daily — изменения появятся "
                "здесь в течение нескольких минут."
            )
        else:
            if not api_key:
                st.caption(_hint_no_key())
            elif not _is_workday(now):
                st.caption("Сегодня выходной — обзор соберётся в ближайший "
                           "рабочий день.")
            elif now.hour < GENERATE_AFTER_BJT_HOUR:
                st.caption(
                    f"Сегодняшний обзор соберётся после закрытия рынка в "
                    f"Китае (после {GENERATE_AFTER_BJT_HOUR}:00 по Пекину)."
                )
            else:
                st.info(
                    "Не удалось собрать обзор прямо сейчас. Причина "
                    f"последней ошибки: {_LAST_ERROR[0][:200] or 'неизвестна'}."
                    f"{_problem_hints()} Попробуйте кнопку ниже или "
                    "зайдите позже."
                )

        with st.expander("Управление обзором"):
            if api_key:
                st.caption(
                    "Кнопка удаляет сегодняшнюю строку в market_daily и "
                    "собирает обзор заново (RSS + один вызов Gemini)."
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
                                 f"{_LAST_ERROR[0][:300]}."
                                 f"{_problem_hints()}")
            else:
                st.caption(_hint_no_key())
