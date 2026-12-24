import sys
import os
from pathlib import Path
from dotenv import load_dotenv
from platformdirs import user_data_dir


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
APP_DATA_DIR: Path = Path(
    user_data_dir(appname='InvestmentCalculator', appauthor='StasVostrov')
)
APP_DATA_DIR.mkdir(parents=True, exist_ok=True)

# =========================================
# .env LOADING
# =========================================
ENV_PATH: Path = APP_DATA_DIR / '.env'
load_dotenv(dotenv_path=ENV_PATH, override=False)

# =========================================
# МЕТАДАННЫЕ ОБЯЗАТЕЛЬНЫХ ПЕРЕМЕННЫХ
# =========================================
_REQUIRED_STR_VARS: dict[str, str] = {
    'BROKERAGE_ACCOUNT_NUMBER': 'Номер брокерского счёта',
    'IMAP_SERVER': 'IMAP-сервер (например, imap.mail.ru)',
    'IMAP_FOLDER': 'IMAP-папка с отчётами (например, INBOX)',
    'DB_NAME': 'Имя базы данных PostgreSQL',
    'DB_USER': 'Пользователь базы данных',
    'DB_PASSWORD': 'Пароль пользователя БД',
    'DB_HOST': 'Хост базы данных (например, localhost)',
    'DB_PORT': 'Порт базы данных (например, 5432)',
    'SPREADSHEET_ID': 'ID Google-таблицы',
    'WORKSHEET_NAME': 'Имя листа в Google-таблице',
}
_REQUIRED_FILE_VARS: dict[str, str] = {
    'SERVICE_ACCOUNT_FILE': 'Путь к JSON-файлу сервисного аккаунта Google',
}
_OPTIONAL_ENV_VARS: tuple[str, ...] = ('MAIL_USERNAME', 'MAIL_PASSWORD')


def _resolve_file(value: str) -> Path:
    """Резолвит путь к файлу: относительный — от PROJECT_ROOT, абсолютный — как есть."""
    p = Path(value).expanduser()
    return p if p.is_absolute() else PROJECT_ROOT / p


# =========================================
# ВАЛИДАЦИЯ БЕЗ ПАДЕНИЯ
# =========================================
def get_missing_config() -> dict[str, str]:
    """
    Возвращает {ключ: описание} отсутствующих обязательных переменных.
    НИКОГДА не бросает исключений — безопасно вызывать из bootstrap.
    """
    missing: dict[str, str] = {}

    for key, desc in _REQUIRED_STR_VARS.items():
        if not os.getenv(key):
            missing[key] = desc

    for key, desc in _REQUIRED_FILE_VARS.items():
        value = os.getenv(key)
        if not value:
            missing[key] = desc
        else:
            path = _resolve_file(value)
            if not path.exists():
                missing[key] = f"{desc} (файл не найден: {path})"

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
# ЛЕНИВОЕ ЧТЕНИЕ ОБЯЗАТЕЛЬНЫХ / WIZARD-ПЕРЕМЕННЫХ
# =========================================
def __getattr__(name: str) -> str | None:
    """
    Ленивая загрузка переменных, которые могут отсутствовать на момент импорта.
    Вызывается только если атрибут не найден в словаре модуля.

    Поведение:
    - обязательные: бросают EnvironmentError при обращении, если не заданы
    - optional (MAIL_USERNAME/MAIL_PASSWORD): возвращают None, если не заданы

    Свежесть: каждое обращение читает os.environ заново, поэтому после
    reload_env() значения подхватываются автоматически.
    """
    if name in _REQUIRED_STR_VARS:
        value = os.getenv(name)
        if not value:
            raise EnvironmentError(
                f"Переменная '{name}' не задана. "
                f"Запустите мастер настройки: {Path(sys.argv[0]).name} --setup"
            )
        return value

    if name in _REQUIRED_FILE_VARS:
        value = os.getenv(name)
        if not value:
            raise EnvironmentError(
                f"Переменная '{name}' не задана. "
                f"Запустите мастер настройки: {Path(sys.argv[0]).name} --setup"
            )
        path = _resolve_file(value)
        if not path.exists():
            raise EnvironmentError(
                f"Файл '{path}' ({name}) не найден. "
                f"Запустите мастер настройки: {Path(sys.argv[0]).name} --setup"
            )
        return str(path)

    if name in _OPTIONAL_ENV_VARS:
        return os.getenv(name)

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

APP_LOG: str = os.getenv('APP_LOG') or str(APP_DATA_DIR / 'logs' / 'app.log')

GSHEETS_SCOPES: list[str] = [
    'https://www.googleapis.com/auth/spreadsheets',
    'https://www.googleapis.com/auth/drive',
]
