"""Офлайн-тесты автоматического определения и применения сплитов (задача 7)."""

from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd

from app import portfolio_accountant
from app.portfolio_calculator import apply_splits_and_replacements
from app.splits import (
    DEFAULT_MANUAL_SPLITS,
    SplitEvent,
    SplitIssue,
    build_isin_to_ticker,
    detect_splits,
    ensure_manual_splits_file,
    load_manual_splits,
    merge_split_events,
    reconcile_holdings,
    write_detected_splits,
)


def move_row(day, name, code, kind, qty, acquired=None, price=None):
    return {
        'Дата операции': day,
        'Наименование ЦБ': name,
        'Код ЦБ': code,
        'Вид': kind,
        'Количество, шт': qty,
        'Дата приобретения': acquired,
        'Цена': price,
    }


def known_moves() -> pd.DataFrame:
    """Реальные по смыслу строки securities_move.csv для всех семи событий.

    Внутри есть дубли (как из перекрывающихся отчётов), детальные и
    агрегированная строки SBMX (198), старые коды/названия фондов, а у T —
    две строки «Конвертация ЦБ» с одинаковым ISIN.
    """
    rows = [
        # SBMX: старые 2 -> новые 200. Агрегат 198 из дневного отчёта
        # без даты приобретения не должен учитываться.
        move_row('07.06.2021', 'БПИФбрутто', 'SBMX', 'Конвертация ЦБ', 2),
        move_row('07.06.2021', 'БПИФбрутто', 'SBMX', 'Перевод ЦБ', 1, '07.06.2021', 17.94),
        move_row('07.06.2021', 'БПИФбрутто', 'SBMX', 'Перевод ЦБ', 1, '07.06.2021', 17.91),
        move_row('07.06.2021', 'БПИФбрутто', 'SBMX', 'Перевод ЦБ', 99, '07.06.2021', 17.942525),
        move_row('07.06.2021', 'БПИФбрутто', 'SBMX', 'Перевод ЦБ', 99, '07.06.2021', 17.912424),
        move_row('07.06.2021', 'БПИФбрутто', 'SBMX', 'Перевод ЦБ', 198),
        # FXDE: код старой бумаги пустой, старый тикер только в названии.
        move_row('09.09.2021', 'FXDE ETF_Ст', None, 'Конвертация ЦБ', 1),
        move_row('09.09.2021', 'FXDE ETF', 'FXDE', 'Перевод ЦБ', 100, '09.09.2021'),
        # FXRL: старый тикер в названии, код пустой.
        move_row('07.10.2021', 'FXRL ETF_old', None, 'Конвертация ЦБ', 1),
        move_row('07.10.2021', 'FXRL ETF', 'FXRL', 'Перевод ЦБ', 100, '07.10.2021'),
        # FXUS: старый тикер в названии, код пустой.
        move_row('07.10.2021', 'FXUS ETF_old', None, 'Конвертация ЦБ', 3),
        move_row('07.10.2021', 'FXUS ETF', 'FXUS', 'Перевод ЦБ', 300, '07.10.2021'),
        # FXGD: старый код FXGD_old.
        move_row('03.02.2022', 'FXGD ETF_old', 'FXGD_old', 'Конвертация ЦБ', 2),
        move_row('03.02.2022', 'FXGD ETF', 'FXGD', 'Перевод ЦБ', 20, '03.02.2022'),
        # FXRU: старый код FXRU_old и две строки новых бумаг.
        move_row('03.02.2022', 'FXRU ETF_old1', 'FXRU_old', 'Конвертация ЦБ', 3),
        move_row('03.02.2022', 'FXRU ETF', 'FXRU', 'Перевод ЦБ', 10, '03.02.2022'),
        move_row('03.02.2022', 'FXRU ETF', 'FXRU', 'Перевод ЦБ', 20, '03.02.2022'),
        # T: старые и новые бумаги имеют один ISIN; в сделках тикер T.
        move_row('16.04.2026', 'RU000A107UL4', 'RU000A107UL4', 'Конвертация ЦБ', 40),
        move_row('16.04.2026', 'RU000A107UL4', 'RU000A107UL4', 'Конвертация ЦБ', 4),
        # Дубли этих строк из перекрывающихся отчётов.
        move_row('16.04.2026', 'RU000A107UL4', 'RU000A107UL4', 'Конвертация ЦБ', 40),
        move_row('16.04.2026', 'RU000A107UL4', 'RU000A107UL4', 'Конвертация ЦБ', 4),
    ]
    return pd.DataFrame(rows)


