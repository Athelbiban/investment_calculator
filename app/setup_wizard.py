"""Мастер первичной настройки InvestmentCalculator.

Мастер создаёт и заполняет ``.env`` в пользовательском каталоге приложения.
Секретные значения вводятся без отображения на экране и не записываются в лог.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import getpass
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any

from dotenv import dotenv_values, set_key

import app.config as config
from app.setup_schema import (
    SETTINGS,
    SettingSpec,
    is_placeholder,
    normalize_setting_value,
    validate_service_account_file,
    validate_setting_value,
)


PromptFunc = Callable[[str], str]
OutputFunc = Callable[[str], None]


def run_wizard(
    *,
    force: bool = False,
    env_path: Path | None = None,
    credentials_dir: Path | None = None,
    input_func: PromptFunc | None = None,
    secret_input_func: PromptFunc | None = None,
    output_func: OutputFunc | None = None,
) -> bool:
    """Проводит пользователя по вопросам и сохраняет настройки в ``.env``.

    Args:
        force: не использовать значения существующего файла как значения
            по умолчанию.
        env_path: путь к сохраняемому файлу; по умолчанию ``config.ENV_PATH``.
        credentials_dir: каталог для JSON сервисного аккаунта; по умолчанию
            ``credentials`` рядом с ``.env`` (в APP_DATA_DIR).
        input_func: функция обычного ввода (подменяется в тестах).
        secret_input_func: функция скрытого ввода (подменяется в тестах).
        output_func: функция вывода сообщений (подменяется в тестах).

    Returns:
        ``True``, если настройки сохранены или не изменились;
        ``False``, если файл не удалось прочитать или записать.

    Исключения ``KeyboardInterrupt`` и ``EOFError`` не перехватываются:
    их обрабатывает bootstrap, завершая мастер без записи файла.
    """
    path = Path(env_path) if env_path is not None else config.ENV_PATH
    google_dir = (
        Path(credentials_dir)
        if credentials_dir is not None
        else path.parent / 'credentials'
    )
    read_input = input_func or input
    read_secret = secret_input_func or _read_secret_input
    write_line = output_func or print
    dialog_available = _can_use_dialog_for_text(input_func)
    use_dialog_for_text = False

    try:
        existing = {} if force else _read_existing_values(path)
    except (OSError, UnicodeError) as exc:
        write_line(f"[ОШИБКА] Не удалось прочитать {path}: {exc}")
        return False

    write_line('=' * 60)
    write_line('  Мастер настройки InvestmentCalculator')
    write_line('=' * 60)
    write_line('  Значение в квадратных скобках можно принять клавишей Enter.')
    if force:
        write_line('  Режим --force: текущие значения .env не используются.')
    write_line('')

    values: dict[str, str] = {}
    current_section = ''

    for spec in SETTINGS:
        if spec.section != current_section:
            current_section = spec.section
            write_line('')
            write_line(f'--- {current_section} ---')

        raw_existing = existing.get(spec.key)
        existing_value = (
            raw_existing
            if raw_existing and not is_placeholder(raw_existing)
            else None
        )

        if spec.key == 'SERVICE_ACCOUNT_FILE':
            try:
                values[spec.key] = _prepare_service_account(
                    existing_value=existing_value,
                    credentials_dir=google_dir,
                    read_input=read_input,
                    write_line=write_line,
                    allow_dialog=dialog_available,
                )
            except (OSError, ValueError) as exc:
                write_line(
                    f"[ОШИБКА] Не удалось подготовить JSON сервисного аккаунта "
                    f"в {google_dir}: {exc}"
                )
                return False
            continue

        if spec.secret:
            default_value = existing_value
        else:
            default_value = existing_value or spec.default

        prompt = _make_prompt(spec, default_value)
        empty_attempts = 0
        while True:
            if spec.secret:
                entered = read_secret(prompt)
            elif use_dialog_for_text:
                try:
                    entered = _read_text_dialog(prompt, default_value or '')
                except _SecretDialogUnavailable:
                    use_dialog_for_text = False
                    entered = read_input(prompt)
            else:
                entered = read_input(prompt)
                if (
                    not entered.strip()
                    and not default_value
                    and dialog_available
                ):
                    try:
                        entered = _read_text_dialog(prompt, '')
                    except _SecretDialogUnavailable:
                        pass
                    else:
                        use_dialog_for_text = True
                        write_line(
                            '  [ПОДСКАЗКА] Ввод в консоли не получен. '
                            'Оставшиеся поля открываются в отдельных окнах.'
                        )

            if not spec.secret and not entered.strip() and not default_value:
                empty_attempts += 1
                if empty_attempts >= 2:
                    write_line('  [ОШИБКА] Значение не может быть пустым.')
                    empty_attempts = 0
                continue
            empty_attempts = 0

            if spec.secret:
                if entered == '' and default_value is not None:
                    candidate = default_value
                else:
                    candidate = entered
            else:
                candidate = entered.strip() or (default_value or '')
                candidate = normalize_setting_value(spec, candidate)
                if spec.kind == 'file' and candidate:
                    candidate = str(config.resolve_file_path(candidate))

            error = validate_setting_value(spec, candidate)
            if error is None:
                values[spec.key] = candidate
                break

            write_line(f'  [ОШИБКА] {error}')

    changed = (
        force
        or not path.exists()
        or any(existing.get(spec.key) != values[spec.key] for spec in SETTINGS)
    )
    if not changed:
        write_line('')
        write_line(f'Изменений нет. Файл {path} не изменён.')
        return True

    try:
        backup = _write_env_atomic(
            path,
            values,
        )
    except (OSError, UnicodeError, ValueError) as exc:
        write_line('')
        write_line(f'[ОШИБКА] Не удалось сохранить настройки в {path}: {exc}')
        return False

    write_line('')
    if backup is not None:
        write_line(f'Резервная копия прежнего .env: {backup}')
    write_line(f'[ГОТОВО] Настройки сохранены: {path}')
    write_line('Проверить подключения можно командой --verify.')
    return True


def _read_existing_values(path: Path) -> dict[str, str]:
    """Читает текущий .env без интерполяции значений."""
    if not path.is_file():
        return {}
    parsed = dotenv_values(dotenv_path=path, interpolate=False, encoding='utf-8')
    return {key: value for key, value in parsed.items() if value is not None}


SERVICE_ACCOUNT_FILENAME = 'google-service-account.json'


class _SecretDialogUnavailable(RuntimeError):
    """Отдельное окно ввода недоступно, нужен запасной вариант."""


def _dialog_string(
    prompt: str,
    *,
    show: str | None = None,
    initialvalue: str = '',
) -> str:
    """Показывает модальное окно ввода и возвращает введённую строку."""
    try:
        import tkinter as tk
        from tkinter import simpledialog
    except ImportError as exc:
        raise _SecretDialogUnavailable from exc

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise _SecretDialogUnavailable from exc

    answer: str | None = None
    try:
        root.withdraw()
        try:
            root.attributes('-topmost', True)
        except tk.TclError:
            pass
        root.update_idletasks()
        options: dict[str, Any] = {
            'title': 'InvestmentCalculator',
            'prompt': prompt.rstrip(': ').rstrip(),
            'parent': root,
        }
        if show is not None:
            options['show'] = show
        if initialvalue:
            options['initialvalue'] = initialvalue
        answer = simpledialog.askstring(**options)
    except tk.TclError as exc:
        raise _SecretDialogUnavailable from exc
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass

    if answer is None:
        raise KeyboardInterrupt
    return answer


def _read_secret_dialog(prompt: str) -> str:
    """Запрашивает секрет в отдельном окне со скрытым полем ввода."""
    dialog_prompt = prompt.rstrip(': ').rstrip().replace(
        '[Enter — оставить текущее]',
        '[Оставьте поле пустым, чтобы сохранить текущее]',
    )
    return _dialog_string(dialog_prompt, show='*')


def _read_text_dialog(prompt: str, initialvalue: str = '') -> str:
    """Запрашивает обычный текст в отдельном окне."""
    return _dialog_string(prompt, initialvalue=initialvalue)


def _can_use_dialog_for_text(input_func: PromptFunc | None) -> bool:
    """Можно ли предложить окно ввода, если консоль вернула пустую строку."""
    return input_func is None and not sys.stdin.isatty()


def _read_secret_from_stdin(prompt: str) -> str:
    """Читает секрет из перенаправленного stdin без предупреждений getpass."""
    try:
        sys.stdout.write(prompt)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
        sys.stdout.write(prompt.encode(encoding, 'replace').decode(encoding))
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.rstrip('\r\n')


def _read_secret_input(prompt: str) -> str:
    """Скрытый ввод секрета в терминале, IDE или перенаправленном stdin.

    В Run-консоли PyCharm stdin не является терминалом, а штатный getpass
    пытается читать реальную консоль и может зависнуть. Для этого случая
    открывается небольшое окно со скрытым вводом. В остальных нестандартных
    консолях секрет читается из stdin напрямую, без технического
    предупреждения getpass о невозможности скрыть эхо.
    """
    windows_without_real_stdin = os.name == 'nt' and sys.stdin is not sys.__stdin__
    if not sys.stdin.isatty() or windows_without_real_stdin:
        if os.environ.get('PYCHARM_HOSTED'):
            try:
                return _read_secret_dialog(prompt)
            except _SecretDialogUnavailable:
                pass
        return _read_secret_from_stdin(prompt)

    return getpass.getpass(prompt)


def _prepare_service_account(
    *,
    existing_value: str | None,
    credentials_dir: Path,
    read_input: PromptFunc,
    write_line: OutputFunc,
    allow_dialog: bool = False,
) -> str:
    """Находит или копирует JSON сервисного аккаунта в пользовательский каталог."""
    credentials_dir.mkdir(parents=True, exist_ok=True)
    credentials_dir = credentials_dir.resolve()
    write_line(f'Каталог для JSON сервисного аккаунта: {credentials_dir}')

    if existing_value:
        existing_path = config.resolve_file_path(existing_value)
        if validate_service_account_file(existing_path) is None:
            if existing_path.parent == credentials_dir:
                return str(existing_path)
            target = _install_service_account(
                existing_path,
                credentials_dir / SERVICE_ACCOUNT_FILENAME,
            )
            write_line(f'JSON скопирован в пользовательский каталог: {target}')
            return str(target)
        write_line(
            'Ранее указанный JSON не найден или не прошёл проверку — '
            'укажите актуальный файл.'
        )

    instructions_printed = False
    while True:
        candidates = _find_service_account_files(credentials_dir)
        if candidates:
            chosen = _choose_service_account(
                candidates,
                credentials_dir,
                read_input,
                write_line,
            )
            write_line(f'Используется JSON: {chosen}')
            return str(chosen)

        if not instructions_printed:
            write_line('')
            write_line('JSON сервисного аккаунта в этом каталоге пока не найден.')
            write_line('Скопируйте скачанный JSON в этот каталог или вставьте полный')
            write_line('путь к файлу ниже — мастер скопирует его в пользовательский каталог.')
            write_line('Можно также скопировать файл вручную и нажать Enter для проверки.')
            instructions_printed = True

        path_prompt = 'Путь к JSON-файлу (Enter — проверить каталог): '
        entered = _strip_path_quotes(read_input(path_prompt).strip())
        if (
            not entered
            and allow_dialog
            and not _find_service_account_files(credentials_dir)
        ):
            try:
                entered = _strip_path_quotes(
                    _read_text_dialog(path_prompt, '').strip()
                )
            except _SecretDialogUnavailable:
                pass
        if not entered:
            write_line(
                '  JSON пока не найден. Скопируйте файл в каталог '
                f'и нажмите Enter ещё раз.'
            )
            continue

        source = _resolve_user_file(entered, credentials_dir)
        error = validate_service_account_file(source)
        if error is not None:
            write_line(f'  [ОШИБКА] {error}')
            continue

        try:
            target = _install_service_account(
                source,
                credentials_dir / SERVICE_ACCOUNT_FILENAME,
            )
        except (OSError, ValueError) as exc:
            write_line(f'  [ОШИБКА] Не удалось скопировать JSON: {exc}')
            continue

        write_line(f'JSON скопирован в пользовательский каталог: {target}')
        return str(target)

    # Цикл выше завершается только через return или исключение. Явный raise
    # нужен, чтобы анализатор типов не считал функцию возвращающей None.
    raise RuntimeError('Не удалось подготовить JSON сервисного аккаунта.')


def _find_service_account_files(directory: Path) -> list[Path]:
    """Возвращает корректные JSON-файлы сервисного аккаунта из каталога."""
    if not directory.is_dir():
        return []
    result: list[Path] = []
    for path in sorted(directory.iterdir(), key=lambda item: item.name.lower()):
        if not path.is_file() or path.suffix.lower() != '.json':
            continue
        if validate_service_account_file(path) is None:
            result.append(path)
    return result


def _choose_service_account(
    candidates: list[Path],
    credentials_dir: Path,
    read_input: PromptFunc,
    write_line: OutputFunc,
) -> Path:
    """Выбирает файл ключа, если в каталоге их несколько."""
    preferred = credentials_dir / SERVICE_ACCOUNT_FILENAME
    for candidate in candidates:
        if candidate.name == preferred.name:
            return candidate
    if len(candidates) == 1:
        return candidates[0]

    write_line('Найдено несколько JSON сервисного аккаунта:')
    for index, candidate in enumerate(candidates, start=1):
        write_line(f'  {index}. {candidate.name}')
    while True:
        choice = read_input('Выберите номер файла [1]: ').strip() or '1'
        if choice.isdigit() and 1 <= int(choice) <= len(candidates):
            return candidates[int(choice) - 1]
        write_line('  [ОШИБКА] Введите номер файла из списка.')


def _strip_path_quotes(value: str) -> str:
    """Убирает кавычки, которые Windows добавляет при копировании пути файла."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
        return value[1:-1].strip()
    return value


