"""Необязательная мягкая проверка внешних подключений.

Проверка не изменяет данные и никогда не завершает приложение из-за
недоступного сервиса. При неудаче выводится предупреждение; настройки
при этом остаются сохранёнными.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import imaplib
import os

import app.config as config
from app.setup_schema import validate_service_account_file


@dataclass(frozen=True)
class CheckResult:
    """Результат одной необязательной проверки."""

    name: str
    ok: bool
    message: str


CheckFunc = Callable[[], CheckResult]
OutputFunc = Callable[[str], None]


def run_verification(
    *,
    checks: Sequence[CheckFunc] | None = None,
    output_func: OutputFunc | None = None,
) -> bool:
    """Проверяет IMAP, PostgreSQL и Google Таблицу.

    Returns:
        ``True``, если все проверки прошли успешно, иначе ``False``.
        Результат не является ошибкой запуска: вызывающий код может
        проигнорировать его и выйти с обычным кодом возврата.
    """
    write_line = output_func or print

    write_line('')
    write_line('=' * 60)
    write_line('  Проверка подключений InvestmentCalculator')
    write_line('=' * 60)

    missing = config.get_missing_config()
    if missing:
        write_line('[ВНИМАНИЕ] Конфигурация неполна — проверка не выполнялась.')
        for key, description in missing.items():
            write_line(f'  - {key}: {description}')
        write_line('Запустите мастер настройки: --setup')
        return False

    check_functions = tuple(checks) if checks is not None else (
        check_imap,
        check_database,
        check_google_sheets,
    )

    results: list[CheckResult] = []
    for check in check_functions:
        try:
            result = check()
        except Exception as exc:
            result = CheckResult(
                name=getattr(check, '__name__', 'проверка'),
                ok=False,
                message=(
                    'внутренняя ошибка проверки: '
                    f'{type(exc).__name__}: {_safe_error(exc)}'
                ),
            )
        results.append(result)
        if result.ok:
            write_line(f'[OK] {result.name}: {result.message}')
        else:
            write_line(f'[ВНИМАНИЕ] {result.name}: {result.message}')

    failed = sum(not result.ok for result in results)
    write_line('')
    if failed:
        write_line(
            f'Есть предупреждения: {failed} из {len(results)}. '
            'Настройки сохранены, но для полноценной работы приложения '
            'нужно устранить причины и повторить: --verify.'
        )
        return False

    write_line('Все проверки пройдены. Настройки готовы к работе.')
    return True


def check_imap() -> CheckResult:
    """Проверяет вход в IMAP и доступность папки с отчётами."""
    name = 'IMAP'
    connection: imaplib.IMAP4_SSL | None = None
    try:
        imap = imaplib.IMAP4_SSL(config.IMAP_SERVER, timeout=10)
        connection = imap
        imap.login(config.MAIL_USERNAME, config.MAIL_PASSWORD)
        status, _ = imap.select(config.IMAP_FOLDER, readonly=True)
        if status != 'OK':
            return CheckResult(
                name,
                False,
                f"папка '{config.IMAP_FOLDER}' недоступна. Проверьте IMAP_FOLDER.",
            )
        return CheckResult(
            name,
            True,
            f"вход выполнен, папка '{config.IMAP_FOLDER}' доступна.",
        )
    except imaplib.IMAP4.error as exc:
        return CheckResult(
            name,
            False,
            'не удалось войти или открыть папку. Проверьте IMAP_SERVER, '
            'логин, пароль приложения и IMAP_FOLDER. '
            f'Ответ сервера: {_safe_error(exc)}',
        )
    except OSError as exc:
        return CheckResult(
            name,
            False,
            'сервер недоступен или соединение не защищено. '
            f'Проверьте IMAP_SERVER и доступ к сети: {_safe_error(exc)}',
        )
    finally:
        if connection is not None:
            try:
                connection.logout()
            except (imaplib.IMAP4.error, OSError):
                pass


def check_database() -> CheckResult:
    """Проверяет подключение к PostgreSQL и выполняет только SELECT 1."""
    name = 'PostgreSQL'
    try:
        import psycopg2
    except ImportError:
        return CheckResult(
            name,
            False,
            'не установлен драйвер psycopg2. Установите зависимости приложения.',
        )

    try:
        connection = psycopg2.connect(
            host=config.DB_HOST,
            port=int(config.DB_PORT),
            dbname=config.DB_NAME,
            user=config.DB_USER,
            password=config.DB_PASSWORD,
            connect_timeout=10,
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1')
                cursor.fetchone()
        finally:
            connection.close()
        return CheckResult(
            name,
            True,
            f"подключение к базе '{config.DB_NAME}' выполнено.",
        )
    except (ValueError, TypeError) as exc:
        return CheckResult(
            name,
            False,
            f'некорректный порт DB_PORT: {_safe_error(exc)}',
        )
    except Exception as exc:
        return CheckResult(
            name,
            False,
            f"не удалось подключиться к базе '{config.DB_NAME}'. "
            'Проверьте параметры DB_*, что сервер PostgreSQL запущен и база '
            f'создана. Ошибка: {_safe_error(exc)}',
        )


def check_google_sheets() -> CheckResult:
    """Проверяет доступ сервисного аккаунта к таблице и нужному листу."""
    name = 'Google Sheets'
    try:
        import gspread
        from google.oauth2.service_account import Credentials
    except ImportError:
        return CheckResult(
            name,
            False,
            'не установлены gspread/google-auth. Установите зависимости приложения.',
        )

    raw_credentials_path = os.getenv('SERVICE_ACCOUNT_FILE')
    if not raw_credentials_path:
        return CheckResult(name, False, 'не задан путь SERVICE_ACCOUNT_FILE.')
    credentials_path = config.resolve_file_path(raw_credentials_path)
    file_error = validate_service_account_file(credentials_path)
    if file_error is not None:
        return CheckResult(name, False, f'JSON сервисного аккаунта: {file_error}')

    try:
        credentials = Credentials.from_service_account_file(
            str(credentials_path),
            scopes=config.GSHEETS_SCOPES,
        )
        client = gspread.authorize(credentials)
        if hasattr(client, 'set_timeout'):
            client.set_timeout(15)
        spreadsheet = client.open_by_key(config.SPREADSHEET_ID)
        spreadsheet.worksheet(config.WORKSHEET_NAME)
        return CheckResult(
            name,
            True,
            f"таблица и лист '{config.WORKSHEET_NAME}' доступны.",
        )
    except Exception as exc:
        exception_name = type(exc).__name__
        if exception_name == 'WorksheetNotFound':
            return CheckResult(
                name,
                False,
                f"лист '{config.WORKSHEET_NAME}' не найден. "
                'Проверьте WORKSHEET_NAME.',
            )
        return CheckResult(
            name,
            False,
            'не удалось открыть таблицу или лист. Проверьте SPREADSHEET_ID, '
            f'WORKSHEET_NAME и доступ сервисного аккаунта. '
            f'Ошибка: {_safe_error(exc)}',
        )


def _safe_error(exc: BaseException, *, limit: int = 500) -> str:
    """Готовит сообщение об ошибке к выводу без секретов и переносов строк."""
    text = str(exc) or type(exc).__name__
    for key in ('MAIL_PASSWORD', 'DB_PASSWORD'):
        secret = os.getenv(key)
        if secret:
            text = text.replace(secret, '***')
    text = ' '.join(text.split())
    if len(text) > limit:
        text = text[: limit - 3] + '...'
    return text
