"""Офлайн-тесты оценки облигаций в валюте (задача 4)."""

from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd

from app import fx_rates
from app import portfolio_accountant
from app.fx_rates import (
    CurrencyRateError,
    ExchangeRates,
    get_cbr_rates,
    normalize_currency,
    parse_cbr_rates,
)
from app.moex_client import BondQuote, MoexClient
from app.portfolio_calculator import bond_clean_price_rub


# Реальные курсы ЦБ РФ на 26.12.2026 (дата, которую ЦБ вернул на 27.12.2026).
CBR_XML = (
    '<?xml version="1.0" encoding="windows-1251"?>'
    '<ValCurs Date="26.12.2026" name="Foreign Currency Market">'
    '<Valute ID="R01235"><NumCode>840</NumCode><CharCode>USD</CharCode>'
    '<Nominal>1</Nominal><Name>Доллар США</Name><Value>81,9040</Value>'
    '<VunitRate>81,9040</VunitRate></Valute>'
    '<Valute ID="R01375"><NumCode>156</NumCode><CharCode>CNY</CharCode>'
    '<Nominal>1</Nominal><Name>Юань</Name><Value>12,2364</Value>'
    '<VunitRate>12,2364</VunitRate></Valute>'
    '<Valute ID="R01717"><NumCode>860</NumCode><CharCode>UZS</CharCode>'
    '<Nominal>10000</Nominal><Name>Узбекских сумов</Name><Value>67,2090</Value>'
    '<VunitRate>0,0067209</VunitRate></Valute>'
    '</ValCurs>'
).encode('cp1251')

RATES = ExchangeRates(
    date=date(2026, 12, 26),
    rates={'USD': 81.9040, 'CNY': 12.2364},
)

TRANSACTION_COLUMNS = [
    'Дата заключения', 'Дата расчетов', 'Время заключения', 'Наименование',
    'Код', 'Валюта', 'Вид', 'Количество', 'Цена', 'Сумма', 'НКД',
    'Комиссия Брокера', 'Комиссия Биржи', 'Номер сделки', 'Комментарий',
    'Статус',
]


def transaction_rows() -> list[dict[str, object]]:
    """Те же сделки, что в пользовательском transactions.csv (плюс RUB-облигация и акция)."""
    return [
        {
            'Дата заключения': '11.07.2025', 'Дата расчетов': '14.07.2025',
            'Время заключения': '18:38:20', 'Наименование': 'СибурХ1Р03',
            'Код': 'RU000A10AXW4', 'Валюта': 'RUB', 'Вид': 'Покупка',
            'Количество': 1, 'Цена': 109.6236, 'Сумма': 8540.00, 'НКД': 51.42,
            'Комиссия Брокера': 5.12, 'Комиссия Биржи': 0.73,
            'Номер сделки': 13652926054, 'Комментарий': '', 'Статус': 'И',
        },
        {
            'Дата заключения': '13.08.2025', 'Дата расчетов': '14.08.2025',
            'Время заключения': '18:41:56', 'Наименование': 'ПолиплП2Б8',
            'Код': 'RU000A10C8A4', 'Валюта': 'RUB', 'Вид': 'Покупка',
            'Количество': 4, 'Цена': 101.0578, 'Сумма': 4471.16, 'НКД': 23.89,
            'Комиссия Брокера': 2.68, 'Комиссия Биржи': 0.38,
            'Номер сделки': 13880701471, 'Комментарий': '', 'Статус': 'И',
        },
        {
            'Дата заключения': '18.07.2024', 'Дата расчетов': '22.07.2024',
            'Время заключения': '12:00:00', 'Наименование': 'ОФЗ 26238',
            'Код': 'SU26238RMFS4', 'Валюта': 'RUB', 'Вид': 'Покупка',
            'Количество': 10, 'Цена': 51.05, 'Сумма': 5105.00, 'НКД': 85.60,
            'Комиссия Брокера': 3.06, 'Комиссия Биржи': 0.51,
            'Номер сделки': 10000000001, 'Комментарий': '', 'Статус': 'И',
        },
        {
            'Дата заключения': '10.01.2026', 'Дата расчетов': '12.01.2026',
            'Время заключения': '10:00:00', 'Наименование': 'Сбербанк',
            'Код': 'SBER', 'Валюта': 'RUB', 'Вид': 'Покупка',
            'Количество': 10, 'Цена': 270.0, 'Сумма': 2700.0, 'НКД': 0.0,
            'Комиссия Брокера': 1.0, 'Комиссия Биржи': 0.2,
            'Номер сделки': 10000000002, 'Комментарий': '', 'Статус': 'И',
        },
    ]


