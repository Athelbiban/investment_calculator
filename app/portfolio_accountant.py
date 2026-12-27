import logging
from datetime import date

import pandas as pd
from app.config import CSV_PORTFOLIO, CSV_TRANSACTIONS
from app.fx_rates import ExchangeRates, get_cbr_rates, normalize_currency
from app.moex_client import MoexClient
from app.portfolio_calculator import (
    apply_splits_and_replacements,
    bond_clean_price_rub,
    calculate_stock_metrics,
    get_rounding_precision,
)


logger = logging.getLogger('InvestmentCalculator')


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

    # 2. Применение сплитов и замен
    ticker_list = apply_splits_and_replacements(ticker_list, transactions, transactions_executed)

    # 3. Получение данных с MOEX
    moex = MoexClient()
    bond_tickers = [t for t in ticker_list if t.startswith('SU') or t.startswith('RU')]
    share_tickers = [t for t in ticker_list if t not in bond_tickers]

    last_prices = moex.get_last_prices(share_tickers)
    bond_quotes = moex.get_bond_quotes(bond_tickers)

    missing_bonds = sorted(set(bond_tickers) - set(bond_quotes))
    if missing_bonds:
        logger.warning(
            'MOEX не вернул данные по облигациям: %s', ', '.join(missing_bonds)
        )

    # Курсы ЦБ РФ нужны только для облигаций, номинированных не в рублях.
    foreign_currencies = {
        normalize_currency(quote.face_unit)
        for quote in bond_quotes.values()
        if normalize_currency(quote.face_unit) != 'RUB'
    }
    if foreign_currencies:
        rates = get_cbr_rates(foreign_currencies)
        logger.info(
            'Курсы ЦБ РФ на %s: %s',
            rates.date.strftime('%d.%m.%Y'),
            ', '.join(f'{code}={rates.rates[code]:.4f}' for code in sorted(foreign_currencies)),
        )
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

            face_currency = normalize_currency(quote.face_unit)
            fx_rate = rates.rate(quote.face_unit)
            clean_price = bond_clean_price_rub(
                quote.last_pct, quote.face_value, quote.face_unit, rates
            )
            accrued_int = quote.accrued_int
            price_pct = quote.last_pct
            face_value = quote.face_value

            if face_currency != 'RUB':
                logger.info(
                    'Облигация %s: LAST=%s%%, номинал=%s %s, курс=%.4f ₽/%s, '
                    'чистая цена=%.2f ₽, НКД=%.2f ₽',
                    ticker, price_pct, face_value, face_currency,
                    fx_rate, face_currency, clean_price, accrued_int,
                )
        else:
            clean_price = last_prices.get(ticker)
            accrued_int = 0
            price_pct = None
            face_value = None
            face_currency = None
            fx_rate = None

        portfolio_data[ticker] = {
            'Котировки': clean_price,
            'НКД': accrued_int,
            'Количество': metrics['amount'],
            'Средняя цена': round(metrics['avg_price'], precision),
            'Комиссия': round(metrics['commission'], 2),
            'Цена, % номинала': price_pct,
            'Номинал': face_value,
            'Валюта номинала': face_currency,
            'Курс': fx_rate,
        }

    # 5. Сборка DataFrame
    df = pd.DataFrame.from_dict(portfolio_data, orient='index')
    df.index.name = 'Название'

    df = df.dropna(subset=['Котировки'])
    df = df[df['Количество'] != 0]
    df['НКД'] = df['НКД'].fillna(0)
    for column in ('Котировки', 'НКД', 'Цена, % номинала', 'Номинал', 'Курс'):
        df[column] = pd.to_numeric(df[column], errors='coerce')
    df['Количество'] = df['Количество'].astype('int64')

    quantity = df['Количество']
    df['Текущая цена'] = ((df['Котировки'] + df['НКД']) * quantity).round(2)

    # P/L, руб. и P/L, % считаются по чистым котировкам (без текущего НКД) —
    # так же, как в приложении брокера. НКД остаётся отдельной колонкой.
    df['P/L, руб.'] = ((df['Котировки'] - df['Средняя цена']) * quantity).round(2)
    df['P/L, %'] = ((df['Котировки'] / df['Средняя цена'] - 1) * 100).round(2)

    # Дополнительные метрики с НКД, чтобы не терять прежнюю информацию.
    df['P/L с НКД, руб.'] = (
        (df['Котировки'] + df['НКД'] - df['Средняя цена']) * quantity
    ).round(2)
    df['P/L с НКД, %'] = (
        ((df['Котировки'] + df['НКД']) / df['Средняя цена'] - 1) * 100
    ).round(2)

    # Котировки облигаций в CSV показываем с копеечной точностью, но P/L
    # уже посчитан по неокруглённой цене.
    bond_mask = df['Цена, % номинала'].notna()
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
        'P/L с НКД, руб.',
        'P/L с НКД, %',
        'Цена, % номинала',
        'Номинал',
        'Валюта номинала',
        'Курс',
    ]
    df = df[desired_columns]

    # 6. Сохранение DataFrame в файл CSV
    df.to_csv(path_or_buf=CSV_PORTFOLIO)


if __name__ == '__main__':
    build_portfolio()
