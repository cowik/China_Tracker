# -*- coding: utf-8 -*-
"""
Ежедневный обзор китайского рынка (A-shares) для главной страницы.

Схема работы:
1. При загрузке главной страницы читается лист `market_daily` в той же
   Google-таблице. Если на сегодня (по пекинскому времени) уже есть строка —
   просто показываем её: Gemini вызывается РОВНО ОДИН РАЗ в рабочий день.
2. Если строки нет, сегодня рабочий день и по Пекину уже позже
   GENERATE_AFTER_BJT_HOUR — делаем ОДИН вызов Gemini API (нативный
   эндпоинт generativelanguage.googleapis.com, модель семейства 2.x-flash,
   инструмент google_search — поиск Google для свежих новостей), записываем
   текст и источники в лист и показываем.
3. Неудачная попытка в этой сессии повторно не запускается (флаг в
   session_state); вручную можно пересобрать кнопкой «Пересобрать обзор».
4. Выходные и праздники: показываем последний сохранённый обзор с явной
   пометкой его даты.

Ключи нового формата (AQ.*, выдаваемые AI Studio с 2026 г.) работают на
нативном эндпоинте через заголовок `x-goog-api-key` или параметр `?key=`;
Bearer для них не используется. При HTTP 401/403 первым делом стоит
пересоздать ключ в AI Studio (удалив старые) — известная проблема rollout'а.

Модели: поколение 2.x выведено из эксплуатации (2.0-flash выключен,
2.5-flash с 01.12.2026 автонаправляется на 3.5-flash-lite, 2.5-flash-lite
закрыт для новых пользователей), поэтому очередь моделей — из актуальных:
gemini-4-hydrogen → gemini-3.5-flash-lite → 3.6/3.8-flash → 3.1-flash-lite
→ алиас gemini-flash-latest. Каверзный момент: на страницах моделей Google
указано, что поиск (grounding) может быть недоступен на бесплатном тарифе
для моделей 3+ (5000 бесплатных поисков в месяц даются при включённом
биллинге проекта; при 1 обзоре в день — ~22 поиска в месяц — списаний нет).
Если поиск не работает на бесплатном ключе, это проявится ошибкой —
модуль покажет точный её текст и подсказку.

Ключ хранится в секретах Streamlit (`gemini_api_key`). Бесплатного тарифа
хватает с большим запасом: ~1 вызов в рабочий день (~22 в месяц) при
лимитах free tier в сотни запросов в день.
"""
from __future__ import annotations

import datetime as dt

import requests
import streamlit as st

from utils import sheets_db

# ---------------- настройки блока -----------------------------------------
SHEET_TAB = "market_daily"     # лист в общей Google-таблице
SHEET_HEADERS = ["date", "created_at", "summary", "sources"]

TZ_CN = dt.timezone(dt.timedelta(hours=8))  # Пекин: определяет «сегодня»
GENERATE_AFTER_BJT_HOUR = 16  # собирать обзор только после этого часа по
                              # Пекину (рынок закрывается в 15:00); до этого
                              # показывается предыдущий торговый день
READ_TTL = 300                # сек: как часто перечитывать лист

RU_WEEKDAYS = ["понедельник", "вторник", "среда", "четверг",
               "пятница", "суббота", "воскресенье"]

# Модели пробуются по очереди (первая успешная запоминается на сессию).
# Состав на декабрь 2026 по официальной странице моделей Google:
# - gemini-2.0-flash выключен (Shut down);
# - gemini-2.5-flash deprecated: с 01.12.2026 запросы автонаправляются на
#   gemini-3.5-flash-lite, а сам выбор 2.5 в AI Studio недоступен;
# - gemini-2.5-flash-lite подаётся, но закрыт для новых пользователей;
# - для новых проектов Google рекомендует gemini-4-hydrogen или
#   gemini-3.5-flash-lite — они и идут первыми.
GEMINI_MODELS = [
    "gemini-4-hydrogen",     # текущее поколение, «доступно всем ярусам»
    "gemini-3.5-flash-lite", # рекомендованная замена 2.5-flash, дешёвая
    "gemini-3.6-flash",     # стабильные предыдущие поколения flash
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite",
    "gemini-flash-latest",   # алиас «актуальный flash» — запасной вариант
]
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "{model}:generateContent")
GEMINI_TIMEOUT = 120          # сек: поиск + размышления могут идти долго
MAX_OUTPUT_TOKENS = 16384    # «размышления» модели тоже занимают лимит

