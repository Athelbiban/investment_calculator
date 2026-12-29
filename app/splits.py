"""Автоматическое определение сплитов по корпоративным действиям брокера.

Источник событий — ``securities_move.csv`` (раздел «Движение ЦБ, не связанное
с исполнением сделок»). Ручной запасной вариант — ``manual_splits.csv``.
"""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from collections.abc import Iterable, Mapping

import pandas as pd


MANUAL_SPLIT_COLUMNS = ['ticker', 'date', 'ratio', 'comment']
DETECTED_SPLIT_COLUMNS = ['ticker', 'date', 'ratio']

# Шаблон manual_splits.csv. Даты — даты конвертаций из отчётов брокера.
DEFAULT_MANUAL_SPLITS: tuple[tuple[str, str, int, str], ...] = (
    ('SBMX', '2021-06-07', 100, '2 -> 200; дата из отчёта'),
    ('FXDE', '2021-09-09', 100, '1 -> 100; дата из отчёта'),
    ('FXRL', '2021-10-07', 100, '1 -> 100; дата из отчёта'),
    ('FXUS', '2021-10-07', 100, '3 -> 300; дата из отчёта'),
    ('FXGD', '2022-02-03', 10, '2 -> 20; дата из отчёта'),
    ('FXRU', '2022-02-03', 10, '3 -> 30; дата из отчёта'),
    ('T', '2026-04-16', 10, '4 -> 40; дата из отчёта'),
)

_OLD_CODE_SUFFIX = re.compile(r'_old\d*$', re.IGNORECASE)


@dataclass(frozen=True)
class SplitEvent:
    ticker: str
    date: date
    ratio: int


@dataclass(frozen=True)
class SplitIssue:
    """Проблема/подсказка, которую надо показать пользователю как warning."""

    reason: str
    ticker: str | None = None
    date: date | None = None
    period_start: date | None = None
    raw_code: str | None = None
    raw_name: str | None = None

    def subject(self) -> str:
        parts: list[str] = []
        if self.ticker:
            parts.append(self.ticker)
        for value in (self.raw_code, self.raw_name):
            if value and value not in parts:
                parts.append(value)
        return ' / '.join(parts) if parts else 'неизвестная бумага'

    def format(self, manual_path: str | Path | None = None) -> str:
        when = ''
        if self.period_start and self.date:
            when = (
                f' за период {self.period_start:%d.%m.%Y}–{self.date:%d.%m.%Y}'
                f' (отчётная дата {self.date:%d.%m.%Y})'
            )
        elif self.date:
            when = f' на {self.date:%d.%m.%Y}'
        message = (
            f'Не удалось применить сплит {self.subject()}{when}: {self.reason}. '
            'Количество и средняя цена этой бумаги могут быть неверны.'
        )
        if manual_path:
            message += (
                ' Проверьте securities_move.csv или добавьте событие в '
                f'{manual_path}.'
            )
        return message


@dataclass
class SplitMergeResult:
    events: list[SplitEvent]
    manual_only: list[SplitEvent]
    overrides: list[tuple[SplitEvent, SplitEvent]]  # (авто, ручной)
    resolved_issues: list[tuple[SplitIssue, SplitEvent]]
    unresolved_issues: list[SplitIssue]


