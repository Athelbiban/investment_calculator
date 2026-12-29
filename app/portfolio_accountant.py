import logging
from datetime import date
from pathlib import Path

import pandas as pd
from app.config import (
    CSV_PORTFOLIO,
    CSV_PORTFOLIO_HISTORY,
    CSV_SECURITIES_MOVE,
    CSV_SECURITIES_REFERENCE,
    CSV_TRANSACTIONS,
    DETECTED_SPLITS_FILE,
    MANUAL_SPLITS_FILE,
)
from app.fx_rates import ExchangeRates, get_cbr_rates, normalize_currency
from app.moex_client import MoexClient
from app.portfolio_calculator import (
    apply_splits_and_replacements,
    bond_clean_price_rub,
    calculate_stock_metrics,
    get_rounding_precision,
)
from app.splits import (
    build_isin_to_ticker,
    detect_splits,
    ensure_manual_splits_file,
    load_manual_splits,
    merge_split_events,
    reconcile_holdings,
    write_detected_splits,
)


logger = logging.getLogger('InvestmentCalculator')


def _read_csv_if_exists(path: str | Path) -> pd.DataFrame | None:
    """Читает необязательный CSV; отсутствие/пустой файл — это None."""
    file_path = Path(path)
    if not file_path.exists():
        return None
    try:
        return pd.read_csv(file_path)
    except pd.errors.EmptyDataError:
        return None


def select_executed_transactions(transactions: pd.DataFrame) -> pd.DataFrame:
    """
    Отбирает исполненные сделки по номеру сделки.

    Брокер отдаёт одну и ту же операцию в разных стадиях обработки: например, 'ЗО' (заявка),
    'ЗИ' и 'И' (исполнение). Если по номеру сделки есть строка со статусом 'И', оставляем её,
    иначе - со статусом 'ЗИ'. Хронологический порядок входного DataFrame сохраняется.
    """

    executed = transactions[transactions['Статус'].isin(['И', 'ЗИ'])]
    priority = executed['Статус'].map({'И': 0, 'ЗИ': 1})
    best_priority = priority.groupby(executed['Номер сделки']).transform('min')
    executed = executed[priority == best_priority]
    return executed.drop_duplicates('Номер сделки', keep='first')