KNOWN_TICKERS = {'SBMX', 'FXDE', 'FXRL', 'FXUS', 'FXGD', 'FXRU', 'T'}
T_ISIN_MAP = {'RU000A107UL4': 'T'}

EXPECTED_EVENTS = {
    ('SBMX', date(2021, 6, 7)): 100,
    ('FXDE', date(2021, 9, 9)): 100,
    ('FXRL', date(2021, 10, 7)): 100,
    ('FXUS', date(2021, 10, 7)): 100,
    ('FXGD', date(2022, 2, 3)): 10,
    ('FXRU', date(2022, 2, 3)): 10,
    ('T', date(2026, 4, 16)): 10,
}


class SplitDetectionTests(unittest.TestCase):
    def test_detects_all_seven_events_and_ignores_aggregate(self) -> None:
        events, issues = detect_splits(
            known_moves(), KNOWN_TICKERS, T_ISIN_MAP
        )

        self.assertEqual(issues, [])
        self.assertEqual(
            {(e.ticker, e.date): e.ratio for e in events},
            EXPECTED_EVENTS,
        )

    def test_reverse_split_is_skipped_with_warning(self) -> None:
        moves = pd.DataFrame([
            move_row('01.01.2025', 'X ETF_old', 'X_old', 'Конвертация ЦБ', 100),
            move_row('01.01.2025', 'X ETF', 'X', 'Перевод ЦБ', 10, '01.01.2025'),
        ])
        events, issues = detect_splits(moves, {'X'})

        self.assertEqual(events, [])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].ticker, 'X')
        self.assertEqual(issues[0].date, date(2025, 1, 1))
        self.assertIn('обратный сплит', issues[0].reason)

    def test_ambiguous_ratio_is_skipped_with_warning(self) -> None:
        moves = pd.DataFrame([
            move_row('01.01.2025', 'T', 'T', 'Конвертация ЦБ', 4),
            move_row('01.01.2025', 'T', 'T', 'Конвертация ЦБ', 10),
        ])
        events, issues = detect_splits(moves, {'T'})

        self.assertEqual(events, [])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].ticker, 'T')
        self.assertEqual(issues[0].date, date(2025, 1, 1))
        self.assertIn('не удалось однозначно определить коэффициент', issues[0].reason)
        self.assertIn('4', issues[0].format())

    def test_unknown_ticker_is_reported_with_code_and_date(self) -> None:
        moves = pd.DataFrame([
            move_row('01.01.2025', 'UNKNOWN ETF', 'UNKNOWN', 'Конвертация ЦБ', 10),
            move_row('01.01.2025', 'UNKNOWN ETF', 'UNKNOWN', 'Перевод ЦБ', 100),
        ])
        events, issues = detect_splits(moves, {'T'})

        self.assertEqual(events, [])
        self.assertEqual(len(issues), 1)
        self.assertIsNone(issues[0].ticker)
        self.assertEqual(issues[0].date, date(2025, 1, 1))
        text = issues[0].format()
        self.assertIn('UNKNOWN', text)
        self.assertIn('01.01.2025', text)

    def test_missing_columns_is_an_issue(self) -> None:
        events, issues = detect_splits(
            pd.DataFrame([{'Дата операции': '01.01.2025'}]), {'T'}
        )

        self.assertEqual(events, [])
        self.assertEqual(len(issues), 1)
        self.assertIn('нет колонок', issues[0].reason)


