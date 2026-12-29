import sys
import os
from pathlib import Path
from dotenv import load_dotenv
from platformdirs import user_data_dir

from app.setup_schema import (
    SETTINGS,
    SETTINGS_BY_KEY,
    is_placeholder,
    normalize_setting_value,
)


# =========================================
# ROOT PROJECT DIRECTORY
# =========================================
if getattr(sys, 'frozen', False):
    PROJECT_ROOT = Path(sys.executable).parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parent.parent

# =========================================
# APP_DATA_DIR (создаётся идемпотентно)
# =========================================
# Windows: %LOCALAPPDATA%\InvestmentCalculator
# Linux: ~/.local/share/InvestmentCalculator
APP_DATA_DIR: Path = Path(
    user_data_dir(appname='InvestmentCalculator', appauthor=False)
)
APP_DATA_DIR.mkdir(parents=True, exist_ok=True)

# =========================================
# .env LOADING
# =========================================
ENV_PATH: Path = APP_DATA_DIR / '.env'
load_dotenv(dotenv_path=ENV_PATH, override=False)

GOOGLE_CREDENTIALS_DIR: Path = APP_DATA_DIR / 'credentials'
GOOGLE_SERVICE_ACCOUNT_FILE: Path = (
    GOOGLE_CREDENTIALS_DIR / 'google-service-account.json'
)


def resolve_file_path(value: str) -> Path:
    """Резолвит путь к файлу: относительный — от PROJECT_ROOT, абсолютный — как есть."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


# =========================================
# ВАЛИДАЦИЯ БЕЗ ПАДЕНИЯ
# =========================================
def get_missing_config() -> dict[str, str]:
    """
    Возвращает {ключ: описание} отсутствующих обязательных переменных.
    НИКОГДА не бросает исключений — безопасно вызывать из bootstrap.
    """
    missing: dict[str, str] = {}

    for spec in SETTINGS:
        value = os.getenv(spec.key)
        if not value or is_placeholder(value):
            missing[spec.key] = spec.description
            continue

        if spec.kind == 'file' and not resolve_file_path(value).exists():
            missing[spec.key] = (
                f"{spec.description} (файл не найден: {resolve_file_path(value)})"
            )

    return missing


def is_configured() -> bool:
    """True, если все обязательные переменные заданы и файлы существуют."""
    return not get_missing_config()


def validate_config() -> None:
    """
    Бросает EnvironmentError, если конфигурация неполная.
    Вызывать ПОСЛЕ работы мастера настройки.
    """
    missing = get_missing_config()
    if missing:
        lines = [f"  - {key}: {desc}" for key, desc in missing.items()]
        raise EnvironmentError(
            "Конфигурация не завершена. Отсутствуют:\n"
            + "\n".join(lines)
            + f"\n\nЗапустите мастер настройки: {Path(sys.argv[0]).name} --setup"
        )


def reload_env() -> None:
    """Перезагружает .env с override=True (для применения изменений мастера)."""
    load_dotenv(dotenv_path=ENV_PATH, override=True)


# =========================================
# ЛЕНИВОЕ ЧТЕНИЕ ОБЯЗАТЕЛЬНЫХ ПЕРЕМЕННЫХ
# =========================================
def get_setting(key: str) -> str:
    """Возвращает нормализованное значение обязательной настройки."""
    spec = SETTINGS_BY_KEY[key]
    value = os.getenv(key)

    if not value or is_placeholder(value):
        raise EnvironmentError(
            f"Переменная '{key}' не задана. "
            f"Запустите мастер настройки: {Path(sys.argv[0]).name} --setup"
        )

    if spec.kind == 'file':
        path = resolve_file_path(value)
        if not path.exists():
            raise EnvironmentError(
                f"Файл '{path}' ({key}) не найден. "
                f"Запустите мастер настройки: {Path(sys.argv[0]).name} --setup"
            )
        return str(path)

    return normalize_setting_value(spec, value)


def __getattr__(name: str) -> str:
    """
    Ленивая загрузка переменных, которые могут отсутствовать на момент импорта.

    Вызывается только если атрибут не найден в словаре модуля. Каждое
    обращение читает os.environ заново, поэтому значения, загруженные
    после запуска мастера, подхватываются автоматически.
    """
    if name in SETTINGS_BY_KEY:
        return get_setting(name)

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# =========================================
# ОПЦИОНАЛЬНЫЕ / ДЕФОЛТНЫЕ ПЕРЕМЕННЫЕ
# =========================================
REPORTS_DIR: str | None = os.getenv('REPORTS_DIR') or None
CSV_DIR: str | None = os.getenv('CSV_DIR') or None
LOGS_DIR: str | None = os.getenv('LOGS_DIR') or None

CSV_PORTFOLIO: str = (
    os.getenv('CSV_PORTFOLIO') or str(APP_DATA_DIR / 'csv' / 'portfolio.csv')
)
CSV_TRANSACTIONS: str = (
    os.getenv('CSV_TRANSACTIONS') or str(APP_DATA_DIR / 'csv' / 'transactions.csv')
)
CSV_CASHFLOW: str = (
    os.getenv('CSV_CASHFLOW') or str(APP_DATA_DIR / 'csv' / 'cashflow.csv')
)
CSV_SECURITIES_MOVE: str = (
    os.getenv('CSV_SECURITIES_MOVE')
    or str(APP_DATA_DIR / 'csv' / 'securities_move.csv')
)
CSV_SECURITIES_REFERENCE: str = (
    os.getenv('CSV_SECURITIES_REFERENCE')
    or str(APP_DATA_DIR / 'csv' / 'securities_reference.csv')
)
CSV_PORTFOLIO_HISTORY: str = (
    os.getenv('CSV_PORTFOLIO_HISTORY')
    or str(APP_DATA_DIR / 'csv' / 'portfolio_history.csv')
)

# Ручные и автоматически найденные сплиты лежат в отдельном подкаталоге csv.
SPLITS_DIR: str = (
    os.getenv('SPLITS_DIR')
    or str(Path(CSV_PORTFOLIO).parent / 'splits')
)
MANUAL_SPLITS_FILE: str = (
    os.getenv('MANUAL_SPLITS_FILE')
    or str(Path(SPLITS_DIR) / 'manual_splits.csv')
)
DETECTED_SPLITS_FILE: str = (
    os.getenv('DETECTED_SPLITS_FILE')
    or str(Path(SPLITS_DIR) / 'detected_splits.csv')
)

APP_LOG: str = os.getenv('APP_LOG') or str(APP_DATA_DIR / 'logs' / 'app.log')

GSHEETS_SCOPES: list[str] = [
    'https://www.googleapis.com/auth/spreadsheets',
    'https://www.googleapis.com/auth/drive',
]
