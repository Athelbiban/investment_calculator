import requests
from requests.adapters import HTTPAdapter
from dataclasses import dataclass
from typing import Any, TypedDict

from app.moex_trust import build_moex_ssl_context


class TradingModes(TypedDict):
    shares: list[str]
    bonds: list[str]


MOEX_ORIGIN = 'https://iss.moex.com'
BASE_URL = f'{MOEX_ORIGIN}/iss/engines/stock/markets'
TRADING_MODES: TradingModes = {
    'shares': ['TQBR', 'TQTF'],
    'bonds': ['TQCB', 'TQOB', 'TQIR']
}


@dataclass(frozen=True)
class BondQuote:
    """Рыночные данные облигации с MOEX.

    ``last_pct`` — LAST в процентах от номинала (так облигации котируются
    на MOEX); ``face_value`` — номинал в валюте ``face_unit``;
    ``accrued_int`` — НКД в рублях на одну бумагу.
    """

    last_pct: float
    face_value: float
    face_unit: str
    accrued_int: float


class MoexHTTPAdapter(HTTPAdapter):
    """HTTP-адаптер с доверием сертификатам MOEX.

    Сертификат MOEX выпущен Russian Trusted Sub CA. Корневой сертификат
    этого центра не входит в стандартный набор certifi/Windows, поэтому
    добавляем его только для запросов к iss.moex.com. Проверка TLS и
    имени хоста остаются включёнными.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._ssl_context = build_moex_ssl_context()
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        kwargs['ssl_context'] = self._ssl_context
        return super().init_poolmanager(*args, **kwargs)

    def build_connection_pool_key_attributes(
        self,
        request: requests.PreparedRequest,
        verify: bool | str | None,
        cert: tuple[str, str] | str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(
            request,
            verify,
            cert,
        )
        # В новых версиях requests параметры проверки TLS задаются для
        # каждого запроса. Наш контекст должен иметь приоритет над
        # стандартным набором CA, иначе Russian Trusted Root CA потеряется.
        pool_kwargs['ssl_context'] = self._ssl_context
        pool_kwargs['cert_reqs'] = 'CERT_REQUIRED'
        return host_params, pool_kwargs


class MoexClient:
    """Клиент для получения данных с MOEX API"""

    def __init__(self):
        self.session = requests.Session()
        self.session.mount(f'{MOEX_ORIGIN}/', MoexHTTPAdapter())
        self._cache: dict[str, Any] = {}

    def _get_data(self, url: str, section: str) -> list[list]:
        """Получает данные с MOEX с кэшированием"""

        if url in self._cache:
            return self._cache[url]

        try:
            response = self.session.get(url, timeout=10)
            response.raise_for_status()
        except requests.RequestException as e:
            raise ConnectionError(f"Ошибка запроса к MOEX: {url}\n{e}")

        data = response.json()[section]['data']
        self._cache[url] = data
        return data

    def get_last_prices(self, tickers: list[str]) -> dict[str, float | None]:
        """Получает последние цены акций (в валюте торгов)."""

        prices: dict[str, float | None] = {}

        for board in TRADING_MODES['shares']:
            url = (f"{BASE_URL}/shares/boards/{board}/securities.json"
                   f"?iss.meta=off&iss.only=marketdata&marketdata.columns=SECID,LAST")
            data = self._get_data(url, 'marketdata')

            for row in data:
                ticker, last_price = row[0], row[1]
                if ticker in tickers:
                    prices[ticker] = last_price

        return prices

    def get_bond_quotes(self, tickers: list[str]) -> dict[str, BondQuote]:
        """Получает LAST, номинал, валюту номинала и НКД облигаций.

        LAST возвращается как есть — в процентах от номинала. Переводить его
        в рубли нужно с учётом ``FACEVALUE``, ``FACEUNIT`` и курса валюты.
        """

        wanted = set(tickers)
        if not wanted:
            return {}

        last_pct: dict[str, float] = {}
        for board in TRADING_MODES['bonds']:
            url = (f"{BASE_URL}/bonds/boards/{board}/securities.json"
                   f"?iss.meta=off&iss.only=marketdata&marketdata.columns=SECID,LAST")
            data = self._get_data(url, 'marketdata')

            for row in data:
                ticker, last_price = row[0], row[1]
                if ticker in wanted and last_price is not None:
                    last_pct[ticker] = float(last_price)

        quotes: dict[str, BondQuote] = {}
        for board in TRADING_MODES['bonds']:
            url = (f"{BASE_URL}/bonds/boards/{board}/securities.json"
                   f"?iss.meta=off&iss.only=securities"
                   f"&securities.columns=SECID,FACEVALUE,FACEUNIT,ACCRUEDINT")
            data = self._get_data(url, 'securities')

            for row in data:
                ticker, face_value, face_unit, accrued_int = row[0], row[1], row[2], row[3]
                if ticker not in last_pct or ticker in quotes:
                    continue
                if face_value is None or not face_unit:
                    continue
                quotes[ticker] = BondQuote(
                    last_pct=last_pct[ticker],
                    face_value=float(face_value),
                    face_unit=str(face_unit),
                    accrued_int=float(accrued_int or 0.0),
                )

        return quotes