PROMPT_TMPL = (
    "Сегодня {date_ru} ({weekday_ru}), пекинское время {time}. "
    "С помощью поиска Google собери краткий обзор материкового китайского "
    "фондового рынка (акции A-shares) за сегодня.\n"
    "Если сегодня торгов не было (выходной или праздник в КНР) — коротко "
    "укажи это и сделай обзор последнего завершённого торгового дня, "
    "обязательно назвав его дату.\n"
    "Покрой: 1) динамику ключевых индексов (CSI 300, SSE Composite, "
    "ChiNext, STAR 50) с процентами, если они есть в источниках; "
    "2) главные новости и драйверы, повлиявшие на рынок (политика, "
    "регуляторы, макроданные, внешние рынки); 3) заметные секторы дня.\n"
    "Требования: по-русски; 5-7 предложений; плотный фактический текст без "
    "вводных фраз и маркетинга; только факты, найденные поиском; если "
    "каких-то данных нет — просто не упоминай их."
)

# текст последней ошибки генерации (для отладки кнопкой «Пересобрать»)
_LAST_ERROR: list = [""]

# флаг в session_state: неудачная попытка за сегодня (ключ = дата)
FAIL_FLAG = "md_fail_date"
# запомненная рабочая модель сессии
MODEL_FLAG = "md_working_model"


# ---------------- секреты и время -----------------------------------------
def _get_api_key() -> str:
    """Ключ Gemini из секретов Streamlit (пустая строка, если не задан).
    Подходит любой формат: старый AIza… и новый AQ.… — код не проверяет
    префикс."""
    try:
        val = st.secrets["gemini_api_key"]
        return str(val).strip() if val is not None else ""
    except Exception:
        return ""


def _now_cn() -> dt.datetime:
    return dt.datetime.now(TZ_CN)


def _is_workday(d) -> bool:
    """Пн-Пт по пекинскому календарю. Праздники КНР не отслеживаются:
    в праздничный день модель честно напишет, что торгов не было."""
    return d.weekday() < 5


def _norm_date(value: str) -> str:
    """Приводит значение ячейки с датой к 'YYYY-MM-DD' — страховка от
    того, что Sheets мог распарсить дату в другом формате."""
    s = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%d.%m.%Y", "%d.%m.%y"):
        try:
            return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def _fmt_date(date_str: str) -> str:
    """'2025-11-28' -> 'пятница, 28.11'."""
    try:
        d = dt.datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return date_str or "—"
    return f"{RU_WEEKDAYS[d.weekday()]}, {d.day:02d}.{d.month:02d}"


def _build_prompt() -> str:
    now = _now_cn()
    return PROMPT_TMPL.format(
        date_ru=now.strftime("%d.%m.%Y"),
        weekday_ru=RU_WEEKDAYS[now.weekday()],
        time=now.strftime("%H:%M"),
    )


# ---------------- вызов Gemini (нативный эндпоинт) ------------------------
def _parse_gemini_response(data: dict):
    """Текст + источники из ответа generateContent с google_search.
    Части с пометкой thought (размышления) в текст не попадают."""
    cand = (data.get("candidates") or [{}])[0]
    parts = ((cand.get("content") or {}).get("parts")) or []
    text = "\n".join(p.get("text", "") for p in parts
                     if not p.get("thought")).strip()
    if not text:
        raise ValueError("пустой ответ модели "
                          f"(finishReason={cand.get('finishReason', '—')})")
    sources = []
    for chunk in (cand.get("groundingMetadata") or {}).get("groundingChunks") or []:
        web = chunk.get("web") or {}
        uri = (web.get("uri") or "").strip()
        if uri:
            title = (web.get("title") or web.get("domain") or uri).strip()
            sources.append(f"{title}|{uri}")
    return text, _dedupe(sources)


def _dedupe(items: list, cap: int = 8) -> list:
    seen, out = set(), []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return out[:cap]


