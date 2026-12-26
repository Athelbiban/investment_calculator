"""Описание параметров, которые запрашивает мастер первичной настройки.

Модуль намеренно не читает переменные окружения и не обращается к ``app.config``.
Благодаря этому его можно безопасно импортировать до завершения настройки.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Literal


SettingKind = Literal['text', 'port', 'file', 'spreadsheet']


@dataclass(frozen=True)
class SettingSpec:
    """Метаданные одного параметра конфигурации."""

    key: str
    section: str
    prompt: str
    description: str
    default: str | None = None
    secret: bool = False
    kind: SettingKind = 'text'


# Порядок элементов определяет порядок вопросов мастера и разделов в .env.
SETTINGS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key='MAIL_USERNAME',
        section='ПОЧТА (IMAP)',
        prompt='Логин почты (email)',
        description='Логин почты для IMAP',
    ),
    SettingSpec(
        key='MAIL_PASSWORD',
        section='ПОЧТА (IMAP)',
        prompt='Пароль приложения для почты',
        description='Пароль приложения для IMAP',
        secret=True,
    ),
    SettingSpec(
        key='BROKERAGE_ACCOUNT_NUMBER',
        section='ПОЧТА (IMAP)',
        prompt='Номер брокерского счёта',
        description='Номер брокерского счёта',
    ),
    SettingSpec(
        key='IMAP_SERVER',
        section='ПОЧТА (IMAP)',
        prompt='IMAP-сервер (например, imap.mail.ru)',
        description='IMAP-сервер',
    ),
    SettingSpec(
        key='IMAP_FOLDER',
        section='ПОЧТА (IMAP)',
        prompt='IMAP-папка с отчётами',
        description='IMAP-папка с отчётами',
        default='INBOX',
    ),
    SettingSpec(
        key='DB_NAME',
        section='БАЗА ДАННЫХ POSTGRESQL',
        prompt='Имя базы данных',
        description='Имя базы данных PostgreSQL',
    ),
    SettingSpec(
        key='DB_USER',
        section='БАЗА ДАННЫХ POSTGRESQL',
        prompt='Пользователь базы данных',
        description='Пользователь базы данных PostgreSQL',
    ),
    SettingSpec(
        key='DB_PASSWORD',
        section='БАЗА ДАННЫХ POSTGRESQL',
        prompt='Пароль пользователя базы данных',
        description='Пароль пользователя PostgreSQL',
        secret=True,
    ),
    SettingSpec(
        key='DB_HOST',
        section='БАЗА ДАННЫХ POSTGRESQL',
        prompt='Хост базы данных',
        description='Хост PostgreSQL',
        default='localhost',
    ),
    SettingSpec(
        key='DB_PORT',
        section='БАЗА ДАННЫХ POSTGRESQL',
        prompt='Порт базы данных',
        description='Порт PostgreSQL',
        default='5432',
        kind='port',
    ),
    SettingSpec(
        key='SERVICE_ACCOUNT_FILE',
        section='GOOGLE ТАБЛИЦА',
        prompt='Путь к JSON-файлу сервисного аккаунта Google',
        description='Путь к JSON-файлу сервисного аккаунта Google',
        kind='file',
    ),
    SettingSpec(
        key='SPREADSHEET_ID',
        section='GOOGLE ТАБЛИЦА',
        prompt='ID Google-таблицы или ссылка на неё',
        description='ID Google-таблицы',
        kind='spreadsheet',
    ),
    SettingSpec(
        key='WORKSHEET_NAME',
        section='GOOGLE ТАБЛИЦА',
        prompt='Имя листа в Google-таблице',
        description='Имя листа Google-таблицы',
        default='Portfolio',
    ),
)

SETTINGS_BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in SETTINGS}


def is_placeholder(value: str | None) -> bool:
    """Похоже ли значение на заглушку из примера, а не на реальную настройку."""
    if not value:
        return False
    stripped = value.strip()
    return bool(re.match(r'^your_', stripped, flags=re.IGNORECASE)) or (
        stripped.startswith('<') and stripped.endswith('>')
    )


def normalize_setting_value(spec: SettingSpec, value: str) -> str:
    """Приводит пользовательский ввод к виду, пригодному для сохранения."""
    if spec.secret:
        # Пароли не обрезаем: пробелы могут быть частью пароля.
        return value

    normalized = value.strip()

    if spec.kind == 'port':
        try:
            return str(int(normalized))
        except ValueError:
            return normalized

    if spec.kind == 'spreadsheet':
        match = re.search(r'/spreadsheets/d/([^/?#]+)', normalized)
        if match and 'docs.google.com' in normalized:
            return match.group(1)

    return normalized


def validate_service_account_file(path: Path) -> str | None:
    """Проверяет JSON сервисного аккаунта, не раскрывая его содержимое."""
    if not path.exists():
        return f'Файл не найден: {path}'
    if not path.is_file():
        return f'Указанный путь не является файлом: {path}'

    try:
        payload = json.loads(path.read_text(encoding='utf-8-sig'))
    except OSError as exc:
        return f'Не удалось прочитать файл: {exc}'
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 'Файл не является корректным JSON.'

    if not isinstance(payload, dict) or payload.get('type') != 'service_account':
        return (
            'Ожидается JSON сервисного аккаунта Google '
            '(type = "service_account").'
        )
    if not payload.get('private_key') or not payload.get('client_email'):
        return 'В JSON отсутствует private_key или client_email.'
    return None


def validate_setting_value(spec: SettingSpec, value: str) -> str | None:
    """Возвращает текст ошибки для значения или ``None``, если оно корректно."""
    if not value:
        return 'Значение не может быть пустым.'
    if is_placeholder(value):
        return 'Похоже на значение-заглушку из примера. Введите реальное значение.'

    if spec.kind == 'port':
        try:
            port = int(value)
        except ValueError:
            return 'Порт должен быть целым числом от 1 до 65535.'
        if not 1 <= port <= 65535:
            return 'Порт должен быть целым числом от 1 до 65535.'

    if spec.kind == 'file':
        return validate_service_account_file(Path(value))

    if spec.kind == 'spreadsheet':
        if not re.fullmatch(r'[A-Za-z0-9_-]+', value):
            return 'Не удалось распознать ID Google Таблицы.'

    return None