def _clean(value: object) -> str:
    if value is None:
        return ''
    try:
        if pd.isna(value):
            return ''
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _known_map(known_tickers: Iterable[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for value in known_tickers:
        ticker = _clean(value)
        if ticker:
            result[ticker.upper()] = ticker
    return result


def _isin_map(isin_to_ticker: Mapping[str, str] | None) -> dict[str, str]:
    if not isin_to_ticker:
        return {}
    return {
        _clean(isin).upper(): _clean(ticker)
        for isin, ticker in isin_to_ticker.items()
        if _clean(isin) and _clean(ticker)
    }


def _resolve_ticker(
    raw_code: object,
    raw_name: object,
    known: Mapping[str, str],
    isin_to_ticker: Mapping[str, str],
) -> str | None:
    """Пытается сопоставить строку движения с тикером из сделок."""
    code = _clean(raw_code)
    name = _clean(raw_name)
    candidates: list[str] = []

    if code:
        upper = code.upper()
        if upper in known:
            candidates.append(known[upper])
        mapped = isin_to_ticker.get(upper)
        if mapped:
            candidates.append(mapped)
        stripped = _OLD_CODE_SUFFIX.sub('', code).upper()
        if stripped in known:
            candidates.append(known[stripped])

    if name:
        first_token = name.split()[0].upper()
        if first_token in known:
            candidates.append(known[first_token])
        for upper_code, ticker in known.items():
            if name.upper() == upper_code or name.upper().startswith(upper_code + ' '):
                candidates.append(ticker)

    for candidate in candidates:
        mapped = known.get(candidate.upper())
        if mapped:
            return mapped
    return None


def _to_date(value: object) -> date | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    parsed = pd.to_datetime(value, dayfirst=True, errors='coerce')
    if pd.isna(parsed):
        return None
    return parsed.date()


def _parse_manual_date(value: object) -> date | None:
    text = _clean(value)
    for fmt in ('%Y-%m-%d', '%d.%m.%Y'):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _ratio_as_int(value: object) -> int | None:
    text = _clean(value).replace(',', '.')
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if not math.isfinite(number) or number <= 1 or not number.is_integer():
        return None
    return int(number)


def detect_splits(
    securities_move: pd.DataFrame | None,
    known_tickers: Iterable[str],
    isin_to_ticker: Mapping[str, str] | None = None,
) -> tuple[list[SplitEvent], list[SplitIssue]]:
    """Определяет сплиты по «Конвертация ЦБ» и связанным «Перевод ЦБ».

    Возвращает события и проблемы, которые должен залогировать вызывающий код.
    """
    known = _known_map(known_tickers)
    isin_map = _isin_map(isin_to_ticker)
    if securities_move is None or securities_move.empty:
        return [], []

    required = {
        'Дата операции', 'Наименование ЦБ', 'Код ЦБ', 'Вид',
        'Количество, шт', 'Дата приобретения',
    }
    missing = required - set(securities_move.columns)
    if missing:
        return [], [SplitIssue(
            reason='в securities_move.csv нет колонок: '
                   + ', '.join(sorted(missing)),
        )]

    df = securities_move.drop_duplicates().copy()
    df['_date'] = pd.to_datetime(df['Дата операции'], dayfirst=True, errors='coerce')
    df['_qty'] = pd.to_numeric(df['Количество, шт'], errors='coerce')
    df['_acquired'] = pd.to_datetime(
        df['Дата приобретения'], dayfirst=True, errors='coerce'
    )
    df['_kind'] = df['Вид'].astype('string').str.strip()
    df['_ticker'] = [
        _resolve_ticker(code, name, known, isin_map)
        for code, name in zip(df['Код ЦБ'], df['Наименование ЦБ'])
    ]

    issues: list[SplitIssue] = []
    conversions = df[
        df['_kind'].eq('Конвертация ЦБ')
        & df['_date'].notna()
        & df['_qty'].notna()
        & (df['_qty'] > 0)
    ]

    unresolved = conversions[conversions['_ticker'].isna()]
    for (event_date, raw_code, raw_name), _ in unresolved.groupby(
        ['_date', 'Код ЦБ', 'Наименование ЦБ'], dropna=False
    ):
        issues.append(SplitIssue(
            reason='не удалось сопоставить бумагу с тикером из сделок '
                   '(нет в справочнике/среди тикеров)',
            date=_to_date(event_date),
            raw_code=_clean(raw_code) or None,
            raw_name=_clean(raw_name) or None,
        ))

    events: list[SplitEvent] = []
    resolved_conversions = conversions[conversions['_ticker'].notna()]
    for (event_date, ticker), group in resolved_conversions.groupby(
        ['_date', '_ticker'], sort=True
    ):
        if event_date is None or pd.isna(event_date):
            continue
        event_day = _to_date(event_date)
        if event_day is None:
            continue

        quantities = [float(q) for q in group['_qty'] if pd.notna(q)]
        if not quantities:
            continue
        old_from_conversion = sum(quantities)

        transfers = df[
            df['_kind'].eq('Перевод ЦБ')
            & df['_date'].eq(event_date)
            & df['_ticker'].eq(ticker)
            & df['_acquired'].notna()
            & df['_qty'].notna()
        ]
        new_from_transfer = float(transfers['_qty'].sum())

        ratio: int | None = None
        if new_from_transfer > 0:
            raw_ratio = new_from_transfer / old_from_conversion
            if raw_ratio == 1:
                continue
            if raw_ratio < 1:
                issues.append(SplitIssue(
                    reason=(
                        'обратный сплит (старых бумаг больше, чем новых) '
                        'пока не поддерживается; '
                        f'старых {old_from_conversion:g}, новых {new_from_transfer:g}'
                    ),
                    ticker=ticker, date=event_day,
                ))
                continue
            rounded = round(raw_ratio)
            if abs(raw_ratio - rounded) > 1e-9:
                issues.append(SplitIssue(
                    reason=(
                        'нецелый коэффициент '
                        f'{raw_ratio:g} (старых {old_from_conversion:g}, '
                        f'новых {new_from_transfer:g})'
                    ),
                    ticker=ticker, date=event_day,
                ))
                continue
            ratio = int(rounded) if rounded > 1 else None
        else:
            # Новые бумаги не пришли отдельным «Переводом ЦБ»: например T,
            # у которого обе строки — «Конвертация ЦБ» с одним ISIN.
            candidates: set[int] = set()
            for new_candidate in {round(q) for q in quantities}:
                old_candidate = old_from_conversion - new_candidate
                if old_candidate <= 0:
                    continue
                raw_ratio = new_candidate / old_candidate
                rounded = round(raw_ratio)
                if raw_ratio > 1 and abs(raw_ratio - rounded) <= 1e-9:
                    candidates.add(int(rounded))
            if len(candidates) == 1:
                ratio = next(iter(candidates))
            elif len(candidates) > 1:
                issues.append(SplitIssue(
                    reason=(
                        'неоднозначный коэффициент, возможные варианты: '
                        + ', '.join(f'×{r}' for r in sorted(candidates))
                    ),
                    ticker=ticker, date=event_day,
                ))
                continue
            else:
                issues.append(SplitIssue(
                    reason=(
                        'не удалось однозначно определить коэффициент; '
                        'количества в «Конвертация ЦБ»: '
                        + ', '.join(f'{q:g}' for q in quantities)
                    ),
                    ticker=ticker, date=event_day,
                ))
                continue

        if ratio is not None and ratio > 1:
            events.append(SplitEvent(ticker=ticker, date=event_day, ratio=ratio))

    events = sorted(
        {(e.ticker, e.date, e.ratio): e for e in events}.values(),
        key=lambda e: (e.date, e.ticker),
    )
    return events, issues


def ensure_manual_splits_file(path: str | Path) -> bool:
    """Создаёт заполненный шаблон manual_splits.csv, если файла ещё нет.

    Возвращает True, если файл был создан.
    """
    file_path = Path(path)
    if file_path.exists():
        return False
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(MANUAL_SPLIT_COLUMNS)
        writer.writerows(DEFAULT_MANUAL_SPLITS)
    return True


def load_manual_splits(
    path: str | Path,
    known_tickers: Iterable[str] = (),
    isin_to_ticker: Mapping[str, str] | None = None,
) -> tuple[list[SplitEvent], list[SplitIssue]]:
    """Читает ручные сплиты. Ошибки возвращаются отдельно — не роняют расчёт."""
    file_path = Path(path)
    if not file_path.exists():
        return [], []

    known = _known_map(known_tickers)
    isin_map = _isin_map(isin_to_ticker)
    events_by_key: dict[tuple[str, date], set[int]] = {}
    issues: list[SplitIssue] = []

    with file_path.open('r', encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        fieldnames = [name.strip().lower() for name in reader.fieldnames or [] if name]
        missing = {'ticker', 'date', 'ratio'} - set(fieldnames)
        if missing:
            return [], [SplitIssue(
                reason='в manual_splits.csv нет колонок: '
                       + ', '.join(sorted(missing)),
            )]
        for row in reader:
            line = reader.line_num
            data = {
                (key or '').strip().lower(): value
                for key, value in row.items()
            }
            ticker_text = _clean(data.get('ticker'))
            if not ticker_text or ticker_text.startswith('#'):
                continue

            raw_ticker = ticker_text
            ticker = isin_map.get(ticker_text.upper(), ticker_text)
            if ticker.upper() in known:
                ticker = known[ticker.upper()]
            elif ticker.upper() not in known:
                issues.append(SplitIssue(
                    reason=(
                        f'строка {line}: тикер {raw_ticker!r} не найден '
                        'среди бумаг в сделках'
                    ),
                    date=None, ticker=raw_ticker,
                ))
                continue

            event_date = _parse_manual_date(data.get('date'))
            if event_date is None:
                issues.append(SplitIssue(
                    reason=(
                        f'строка {line}: некорректная дата {data.get("date")!r} '
                        '(ожидается YYYY-MM-DD)'
                    ),
                    ticker=ticker,
                ))
                continue

            ratio = _ratio_as_int(data.get('ratio'))
            if ratio is None:
                issues.append(SplitIssue(
                    reason=(
                        f'строка {line}: коэффициент {data.get("ratio")!r} '
                        'должен быть целым числом больше 1'
                    ),
                    ticker=ticker, date=event_date,
                ))
                continue

            events_by_key.setdefault((ticker, event_date), set()).add(ratio)

    events: list[SplitEvent] = []
    for (ticker, event_date), ratios in sorted(
        events_by_key.items(), key=lambda item: (item[0][1], item[0][0])
    ):
        if len(ratios) > 1:
            issues.append(SplitIssue(
                reason=(
                    'противоречивые ручные записи на одну дату: '
                    + ', '.join(f'×{r}' for r in sorted(ratios))
                    + '; все они пропущены'
                ),
                ticker=ticker, date=event_date,
            ))
            continue
        events.append(SplitEvent(ticker=ticker, date=event_date, ratio=next(iter(ratios))))
    return events, issues


def _manual_matches_issue(issue: SplitIssue, event: SplitEvent) -> bool:
    if issue.date is not None and event.date != issue.date:
        return False
    if issue.ticker:
        return event.ticker == issue.ticker

    ticker_upper = event.ticker.upper()
    for raw in (issue.raw_code, issue.raw_name):
        raw_text = _clean(raw).upper()
        if not raw_text:
            continue
        if (
            raw_text == ticker_upper
            or raw_text.startswith(ticker_upper + ' ')
            or raw_text.startswith(ticker_upper + '_')
        ):
            return True
    return False


def merge_split_events(
    auto_events: Iterable[SplitEvent],
    manual_events: Iterable[SplitEvent],
    auto_issues: Iterable[SplitIssue] = (),
) -> SplitMergeResult:
    """Объединяет автоматические и ручные события.

    Ручное событие с тем же (ticker, date) перекрывает автоматическое.
    Проблема автоопределения считается снятой, если для неё есть ручное событие.
    """
    auto_list = list(auto_events)
    manual_list = list(manual_events)
    auto_map = {(e.ticker, e.date): e for e in auto_list}
    manual_map = {(e.ticker, e.date): e for e in manual_list}

    resolved: list[tuple[SplitIssue, SplitEvent]] = []
    unresolved: list[SplitIssue] = []
    resolved_keys: set[tuple[str, date]] = set()
    for issue in auto_issues:
        match = next(
            (e for e in manual_list if _manual_matches_issue(issue, e)),
            None,
        )
        if match is None and issue.ticker is None and issue.date is not None:
            same_day = [e for e in manual_list if e.date == issue.date]
            if len(same_day) == 1:
                match = same_day[0]
        if match is None:
            unresolved.append(issue)
        else:
            resolved.append((issue, match))
            resolved_keys.add((match.ticker, match.date))

    effective: dict[tuple[str, date], SplitEvent] = dict(auto_map)
    manual_only: list[SplitEvent] = []
    overrides: list[tuple[SplitEvent, SplitEvent]] = []

    for key, manual_event in manual_map.items():
        auto_event = auto_map.get(key)
        if auto_event is not None:
            if auto_event.ratio != manual_event.ratio:
                overrides.append((auto_event, manual_event))
                effective[key] = manual_event
        else:
            effective[key] = manual_event
            if key not in resolved_keys:
                manual_only.append(manual_event)

    return SplitMergeResult(
        events=sorted(effective.values(), key=lambda e: (e.date, e.ticker)),
        manual_only=sorted(manual_only, key=lambda e: (e.date, e.ticker)),
        overrides=overrides,
        resolved_issues=resolved,
        unresolved_issues=unresolved,
    )


def write_detected_splits(events: Iterable[SplitEvent], path: str | Path) -> None:
    """Сохраняет автоматически найденные события для просмотра пользователем."""
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open('w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(DETECTED_SPLIT_COLUMNS)
        for event in sorted(events, key=lambda e: (e.date, e.ticker)):
            writer.writerow([event.ticker, event.date.isoformat(), event.ratio])


def build_isin_to_ticker(
    reference: pd.DataFrame | None,
    known_tickers: Iterable[str],
) -> dict[str, str]:
    """Строит ISIN → тикер по «Справочнику Ценных Бумаг» из отчётов."""
    if reference is None or reference.empty:
        return {}
    required = {'Код', 'ISIN ценной бумаги'}
    if not required.issubset(reference.columns):
        return {}

    known = _known_map(known_tickers)
    result: dict[str, str] = {}
    for code_value, isin_value in zip(
        reference['Код'], reference['ISIN ценной бумаги']
    ):
        code = _clean(code_value)
        isin = _clean(isin_value).upper()
        if not code or not isin:
            continue
        ticker = known.get(code.upper())
        if ticker:
            result[isin] = ticker
    return result


def _snapshot_quantities(
    transactions: pd.DataFrame,
    events_by_ticker: Mapping[str, list[SplitEvent]],
    ticker: str,
    cutoff: date,
) -> float:
    """Количество бумаги на дату с учётом уже известных сплитов.

    Сделка попадает в расчёт по дате расчётов (когда бумаги зачислены), а
    коэффициент сплита определяется по дате заключения — так же, как в
    ``apply_splits_and_replacements``.
    """
    rows = transactions[
        transactions['Код'].eq(ticker)
        & (transactions['Дата расчетов'] <= pd.Timestamp(cutoff))
    ]
    if rows.empty:
        return 0.0

    ticker_events = [
        event for event in events_by_ticker.get(ticker, [])
        if event.date <= cutoff
    ]
    total = 0.0
    for row in rows[['Количество', 'Вид', 'Дата заключения']].itertuples(
        index=False, name=None
    ):
        qty_value, kind, conclusion_date = row
        qty = float(qty_value)
        if kind != 'Покупка':
            qty = -qty
        signed_qty = qty
        for event in ticker_events:
            if conclusion_date.date() < event.date:
                signed_qty *= event.ratio
        total += signed_qty
    return total


def reconcile_holdings(
    portfolio_history: pd.DataFrame | None,
    transactions_base: pd.DataFrame,
    effective_events: Iterable[SplitEvent],
    isin_to_ticker: Mapping[str, str],
    bond_tickers: Iterable[str] = (),
) -> list[SplitIssue]:
    """Сверяет расчётные остатки с отчётами брокера и возвращает подсказки.

    Подсказки никогда не применяются автоматически — только warning.
    Для одной отчётной даты берётся отчёт с самым длинным периодом, чтобы
    не суммировать перекрывающиеся месячные и дневные снимки.
    """
    if portfolio_history is None or portfolio_history.empty:
        return []
    required = {
        'Файл', 'Начало периода', 'Конец периода', 'ISIN ценной бумаги',
        'Количество начало', 'Количество конец',
    }
    if not required.issubset(portfolio_history.columns):
        return []

    h = portfolio_history.copy()
    h['_period_start'] = pd.to_datetime(
        h['Начало периода'], dayfirst=True, errors='coerce'
    )
    h['_period_end'] = pd.to_datetime(
        h['Конец периода'], dayfirst=True, errors='coerce'
    )
    h['_start'] = pd.to_numeric(
        h['Количество начало'].astype(str).str.replace(' ', '').str.replace(',', '.'),
        errors='coerce',
    )
    h['_end'] = pd.to_numeric(
        h['Количество конец'].astype(str).str.replace(' ', '').str.replace(',', '.'),
        errors='coerce',
    )
    h = h.dropna(subset=['_period_start', '_period_end', '_start', '_end'])
    if h.empty:
        return []

    # На одну дату окончания выбираем отчёт с самым ранним началом периода.
    chosen = (
        h.sort_values(['_period_end', '_period_start', 'Файл'])
        .drop_duplicates('_period_end', keep='first')[
            ['_period_end', 'Файл', '_period_start']
        ]
    )
    h = h.merge(chosen, on=['_period_end', 'Файл'], how='inner', suffixes=('', '_chosen'))

    h['_ticker'] = h['ISIN ценной бумаги'].astype(str).str.strip().str.upper().map(
        {str(k).upper(): v for k, v in isin_to_ticker.items()}
    )
    h = h.dropna(subset=['_ticker'])
    if h.empty:
        return []

    grouped = h.groupby(
        ['_period_end', '_period_start_chosen', '_ticker'], as_index=False
    ).agg(
        qty_start=('_start', 'sum'),
        qty_end=('_end', 'sum'),
    )

    bond_set = {str(t).strip() for t in bond_tickers}
    events_by_ticker: dict[str, list[SplitEvent]] = {}
    for event in effective_events:
        events_by_ticker.setdefault(event.ticker, []).append(event)

    transactions = transactions_base.copy()
    transactions['Дата расчетов'] = pd.to_datetime(
        transactions['Дата расчетов'], errors='coerce'
    )
    transactions['Дата заключения'] = pd.to_datetime(
        transactions['Дата заключения'], errors='coerce'
    )

    issues: list[SplitIssue] = []
    for row in grouped.itertuples(index=False, name=None):
        period_end_ts, period_start_ts, ticker_value, start_value, end_value = row
        ticker = str(ticker_value)
        if ticker in bond_set or ticker.startswith(('RU', 'SU')):
            continue
        period_end = period_end_ts.date()
        period_start = period_start_ts.date()
        reported_end = float(end_value)
        expected_end = _snapshot_quantities(
            transactions, events_by_ticker, ticker, period_end
        )
        if abs(expected_end - reported_end) <= 1e-6:
            continue

        # Пробуем оценить коэффициент пропущенного сплита.  Сделки внутри
        # периода уже должны быть в новых бумагах, поэтому вычитаем их
        # нетто-количество (по дате расчётов) из отчётного остатка.
        period_tx = transactions[
            transactions['Код'].eq(ticker)
            & (transactions['Дата расчетов'] > pd.Timestamp(period_start))
            & (transactions['Дата расчетов'] <= pd.Timestamp(period_end))
        ]
        net_trades = 0.0
        for tx in period_tx.itertuples(index=False):
            qty = float(tx.Количество)
            net_trades += qty if tx.Вид == 'Покупка' else -qty

        start_qty = float(start_value)
        candidate: int | None = None
        if start_qty > 0:
            raw_ratio = (reported_end - net_trades) / start_qty
            rounded = round(raw_ratio)
            if raw_ratio > 1 and abs(raw_ratio - rounded) <= 1e-6:
                candidate = int(rounded)
        if candidate is None and expected_end > 0:
            # Например, в день конвертации отчёт может показать начало
            # периода уже с нулём старых бумаг (FXDE/FXRL/FXUS).
            raw_ratio = reported_end / expected_end
            rounded = round(raw_ratio)
            if raw_ratio > 1 and abs(raw_ratio - rounded) <= 1e-6:
                candidate = int(rounded)

        if candidate is None:
            continue
        issues.append(SplitIssue(
            reason=(
                f'возможен неучтённый сплит ×{candidate} '
                f'(в отчёте {reported_end:g}, расчётно {expected_end:g})'
            ),
            ticker=ticker,
            date=period_end,
            period_start=period_start,
        ))
    return issues