class ManualSplitsTests(unittest.TestCase):
    def test_manual_template_is_prefilled_and_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'splits' / 'manual_splits.csv'
            self.assertTrue(ensure_manual_splits_file(path))

            known = {row[0] for row in DEFAULT_MANUAL_SPLITS}
            events, issues = load_manual_splits(path, known)
            self.assertEqual(issues, [])
            self.assertEqual(
                {(e.ticker, e.date): e.ratio for e in events},
                EXPECTED_EVENTS,
            )

            path.write_text('ticker,date,ratio,comment\nSBER,2027-01-01,2,мой\n',
                            encoding='utf-8')
            self.assertFalse(ensure_manual_splits_file(path))
            events, _ = load_manual_splits(path, known | {'SBER'})
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].ticker, 'SBER')

    def test_manual_accepts_isin_and_rejects_bad_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'manual_splits.csv'
            path.write_text(
                'ticker,date,ratio,comment\n'
                'RU000A107UL4,2026-04-16,10,через ISIN\n'
                'T,не-дата,10,плохая дата\n'
                'T,2026-04-17,1,плохой коэффициент\n'
                'UNKNOWN,2026-04-18,10,неизвестный тикер\n',
                encoding='utf-8',
            )
            events, issues = load_manual_splits(path, {'T'}, T_ISIN_MAP)

        self.assertEqual(len(events), 1)
        self.assertEqual((events[0].ticker, events[0].date, events[0].ratio),
                         ('T', date(2026, 4, 16), 10))
        self.assertEqual(len(issues), 3)
        self.assertTrue(any('некорректная дата' in i.reason for i in issues))
        self.assertTrue(any('должен быть целым' in i.reason for i in issues))
        self.assertTrue(any('не найден' in i.reason for i in issues))

    def test_manual_overrides_auto_for_same_key(self) -> None:
        auto = [SplitEvent('T', date(2026, 4, 16), 10)]
        manual = [SplitEvent('T', date(2026, 4, 16), 20)]
        result = merge_split_events(auto, manual)

        self.assertEqual([(e.ticker, e.date, e.ratio) for e in result.events],
                         [('T', date(2026, 4, 16), 20)])
        self.assertEqual(len(result.overrides), 1)
        self.assertEqual(result.overrides[0][0].ratio, 10)
        self.assertEqual(result.overrides[0][1].ratio, 20)

    def test_manual_fallback_resolves_auto_issue(self) -> None:
        issue = SplitIssue(reason='не удалось определить коэффициент',
                           ticker='T', date=date(2026, 4, 16))
        manual = [SplitEvent('T', date(2026, 4, 16), 10)]
        result = merge_split_events([], manual, [issue])

        self.assertEqual(result.unresolved_issues, [])
        self.assertEqual(len(result.resolved_issues), 1)
        self.assertEqual(len(result.manual_only), 0)
        self.assertEqual(result.events[0].ratio, 10)

    def test_manual_only_event_is_logged_as_fallback(self) -> None:
        manual = [SplitEvent('T', date(2026, 4, 16), 10)]
        result = merge_split_events([], manual)
        self.assertEqual(result.manual_only, manual)

    def test_detected_splits_writer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'splits' / 'detected_splits.csv'
            write_detected_splits([SplitEvent('T', date(2026, 4, 16), 10)], path)
            with path.open(encoding='utf-8') as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows, [['ticker', 'date', 'ratio'],
                                ['T', '2026-04-16', '10']])


class ApplySplitsTests(unittest.TestCase):
    def test_split_applies_only_to_trades_before_event_date(self) -> None:
        tx = pd.DataFrame({
            'Код': ['T', 'T', 'T'],
            'Дата заключения': pd.to_datetime([
                '2025-12-10', '2026-04-16', '2026-05-26'
            ]),
            'Количество': [1, 2, 4],
        })
        event = [SplitEvent('T', date(2026, 4, 16), 10)]

        updated = apply_splits_and_replacements(['T'], tx.copy(), tx, event)

        self.assertEqual(updated, ['T'])
        self.assertEqual(tx['Количество'].tolist(), [10, 2, 4])