class FakeMoexClient:
    def __init__(self) -> None:
        self.share_tickers: list[str] = []
        self.bond_tickers: list[str] = []

    def get_last_prices(self, tickers: list[str]) -> dict[str, float | None]:
        self.share_tickers = list(tickers)
        return {'SBER': 276.57}

    def get_bond_quotes(self, tickers: list[str]) -> dict[str, BondQuote]:
        self.bond_tickers = list(tickers)
        return {
            'RU000A10AXW4': BondQuote(
                last_pct=100.901, face_value=100.0, face_unit='USD',
                accrued_int=38.49488,
            ),
            'RU000A10C8A4': BondQuote(
                last_pct=83.971, face_value=100.0, face_unit='CNY',
                accrued_int=2.814372,
            ),
            'SU26238RMFS4': BondQuote(
                last_pct=49.816, face_value=1000.0, face_unit='SUR',
                accrued_int=5.25,
            ),
        }


class CbrRatesTests(unittest.TestCase):
    def test_parse_cbr_rates_uses_nominal(self) -> None:
        rates = parse_cbr_rates(CBR_XML)

        self.assertEqual(rates.date, date(2026, 12, 26))
        self.assertAlmostEqual(rates.rate('USD'), 81.9040)
        self.assertAlmostEqual(rates.rate('CNY'), 12.2364)
        self.assertAlmostEqual(rates.rates['UZS'], 67.2090 / 10000)

    def test_rub_and_aliases_are_one(self) -> None:
        for code in ('RUB', 'SUR', 'RUR', 'rub'):
            self.assertEqual(normalize_currency(code), 'RUB')
            self.assertEqual(RATES.rate(code), 1.0)
        self.assertEqual(normalize_currency(None), '')
        with self.assertRaises(CurrencyRateError):
            RATES.rate(None)

    def test_missing_currency_is_an_error_not_one(self) -> None:
        with self.assertRaises(CurrencyRateError):
            RATES.rate('EUR')

    def test_get_cbr_rates_reports_missing_currency(self) -> None:
        with mock.patch.object(
            fx_rates, 'fetch_cbr_rates', return_value=RATES
        ) as fetch:
            with self.assertRaises(CurrencyRateError):
                get_cbr_rates({'USD', 'EUR'}, date(2026, 12, 26))

        fetch.assert_called_once()

    def test_fetch_failure_is_wrapped(self) -> None:
        class FailingResponse:
            def raise_for_status(self) -> None:
                raise fx_rates.requests.ConnectionError('network is down')

        class FailingSession:
            def get(self, *args, **kwargs):
                return FailingResponse()

        with self.assertRaises(CurrencyRateError):
            fx_rates.fetch_cbr_rates(date(2026, 12, 26), session=FailingSession())

    def test_stale_rates_are_rejected(self) -> None:
        with mock.patch.object(
            fx_rates,
            'parse_cbr_rates',
            return_value=ExchangeRates(date=date(2026, 12, 1), rates={'USD': 80}),
        ):
            class OkResponse:
                content = b'xml'

                def raise_for_status(self) -> None:
                    pass

            class OkSession:
                def get(self, *args, **kwargs):
                    return OkResponse()

            with self.assertRaises(CurrencyRateError):
                fx_rates.fetch_cbr_rates(date(2026, 12, 26), session=OkSession())


class BondValuationTests(unittest.TestCase):
    def test_bond_clean_price_rub(self) -> None:
        self.assertAlmostEqual(
            bond_clean_price_rub(83.971, 100, 'CNY', RATES),
            83.971 * 12.2364,
        )
        self.assertAlmostEqual(
            bond_clean_price_rub(100.901, 100, 'USD', RATES),
            100.901 * 81.9040,
        )
        # RUB/SUR — курс 1, прежнее поведение LAST% * 10 для номинала 1000.
        self.assertAlmostEqual(
            bond_clean_price_rub(49.816, 1000, 'SUR', RATES),
            498.16,
        )

    def test_moex_returns_raw_percent_and_metadata(self) -> None:
        client = MoexClient()

        def fake_get_data(url: str, section: str) -> list[list]:
            if section == 'marketdata':
                return [
                    ['RU000A10AXW4', 100.901],
                    ['RU000A10C8A4', 83.971],
                ]
            if section == 'securities':
                return [
                    ['RU000A10AXW4', 100, 'USD', 38.49488],
                    ['RU000A10C8A4', 100, 'CNY', 2.814372],
                ]
            raise AssertionError(url)

        with mock.patch.object(client, '_get_data', side_effect=fake_get_data):
            quotes = client.get_bond_quotes(['RU000A10AXW4', 'RU000A10C8A4'])

        axw4 = quotes['RU000A10AXW4']
        self.assertEqual(axw4.last_pct, 100.901)  # не 1009.01
        self.assertEqual(axw4.face_value, 100.0)
        self.assertEqual(axw4.face_unit, 'USD')
        self.assertAlmostEqual(axw4.accrued_int, 38.49488)

        c8a4 = quotes['RU000A10C8A4']
        self.assertEqual(c8a4.last_pct, 83.971)  # не 839.71
        self.assertEqual(c8a4.face_value, 100.0)
        self.assertEqual(c8a4.face_unit, 'CNY')

    def test_shares_last_prices_are_not_rounded_to_bond_nominal(self) -> None:
        client = MoexClient()

        with mock.patch.object(
            client, '_get_data', return_value=[['SBER', 276.57]]
        ):
            prices = client.get_last_prices(['SBER'])

        self.assertEqual(prices['SBER'], 276.57)