def _gemini_request(api_key: str, model: str):
    """Один вызов generateContent с google_search. Ключ передаётся
    заголовком x-goog-api-key; при ошибках авторизации (в т.ч. 400
    «API key not valid», наблюдаемом для невалидных ключей) пробуем ещё
    вариант ?key= — оба способа документированы и работают с ключами
    нового формата AQ.*."""
    payload = {
        "contents": [{"role": "user", "parts": [{"text": _build_prompt()}]}],
        "tools": [{"google_search": {}}],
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
            continue  # возможно, ключ ждёт другой способ передачи
        raise RuntimeError(last_err)
    raise RuntimeError(last_err)


def _auth_problem_hint() -> str:
    """Подсказка, если последняя ошибка похожа на проблему с ключом."""
    err = _LAST_ERROR[0].lower()
    markers = ("api key not valid", "invalid authentication credentials",
               "access_token_type_unsupported", "http 401", "http 403")
    if any(m in err for m in markers):
        return (" Похоже, проблема с ключом: пересоздайте его в Google AI "
                "Studio (удалив старые ключи) и замените gemini_api_key в "
                "секретах приложения.")
    return ""


def _grounding_problem_hint() -> str:
    """Подсказка, если последняя ошибка похожа на недоступность
    веб-поиска (google_search) — по страницам моделей Google поиск может
    быть недоступен на бесплатном тарифе для моделей 3+ (в бесплатных
    5 000 поисков/мес идёт с включённым биллингом проекта)."""
    err = _LAST_ERROR[0].lower()
    tool_markers = ("google_search", "grounding", "tool")
    avail_markers = ("not available", "not supported", "unavailable",
                     "unabled", "permission", "billing")
    if any(t in err for t in tool_markers) and any(a in err for a in avail_markers):
        return (" Похоже, поиск (google_search) недоступен для вашего "
                "тарифа: на бесплатном плане Google ограничивает grounding "
                "у моделей 3+ (5 000 бесплатных поисков в месяц даются при "
                "включённом биллинге проекта). Вариант: включить биллинг в "
                "Google Cloud — при одном обзоре в день (~22 поиска в месяц) "
                "фактических списаний не будет.")
    return ""


def _problem_hints() -> str:
    return _auth_problem_hint() + _grounding_problem_hint()


def _generate():
    """Одна попытка собрать обзор: модели из GEMINI_MODELS по очереди
    (первая успешная запоминается на сессию). Возвращает (текст, источники)
    или None; причина — в _LAST_ERROR."""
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
            result = _gemini_request(api_key, model)
        except Exception as e:
            errors.append(f"{model}: {e}")
            continue
        st.session_state[MODEL_FLAG] = model
        return result
    _LAST_ERROR[0] = "; ".join(errors) or "не найдено ни одной модели"
    return None


# ---------------- работа с листом market_daily ----------------------------
@st.cache_data(ttl=READ_TTL, show_spinner=False)
def _read_rows() -> list:
    """Читает лист market_daily; при отсутствии создаёт его со шапкой."""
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
    """Добавляет строку сегодняшнего обзора в лист market_daily."""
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
    """Удаляет строки обзора за указанную дату (для принудительной
    пересборки). Удаляем снизу вверх, чтобы номера строк не смещались."""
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
    """Последняя непустая строка за указанную дату."""
    row = None
    for r in rows:
        if r.get("date") == date_str and r.get("summary"):
            row = r
    return row


def _latest_row(rows: list):
    """Самая свежая непустая строка (фолбэк на выходные/сбои)."""
    for r in reversed(rows):
        if r.get("summary"):
            return r
    return None


# ---------------- отрисовка блока ------------------------------------------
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
    """Рисует блок «Обзор рынка Китая» внизу главной страницы."""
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
            "закрытия торгов собирается Gemini с поиском Google и "
            "сохраняется в лист market_daily."
        )

        # --- генерация: ровно один вызов в рабочий день ---
        if (row is None and api_key and not failed_today
                and _is_workday(now) and now.hour >= GENERATE_AFTER_BJT_HOUR):
            with st.spinner(
                    "Собираю сегодняшний обзор рынка (Gemini + поиск, ~10-40 с)…"):
                result = _generate()
            if result is not None:
                _read_rows.clear()
                fresh = _row_for(_read_rows(), today_str)
                if fresh is not None:
                    row = fresh  # другой визит уже собрал — не дублируем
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

        # --- фолбэк на последний сохранённый обзор ---
        if row is None:
            row = _latest_row(rows)
            if row is not None:
                if generated_failed or failed_today:
                    reason = ("Сегодняшний обзор собрать не удалось "
                              f"({_LAST_ERROR[0][:160]})" if generated_failed
                              else "Сегодняшний обзор собрать не удалось")
                elif _is_workday(now) and now.hour < GENERATE_AFTER_BJT_HOUR:
                    reason = (f"Сегодняшний обзор соберётся после закрытия рынка "
                              f"(после {GENERATE_AFTER_BJT_HOUR}:00 по Пекину)")
                else:
                    reason = "Обзора за сегодня нет"
                st.caption(f"{reason} — показан предыдущий "
                           f"({_fmt_date(row['date'])}).")

        if row is not None and row.get("summary"):
            _render_text(row["summary"])
            _render_sources(row.get("sources", ""))
            st.caption(
                f"Собрано Gemini {row.get('created_at', '')} (Пекин). Текст "
                "можно поправить прямо в листе market_daily — изменения "
                "появятся здесь в течение нескольких минут."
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

        # --- ручное управление ---
        with st.expander("Управление обзором"):
            if api_key:
                st.caption(
                    "Кнопка удаляет сегодняшнюю строку в market_daily и "
                    "собирает обзор заново (один вызов Gemini)."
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
