"""Курсы валют ЦБ РФ для оценки портфеля в рублях."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Iterable, Mapping
import xml.etree.ElementTree as ET

import requests


CBR_DAILY_URL = 'https://www.cbr.ru/scripts/XML_daily.asp'

# В ISS MOEX рубль в поле FACEUNIT иногда обозначается как SUR.
RUBLE_CURRENCY_CODES = frozenset({'RUB', 'SUR', 'RUR'})

# Насколько назад допустимо взять последний опубликованный курс:
# выходные и праздники могут дать расхождение в несколько дней.
MAX_RATE_LOOKBACK_DAYS = 7


class CurrencyRateError(RuntimeError):
    """Не удалось получить курс валюты ЦБ РФ."""


def normalize_currency(currency: str | None) -> str:
    """Приводит код валюты из ответа MOEX к коду, понятному провайдеру курсов."""
    code = (currency or '').strip().upper()
    if code in RUBLE_CURRENCY_CODES:
        return 'RUB'
    return code


@dataclass(frozen=True)
class ExchangeRates:
    """Курсы валют к рублю на определённую дату (рублей за единицу валюты)."""

    date: date
    rates: Mapping[str, float] = field(default_factory=dict)

    def rate(self, currency: str | None) -> float:
        """Возвращает курс валюты к рублю; для рубля — 1."""
        code = normalize_currency(currency)
        if code == 'RUB':
            return 1.0
        try:
            return float(self.rates[code])
        except (KeyError, TypeError) as exc:
            raise CurrencyRateError(f'Нет курса ЦБ РФ для валюты {code!r}') from exc


def _parse_number(value: str) -> float:
    """Преобразует число из XML ЦБ РФ ('12,2364') в float."""
    return float(value.strip().replace('\xa0', '').replace(' ', '').replace(',', '.'))


def parse_cbr_rates(content: bytes) -> ExchangeRates:
    """Разбирает XML-ответ cbr.ru/scripts/XML_daily.asp.

    ЦБ РФ задаёт курс за ``Nominal`` единиц валюты, поэтому итоговый курс
    приводится к рублям за одну единицу.
    """
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise CurrencyRateError(f'Некорректный XML с курсами ЦБ РФ: {exc}') from exc

    raw_date = root.get('Date')
    if not raw_date:
        raise CurrencyRateError('В ответе ЦБ РФ отсутствует дата курсов')
    try:
        actual_date = datetime.strptime(raw_date, '%d.%m.%Y').date()
    except ValueError as exc:
        raise CurrencyRateError(f'Некорректная дата курсов ЦБ РФ: {raw_date!r}') from exc

    rates: dict[str, float] = {}
    for valute in root.findall('Valute'):
        code = (valute.findtext('CharCode') or '').strip().upper()
        nominal_text = valute.findtext('Nominal')
        value_text = valute.findtext('Value')
        if not code or nominal_text is None or value_text is None:
            continue
        try:
            nominal = _parse_number(nominal_text)
            value = _parse_number(value_text)
        except ValueError:
            continue
        if nominal <= 0:
            continue
        rates[code] = value / nominal

    if not rates:
        raise CurrencyRateError('В ответе ЦБ РФ не найдено ни одного курса')
    return ExchangeRates(date=actual_date, rates=rates)


def fetch_cbr_rates(
    on_date: date | None = None,
    *,
    session: requests.Session | None = None,
    timeout: float = 15.0,
) -> ExchangeRates:
    """Загружает официальные курсы ЦБ РФ на дату (или последние доступные).

    Для выходных и праздников ЦБ РФ возвращает последний опубликованный
    курс; его дата сохраняется в ``ExchangeRates.date``.
    """
    if on_date is None:
        on_date = date.today()

    requester = session or requests
    params = {'date_req': on_date.strftime('%d/%m/%Y')}
    try:
        response = requester.get(CBR_DAILY_URL, params=params, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise CurrencyRateError(
            f'Не удалось загрузить курсы ЦБ РФ на {on_date:%d.%m.%Y}: {exc}'
        ) from exc

    try:
        rates = parse_cbr_rates(response.content)
    except CurrencyRateError:
        raise

    if (on_date - rates.date).days > MAX_RATE_LOOKBACK_DAYS:
        raise CurrencyRateError(
            f'Курсы ЦБ РФ на {on_date:%d.%m.%Y} не опубликованы '
            f'(последние доступные — на {rates.date:%d.%m.%Y})'
        )
    return rates


def get_cbr_rates(
    currencies: Iterable[str],
    on_date: date | None = None,
    *,
    session: requests.Session | None = None,
    timeout: float = 15.0,
) -> ExchangeRates:
    """Загружает курсы для набора валют и проверяет, что все они найдены."""
    requested = {normalize_currency(code) for code in currencies} - {'RUB'}
    if not requested:
        return ExchangeRates(date=on_date or date.today(), rates={})

    rates = fetch_cbr_rates(on_date, session=session, timeout=timeout)
    missing = requested - set(rates.rates)
    if missing:
        raise CurrencyRateError(
            'ЦБ РФ не публикует курс для валют: ' + ', '.join(sorted(missing))
        )
    return rates