def build_portfolio() -> None:
    """Рассчитывает портфель по транзакциям из transactions.csv в portfolio.csv.

    Все стоимостные показатели портфеля — в рублях. Цены облигаций с MOEX
    приходят в процентах от номинала, поэтому перед сравнением со средней
    ценой входа они переводятся в рубли по номиналу и курсу ЦБ РФ.
    """

    # 1. Чтение и подготовка транзакций
    transactions = pd.read_csv(CSV_TRANSACTIONS)
    transactions = transactions.drop_duplicates(['Дата заключения', 'Время заключения', 'Статус', 'Номер сделки'])

    transactions['Дата заключения'] = pd.to_datetime(
        transactions['Дата заключения'] + ' ' + transactions['Время заключения'],
        dayfirst=True
    )
    transactions['Дата расчетов'] = pd.to_datetime(transactions['Дата расчетов'], dayfirst=True)
    transactions = (transactions
                    .drop('Время заключения', axis=1)
                    .dropna(axis=1)
                    .sort_values('Дата заключения')
                    .reset_index(drop=True))

    transactions_executed = select_executed_transactions(transactions)
    ticker_list = list(transactions_executed['Код'].unique())

    # 2. Замены тикеров. Сплиты применяем после того, как найдём события.
    ticker_list = apply_splits_and_replacements(ticker_list, transactions, transactions_executed)
    transactions_base = transactions_executed.copy()
    known_tickers = set(ticker_list)

    bond_tickers = [t for t in ticker_list if t.startswith('SU') or t.startswith('RU')]
    share_tickers = [t for t in ticker_list if t not in bond_tickers]

    reference_df = _read_csv_if_exists(CSV_SECURITIES_REFERENCE)
    isin_to_ticker = build_isin_to_ticker(reference_df, known_tickers)
    # Небольшой известный маппинг из парсера остаётся резервом, если
    # справочник ещё не успели сформировать.
    from app.parser import _KNOWN_SECURITIES_BY_ISIN
    for isin, (_, code) in _KNOWN_SECURITIES_BY_ISIN.items():
        if code in known_tickers:
            isin_to_ticker.setdefault(isin.upper(), code)
    if reference_df is None:
        logger.warning(
            'Не найден securities_reference.csv — сопоставление ISIN → тикер '
            'ограничено. Проверьте, что парсер отработал полностью.'
        )

    manual_path = Path(MANUAL_SPLITS_FILE)
    ensure_manual_splits_file(manual_path)
    manual_events, manual_issues = load_manual_splits(
        manual_path, known_tickers, isin_to_ticker
    )

    moves_df = _read_csv_if_exists(CSV_SECURITIES_MOVE)
    if moves_df is None:
        auto_events, auto_issues = [], []
        logger.warning(
            'Не найден securities_move.csv (%s) — автоопределение сплитов '
            'пропущено; ручные сплиты берутся из %s.',
            CSV_SECURITIES_MOVE, manual_path,
        )
    else:
        auto_events, auto_issues = detect_splits(
            moves_df, known_tickers, isin_to_ticker
        )

    write_detected_splits(auto_events, DETECTED_SPLITS_FILE)
    merged = merge_split_events(auto_events, manual_events, auto_issues)

    for issue in manual_issues:
        logger.warning('%s', issue.format(manual_path))
    for auto_event, manual_event in merged.overrides:
        logger.warning(
            'Ручной сплит %s от %s: коэффициент ×%s переопределяет '
            'автоматический ×%s (securities_move.csv).',
            manual_event.ticker, manual_event.date.strftime('%d.%m.%Y'),
            manual_event.ratio, auto_event.ratio,
        )
    for issue in merged.unresolved_issues:
        logger.warning('%s', issue.format(manual_path))

    ticker_list = apply_splits_and_replacements(
        ticker_list, transactions, transactions_executed, merged.events
    )

    history_df = _read_csv_if_exists(CSV_PORTFOLIO_HISTORY)
    if history_df is not None:
        for hint in reconcile_holdings(
            history_df, transactions_base, merged.events,
            isin_to_ticker, bond_tickers,
        ):
            logger.warning('%s', hint.format(manual_path))

    # 3. Получение данных с MOEX
    moex = MoexClient()

    last_prices = moex.get_last_prices(share_tickers)
    bond_quotes = moex.get_bond_quotes(bond_tickers)

    # Курсы ЦБ РФ нужны только для облигаций, номинированных не в рублях.
    foreign_currencies = {
        normalize_currency(quote.face_unit)
        for quote in bond_quotes.values()
        if normalize_currency(quote.face_unit) != 'RUB'
    }
    if foreign_currencies:
        rates = get_cbr_rates(foreign_currencies)
    else:
        rates = ExchangeRates(date=date.today(), rates={})

    # 4. Вычисление метрик по каждой бумаге
    portfolio_data = {}

    for ticker in ticker_list:
        share_frame = transactions_executed[transactions_executed['Код'] == ticker]

        if share_frame.empty:
            continue

        tx_list = list(zip(
            share_frame['Вид'],
            share_frame['Количество'],
            share_frame['Сумма'],
            share_frame['Комиссия Брокера'],
            share_frame['Комиссия Биржи']
        ))

        metrics = calculate_stock_metrics(tx_list)
        precision = get_rounding_precision(ticker)

        if ticker in bond_tickers:
            quote = bond_quotes.get(ticker)
            if quote is None:
                continue

            clean_price = bond_clean_price_rub(
                quote.last_pct, quote.face_value, quote.face_unit, rates
            )
            accrued_int = quote.accrued_int
        else:
            clean_price = last_prices.get(ticker)
            accrued_int = 0

        portfolio_data[ticker] = {
            'Котировки': clean_price,
            'НКД': accrued_int,
            'Количество': metrics['amount'],
            'Средняя цена': round(metrics['avg_price'], precision),
            'Комиссия': round(metrics['commission'], 2),
        }

    # 5. Сборка DataFrame
    df = pd.DataFrame.from_dict(portfolio_data, orient='index')
    df.index.name = 'Название'

    df = df.dropna(subset=['Котировки'])
    df = df[df['Количество'] != 0]
    df['НКД'] = df['НКД'].fillna(0)
    for column in ('Котировки', 'НКД'):
        df[column] = pd.to_numeric(df[column], errors='coerce')
    df['Количество'] = df['Количество'].astype('int64')

    quantity = df['Количество']
    df['Текущая цена'] = ((df['Котировки'] + df['НКД']) * quantity).round(2)

    # P/L считается с учётом текущего НКД. Стоимость входа — средняя цена
    # (комиссии в ней уже учтены), без НКД, уплаченного при покупке.
    df['P/L, руб.'] = (
        (df['Котировки'] + df['НКД'] - df['Средняя цена']) * quantity
    ).round(2)
    df['P/L, %'] = (
        ((df['Котировки'] + df['НКД']) / df['Средняя цена'] - 1) * 100
    ).round(2)

    # Котировки облигаций в CSV показываем с копеечной точностью, но P/L
    # уже посчитан по неокруглённой цене.
    bond_mask = df.index.isin(bond_tickers)
    df.loc[bond_mask, 'Котировки'] = df.loc[bond_mask, 'Котировки'].round(2)

    desired_columns = [
        'Количество',       # 1. Объем
        'Средняя цена',     # 2. Цена входа
        'Котировки',        # 3. Текущая рыночная цена
        'НКД',              # 4. Накопленный купонный доход (облигации)
        'Текущая цена',     # 5. Текущая стоимость актива
        'P/L, руб.',        # 6. Результат в рублях
        'P/L, %',           # 7. Результат в процентах
        'Комиссия',         # 8. Затраты на комиссию
    ]
    df = df[desired_columns]

    # 6. Сохранение DataFrame в файл CSV
    df.to_csv(path_or_buf=CSV_PORTFOLIO)


if __name__ == '__main__':
    build_portfolio()