def _resolve_user_file(entered: str, credentials_dir: Path) -> Path:
    """Разрешает путь, введённый пользователем, не требуя абсолютного пути."""
    raw = Path(_strip_path_quotes(entered)).expanduser()
    if raw.is_absolute():
        return raw.resolve()

    in_credentials = credentials_dir / raw
    if in_credentials.exists():
        return in_credentials.resolve()
    return (Path.cwd() / raw).resolve()


def _install_service_account(source: Path, target: Path) -> Path:
    """Приватно копирует проверенный JSON в управляемый каталог."""
    source = source.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if source == target:
        return target

    fd, temp_name = tempfile.mkstemp(
        prefix=f'.{target.name}.',
        suffix='.tmp',
        dir=str(target.parent),
    )
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        _set_private_permissions(temp_path)
        shutil.copyfile(source, temp_path)
        error = validate_service_account_file(temp_path)
        if error is not None:
            raise ValueError(f'скопированный JSON не прошёл проверку: {error}')
        _set_private_permissions(temp_path)
        if target.exists():
            _backup_existing(target)
        os.replace(temp_path, target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return target


def _make_prompt(spec: SettingSpec, default_value: str | None) -> str:
    if spec.secret:
        if default_value is not None:
            return f'{spec.prompt} [Enter — оставить текущее]: '
        return f'{spec.prompt}: '

    if default_value:
        return f'{spec.prompt} [{default_value}]: '
    return f'{spec.prompt}: '


def _set_private_permissions(path: Path) -> None:
    """Ограничивает доступ к файлу владельцем на POSIX-системах."""
    if os.name != 'nt':
        os.chmod(path, 0o600)


def _backup_existing(path: Path) -> Path:
    """Создаёт приватную резервную копию существующего файла."""
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup = path.with_name(f'{path.name}.bak-{stamp}')
    suffix = 1
    while backup.exists():
        backup = path.with_name(f'{path.name}.bak-{stamp}-{suffix}')
        suffix += 1

    shutil.copyfile(path, backup)
    _set_private_permissions(backup)
    return backup


def _write_env_atomic(
    path: Path,
    values: dict[str, str],
) -> Path | None:
    """Собирает .env во временном файле и атомарно заменяет целевой файл."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f'{path.name}.',
        suffix='.tmp',
        dir=str(path.parent),
    )
    os.close(fd)
    temp_path = Path(temp_name)
    backup: Path | None = None

    try:
        _set_private_permissions(temp_path)

        if path.exists():
            shutil.copyfile(path, temp_path)

        for spec in SETTINGS:
            set_key(
                temp_path,
                spec.key,
                values[spec.key],
                quote_mode='always',
                encoding='utf-8',
            )

        written = _read_existing_values(temp_path)
        if any(written.get(spec.key) != values[spec.key] for spec in SETTINGS):
            raise ValueError(
                'после записи значения не совпали с введёнными; '
                'возможно, в пароле есть непечатаемые символы'
            )

        _set_private_permissions(temp_path)
        if path.exists():
            backup = _backup_existing(path)
        os.replace(temp_path, path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise

    return backup