class BuildPortfolioFxTests(unittest.TestCase):
    def setUp(self) -> None:
        """Изолируем новые CSV со сплитами от реального каталога приложения."""
        self._split_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._split_tmp.cleanup)
        root = Path(self._split_tmp.name)
        split_dir = root / 'splits'
        split_dir.mkdir()

        moves_path = root / 'securities_move.csv'
        with moves_path.open('w', encoding='utf-8', newline='') as f:
            csv.writer(f).writerow([
                'Дата операции', 'Наименование ЦБ', 'Код ЦБ', 'Вид',
                'Основание операции', 'Количество, шт', 'Дата приобретения',
                'Цена', 'Комиссия Брокера, руб', 'Комиссия Биржи, руб',
                'Другие затраты',
            ])
        reference_path = root / 'securities_reference.csv'
        with reference_path.open('w', encoding='utf-8', newline='') as f:
            csv.writer(f).writerow([
                'Наименование', 'Код', 'ISIN ценной бумаги', 'Эмитент',
                'Вид, Категория, Тип, иная информация',
                'Выпуск, Транш, Серия',
            ])
        manual_path = split_dir / 'manual_splits.csv'
        manual_path.write_text('ticker,date,ratio,comment\n', encoding='utf-8')

        patches = [
            mock.patch.object(
                portfolio_accountant, 'CSV_SECURITIES_MOVE', str(moves_path)
            ),
            mock.patch.object(
                portfolio_accountant, 'CSV_SECURITIES_REFERENCE',
                str(reference_path),
            ),
            mock.patch.object(
                portfolio_accountant, 'CSV_PORTFOLIO_HISTORY',
                str(root / 'portfolio_history.csv'),
            ),
            mock.patch.object(
                portfolio_accountant, 'MANUAL_SPLITS_FILE', str(manual_path)
            ),
            mock.patch.object(
                portfolio_accountant, 'DETECTED_SPLITS_FILE',
                str(split_dir / 'detected_splits.csv'),
            ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write_transactions(self, path: Path) -> None:
        with path.open('w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=TRANSACTION_COLUMNS)
            writer.writeheader()
            writer.writerows(transaction_rows())

    def test_foreign_bonds_are_valued_in_rubles(self) -> None:
        fake_moex = FakeMoexClient()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transactions_path = tmp_path / 'transactions.csv'
            portfolio_path = tmp_path / 'portfolio.csv'
            self._write_transactions(transactions_path)

            with (
                mock.patch.object(
                    portfolio_accountant, 'CSV_TRANSACTIONS', str(transactions_path)
                ),
                mock.patch.object(
                    portfolio_accountant, 'CSV_PORTFOLIO', str(portfolio_path)
                ),
                mock.patch.object(
                    portfolio_accountant, 'MoexClient', return_value=fake_moex
                ),
                mock.patch.object(
                    portfolio_accountant, 'get_cbr_rates', return_value=RATES
                ) as get_rates,
            ):
                portfolio_accountant.build_portfolio()

            self.assertEqual(set(fake_moex.share_tickers), {'SBER'})
            self.assertEqual(
                set(fake_moex.bond_tickers),
                {'RU000A10AXW4', 'RU000A10C8A4', 'SU26238RMFS4'},
            )
            get_rates.assert_called_once()
            self.assertEqual(get_rates.call_args.args[0], {'USD', 'CNY'})

            df = pd.read_csv(portfolio_path, index_col='Название')

            c8a4 = df.loc['RU000A10C8A4']
            self.assertAlmostEqual(c8a4['Котировки'], 1027.50, places=2)
            self.assertAlmostEqual(c8a4['НКД'], 2.814372)
            self.assertAlmostEqual(c8a4['Текущая цена'], 4121.27, places=2)
            self.assertAlmostEqual(c8a4['Средняя цена'], 1118.56, places=2)
            self.assertAlmostEqual(c8a4['P/L, %'], -7.89, places=2)
            self.assertAlmostEqual(c8a4['P/L, руб.'], -352.97, places=2)

            axw4 = df.loc['RU000A10AXW4']
            self.assertAlmostEqual(axw4['Котировки'], 8264.20, places=2)
            self.assertAlmostEqual(axw4['Средняя цена'], 8545.85, places=2)
            self.assertAlmostEqual(axw4['P/L, %'], -2.85, places=2)
            self.assertAlmostEqual(axw4['P/L, руб.'], -243.16, places=2)

            # Регрессия: рублёвая облигация считается как раньше.
            ofz = df.loc['SU26238RMFS4']
            self.assertAlmostEqual(ofz['Котировки'], 498.16, places=2)
            self.assertAlmostEqual(ofz['НКД'], 5.25)
            self.assertAlmostEqual(ofz['Текущая цена'], 5034.10, places=2)
            self.assertAlmostEqual(ofz['Средняя цена'], 510.86, places=2)
            self.assertAlmostEqual(ofz['P/L, %'], -1.46, places=2)
            self.assertAlmostEqual(ofz['P/L, руб.'], -74.50, places=2)

            # Акции не затронуты.
            sber = df.loc['SBER']
            self.assertAlmostEqual(sber['Котировки'], 276.57)
            self.assertAlmostEqual(sber['Средняя цена'], 270.12)
            self.assertAlmostEqual(sber['P/L, %'], 2.39, places=2)
            self.assertAlmostEqual(sber['P/L, руб.'], 64.50, places=2)

            # В portfolio.csv остались только исходные 8 колонок.
            self.assertEqual(
                list(df.columns),
                [
                    'Количество', 'Средняя цена', 'Котировки', 'НКД',
                    'Текущая цена', 'P/L, руб.', 'P/L, %', 'Комиссия',
                ],
            )

    def test_missing_currency_rate_stops_the_build(self) -> None:
        """Без курса нельзя молча подставить 1.0 и записать неверный P/L."""
        fake_moex = FakeMoexClient()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transactions_path = tmp_path / 'transactions.csv'
            portfolio_path = tmp_path / 'portfolio.csv'
            self._write_transactions(transactions_path)

            with (
                mock.patch.object(
                    portfolio_accountant, 'CSV_TRANSACTIONS', str(transactions_path)
                ),
                mock.patch.object(
                    portfolio_accountant, 'CSV_PORTFOLIO', str(portfolio_path)
                ),
                mock.patch.object(
                    portfolio_accountant, 'MoexClient', return_value=fake_moex
                ),
                mock.patch.object(
                    portfolio_accountant,
                    'get_cbr_rates',
                    side_effect=CurrencyRateError('Нет курса CNY'),
                ),
            ):
                with self.assertRaises(CurrencyRateError):
                    portfolio_accountant.build_portfolio()

            self.assertFalse(portfolio_path.exists())

    def test_missing_bond_quotes_are_not_logged(self) -> None:
        """Погашенные облигации без котировок не засоряют лог."""

        class FakeMoexWithoutOfz(FakeMoexClient):
            def get_bond_quotes(self, tickers: list[str]) -> dict[str, BondQuote]:
                quotes = super().get_bond_quotes(tickers)
                quotes.pop('SU26238RMFS4', None)
                return quotes

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transactions_path = tmp_path / 'transactions.csv'
            portfolio_path = tmp_path / 'portfolio.csv'
            self._write_transactions(transactions_path)

            with (
                mock.patch.object(
                    portfolio_accountant, 'CSV_TRANSACTIONS', str(transactions_path)
                ),
                mock.patch.object(
                    portfolio_accountant, 'CSV_PORTFOLIO', str(portfolio_path)
                ),
                mock.patch.object(
                    portfolio_accountant,
                    'MoexClient',
                    return_value=FakeMoexWithoutOfz(),
                ),
                mock.patch.object(
                    portfolio_accountant, 'get_cbr_rates', return_value=RATES
                ),
                self.assertNoLogs('InvestmentCalculator', level='INFO'),
            ):
                portfolio_accountant.build_portfolio()


if __name__ == '__main__':
    unittest.main()