class ReconciliationTests(unittest.TestCase):
    def test_reconciliation_hints_missing_split_and_not_when_event_present(self) -> None:
        history = pd.DataFrame([{
            'Файл': 'report.html',
            'Начало периода': '16.04.2026',
            'Конец периода': '16.04.2026',
            'Наименование': 'RU000A107UL4',
            'ISIN ценной бумаги': 'RU000A107UL4',
            'Количество начало': 4,
            'Количество конец': 40,
        }])
        transactions = pd.DataFrame([{
            'Код': 'T',
            'Вид': 'Покупка',
            'Количество': 4,
            'Дата заключения': pd.Timestamp('2025-12-10'),
            'Дата расчетов': pd.Timestamp('2025-12-11'),
        }])

        hints = reconcile_holdings(history, transactions, [], T_ISIN_MAP)
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0].ticker, 'T')
        self.assertEqual(hints[0].date, date(2026, 4, 16))
        self.assertEqual(hints[0].period_start, date(2026, 4, 16))
        self.assertIn('×10', hints[0].reason)

        no_hints = reconcile_holdings(
            history, transactions,
            [SplitEvent('T', date(2026, 4, 16), 10)], T_ISIN_MAP,
        )
        self.assertEqual(no_hints, [])

    def test_reconciliation_uses_longest_report_per_end_date(self) -> None:
        # Месячный и дневной отчёты на одну дату: их нельзя складывать.
        history = pd.DataFrame([
            {
                'Файл': 'monthly.html', 'Начало периода': '01.04.2026',
                'Конец периода': '16.04.2026', 'Наименование': 'T',
                'ISIN ценной бумаги': 'RU000A107UL4',
                'Количество начало': 4, 'Количество конец': 40,
            },
            {
                'Файл': 'daily.html', 'Начало периода': '16.04.2026',
                'Конец периода': '16.04.2026', 'Наименование': 'T',
                'ISIN ценной бумаги': 'RU000A107UL4',
                'Количество начало': 4, 'Количество конец': 40,
            },
        ])
        transactions = pd.DataFrame([{
            'Код': 'T', 'Вид': 'Покупка', 'Количество': 4,
            'Дата заключения': pd.Timestamp('2025-12-10'),
            'Дата расчетов': pd.Timestamp('2025-12-11'),
        }])
        hints = reconcile_holdings(history, transactions, [], T_ISIN_MAP)
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0].period_start, date(2026, 4, 1))

    def test_build_isin_to_ticker(self) -> None:
        ref = pd.DataFrame([
            {'Код': 'T', 'ISIN ценной бумаги': 'RU000A107UL4'},
            {'Код': 'FXGD', 'ISIN ценной бумаги': 'IE00B8XB7377'},
        ])
        self.assertEqual(
            build_isin_to_ticker(ref, {'T', 'FXGD', 'SBER'}),
            {'RU000A107UL4': 'T', 'IE00B8XB7377': 'FXGD'},
        )


TRANSACTION_COLUMNS = [
    'Дата заключения', 'Дата расчетов', 'Время заключения', 'Наименование',
    'Код', 'Валюта', 'Вид', 'Количество', 'Цена', 'Сумма', 'НКД',
    'Комиссия Брокера', 'Комиссия Биржи', 'Номер сделки', 'Комментарий',
    'Статус',
]


class FakeMoexSplitClient:
    def __init__(self) -> None:
        self.share_tickers: list[str] = []

    def get_last_prices(self, tickers: list[str]) -> dict[str, float | None]:
        self.share_tickers = list(tickers)
        return {'T': 267.72}

    def get_bond_quotes(self, tickers: list[str]):
        return {}


