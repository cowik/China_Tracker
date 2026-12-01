# -*- coding: utf-8 -*-
"""
Ежедневный обзор рынка Китая (A-shares).

Архитектура:
1. Загружается свежий выпуск «四点半观市» с cnstock.com (Shanghai
   Securities News) — это готовый профессиональный обзор закрытия:
   индексы, объёмы, секторы, потоки капитала, мнения аналитиков.
2. Текст передаётся в Gemini с задачей: перевести на русский,
   сохранить все факты и цифры, оформить в виде аналитического отчёта.
3. Китайские иероглифы в ответе запрещены.
"""
from __future__ import annotations

import datetime as dt
import re

import requests
from bs4 import BeautifulSoup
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

# Страница тега «四点半观市» на мобильной версии cnstock.com.
# Там всегда лежат последние выпуски; берём самый свежий.
CNSTOCK_TAG_URL = "https://m.cnstock.com/tag/79152"
CNSTOCK_TIMEOUT = 20
CNSTOCK_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
}

PROMPT_TMPL = (
    "<role>\n"
    "Ты — профессиональный финансовый переводчик и аналитик. Твоя "
    "задача — перевести предоставленный китайский обзор рынка на "
    "русский язык, сохранив ВСЕ факты, цифры и структуру исходного "
    "текста. Категорически запрещено добавлять информацию, которой "
    "нет в исходном тексте, или придумывать цифры.\n"
    "</role>\n\n"
    "<instructions>\n"
    "1. Переведи текст на русский язык. Китайские иероглифы "
    "ЗАПРЕЩЕНЫ ПОЛНОСТЬЮ. Названия компаний и индексов передавай "
    "по-русски или латиницей (например, Shanghai Composite, ChiNext, "
    "STAR 50, CSI 300).\n"
    "2. Сохрани все числовые значения, проценты, объёмы торгов, "
    "названия секторов и конкретных акций.\n"
    "3. Оформи результат в виде аналитического отчёта со следующей "
    "структурой (блоки, для которых в исходном тексте нет данных, "
    "пропусти):\n"
    "   **Итог дня** — одно-два предложения об общем характере сессии.\n"
    "   **Индексы** — буллеты с значениями и процентами по каждому "
    "индексу, который упомянут в исходнике.\n"
    "   **Фон и настроения** — что определяло настроения инвесторов.\n"
    "   **Ключевые события рынка** — секторы-лидеры и аутсайдеры, "
    "объёмы, потоки капитала, отдельные яркие движения акций.\n"
    "   **Макроновости** — важные макроэкономические события, если "
    "они есть в исходнике.\n"
    "   **Корпоративные события** — заметные корпоративные новости, "
    "если они есть в исходнике.\n"
    "4. Стиль: плотный, фактический, без вводных фраз и маркетинга. "
    "Объём — 250-400 слов.\n"
    "</instructions>\n\n"
    "<source_text>\n"
    "{source_text}\n"
    "</source_text>\n\n"
    "<task>\n"
    "Переведи и структурируй предоставленный выше китайский обзор "
    "рынка A-shares на русский язык согласно instructions.\n"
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


# ---------------- загрузка обзора с cnstock.com ---------------------------
def _fetch_cnstock_review() -> tuple[str, str]:
    """
    Загружает свежий выпуск «四点半观市» с cnstock.com.
    Возвращает (текст обзора на китайском, URL статьи) или ("", "").
    """
    # Шаг 1: страница тега — там список последних выпусков
    try:
        resp = requests.get(CNSTOCK_TAG_URL, timeout=CNSTOCK_TIMEOUT,
                            headers=CNSTOCK_HEADERS)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
    except Exception as e:
        _LAST_DEBUG[0] = f"tag page: {type(e).__name__}: {e}"
        return "", ""

    # Ищем первую ссылку на статью внутри тега
    article_link = None
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "commonDetail" in href or "/commonDetail/" in href:
            article_link = href if href.startswith("http") else (
                "https://m.cnstock.com" + href if href.startswith("/")
                else "https://m.cnstock.com/" + href
            )
            break

    if not article_link:
        _LAST_DEBUG[0] = "tag page: ссылка на статью не найдена"
        return "", ""

    # Шаг 2: сама статья
    try:
        art_resp = requests.get(article_link, timeout=CNSTOCK_TIMEOUT,
                                headers=CNSTOCK_HEADERS)
        art_resp.raise_for_status()
        art_soup = BeautifulSoup(art_resp.text, "html.parser")
    except Exception as e:
        _LAST_DEBUG[0] = f"article {article_link}: {type(e).__name__}: {e}"
        return "", article_link

    # Извлекаем основной текст: обычно это <div class="content"> или
    # <article>. Пробуем несколько селекторов.
    text_container = (
        art_soup.find("div", class_=re.compile("content|article|main"))
        or art_soup.find("article")
        or art_soup
    )
    # Убираем скрипты, стили, навигацию
    for tag in text_container.find_all(["script", "style", "nav", "header",
                                        "footer", "aside"]):
        tag.decompose()
    text = text_container.get_text(separator="\n", strip=True)

    # Отрезаем всё, что начинается с копирайта или «返回»
    for marker in ("凡本报注明", "返回搜狐", "责任编辑", "免责声明"):
        if marker in text:
            text = text.split(marker)[0]

    text = text.strip()
    if len(text) < 200:
        _LAST_DEBUG[0] = f"article {article_link}: текст слишком короткий ({len(text)} симв.)"
        return "", article_link

    _LAST_DEBUG[0] = f"article {article_link}: извлечено {len(text)} символов"
    return text, article_link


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


def _gemini_request(api_key: str, model: str, source_text: str):
    prompt = PROMPT_TMPL.format(source_text=source_text)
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
    source_text, article_url = _fetch_cnstock_review()

    if not source_text:
        _LAST_ERROR[0] = (f"не удалось загрузить обзор с cnstock.com. "
                          f"Диагностика: {_LAST_DEBUG[0]}")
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
            text, _ = _gemini_request(api_key, model, source_text)
        except Exception as e:
            errors.append(f"{model}: {e}")
            continue
        st.session_state[MODEL_FLAG] = model
        sources = [f"上海证券报 四点半观市|{article_url}"] if article_url else []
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
            with st.spinner("Загружаю обзор и перевожу…"):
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