class BuildWithAutoSplitsTests(unittest.TestCase):
    def test_build_applies_auto_split_to_transactions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transactions_path = root / 'transactions.csv'
            portfolio_path = root / 'portfolio.csv'
            moves_path = root / 'securities_move.csv'
            reference_path = root / 'securities_reference.csv'
            manual_path = root / 'splits' / 'manual_splits.csv'
            detected_path = root / 'splits' / 'detected_splits.csv'

            rows = [
                ('10.12.2025', 1001, 1, 3227.2, 3227.2),
                ('23.01.2026', 1002, 1, 3324.6, 3324.6),
                ('25.02.2026', 1003, 1, 3508.0, 3508.0),
                ('10.03.2026', 1004, 1, 3370.8, 3370.8),
                ('26.05.2026', 1005, 2, 303.38, 606.76),
            ]
            with transactions_path.open('w', encoding='utf-8', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=TRANSACTION_COLUMNS)
                writer.writeheader()
                for day, number, qty, price, total in rows:
                    writer.writerow({
                        'Дата заключения': day,
                        'Дата расчетов': day,
                        'Время заключения': '10:00:00',
                        'Наименование': 'Т-технологии',
                        'Код': 'T', 'Валюта': 'RUB', 'Вид': 'Покупка',
                        'Количество': qty, 'Цена': price, 'Сумма': total,
                        'НКД': 0, 'Комиссия Брокера': 0, 'Комиссия Биржи': 0,
                        'Номер сделки': number, 'Комментарий': '',
                        'Статус': 'И',
                    })

            with moves_path.open('w', encoding='utf-8', newline='') as f:
                writer = csv.DictWriter(
                    f, fieldnames=[
                        'Дата операции', 'Наименование ЦБ', 'Код ЦБ', 'Вид',
                        'Основание операции', 'Количество, шт',
                        'Дата приобретения', 'Цена', 'Комиссия Брокера, руб',
                        'Комиссия Биржи, руб', 'Другие затраты',
                    ],
                )
                writer.writeheader()
                writer.writerow({
                    'Дата операции': '16.04.2026',
                    'Наименование ЦБ': 'RU000A107UL4',
                    'Код ЦБ': 'RU000A107UL4', 'Вид': 'Конвертация ЦБ',
                    'Основание операции': 'Выписка', 'Количество, шт': 40,
                    'Дата приобретения': '', 'Цена': '',
                    'Комиссия Брокера, руб': '', 'Комиссия Биржи, руб': '',
                    'Другие затраты': '',
                })
                writer.writerow({
                    'Дата операции': '16.04.2026',
                    'Наименование ЦБ': 'RU000A107UL4',
                    'Код ЦБ': 'RU000A107UL4', 'Вид': 'Конвертация ЦБ',
                    'Основание операции': 'Выписка', 'Количество, шт': 4,
                    'Дата приобретения': '', 'Цена': '',
                    'Комиссия Брокера, руб': '', 'Комиссия Биржи, руб': '',
                    'Другие затраты': '',
                })

            with reference_path.open('w', encoding='utf-8', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    'Наименование', 'Код', 'ISIN ценной бумаги', 'Эмитент',
                    'Вид, Категория, Тип, иная информация',
                    'Выпуск, Транш, Серия',
                ])
                writer.writerow([
                    'Т-Технологии', 'T', 'RU000A107UL4', 'Т-Технологии',
                    'Акция обыкновенная', '1-01-16784-A',
                ])

            manual_path.parent.mkdir(parents=True, exist_ok=True)
            manual_path.write_text('ticker,date,ratio,comment\n', encoding='utf-8')

            fake_moex = FakeMoexSplitClient()
            with (
                mock.patch.object(portfolio_accountant, 'CSV_TRANSACTIONS', str(transactions_path)),
                mock.patch.object(portfolio_accountant, 'CSV_PORTFOLIO', str(portfolio_path)),
                mock.patch.object(portfolio_accountant, 'CSV_SECURITIES_MOVE', str(moves_path)),
                mock.patch.object(portfolio_accountant, 'CSV_SECURITIES_REFERENCE', str(reference_path)),
                mock.patch.object(portfolio_accountant, 'CSV_PORTFOLIO_HISTORY', str(root / 'missing_history.csv')),
                mock.patch.object(portfolio_accountant, 'MANUAL_SPLITS_FILE', str(manual_path)),
                mock.patch.object(portfolio_accountant, 'DETECTED_SPLITS_FILE', str(detected_path)),
                mock.patch.object(portfolio_accountant, 'MoexClient', return_value=fake_moex),
                mock.patch.object(portfolio_accountant, 'get_cbr_rates') as get_rates,
                self.assertNoLogs('InvestmentCalculator', level='INFO'),
            ):
                portfolio_accountant.build_portfolio()

            get_rates.assert_not_called()
            df = pd.read_csv(portfolio_path, index_col='Название')
            self.assertEqual(df.loc['T', 'Количество'], 42)  # 4 * 10 + 2
            self.assertEqual(fake_moex.share_tickers, ['T'])
            detected = pd.read_csv(detected_path)
            self.assertEqual(
                detected.to_dict('records'),
                [{'ticker': 'T', 'date': '2026-04-16', 'ratio': 10}],
            )


if __name__ == '__main__':
    unittest.main()
