"""Тесты мастера первичной настройки и мягкой проверки подключений."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import importlib.util
import imaplib
import json
import os
from pathlib import Path
import stat
import ssl
import sys
import tempfile
import unittest
from unittest import mock

from dotenv import dotenv_values, set_key
from platformdirs import user_data_dir
import requests


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app.config as config
import app.bootstrap as bootstrap
from app.moex_client import BASE_URL, MoexClient, MoexHTTPAdapter, MOEX_ORIGIN
from app.moex_trust import MOEX_ROOT_CA_SHA256, build_moex_ssl_context
from app.setup_schema import (
    SETTINGS,
    SETTINGS_BY_KEY,
    is_placeholder,
    normalize_setting_value,
    validate_service_account_file,
    validate_setting_value,
)
from app.setup_wizard import run_wizard
from app import setup_wizard
from app import verify


def make_service_account(directory: Path, name: str = 'service-account.json') -> Path:
    path = directory / name
    path.write_text(
        json.dumps(
            {
                'type': 'service_account',
                'private_key': '-----BEGIN PRIVATE KEY-----\\ntest\\n-----END PRIVATE KEY-----\\n',
                'client_email': 'calculator@example.iam.gserviceaccount.com',
            }
        ),
        encoding='utf-8',
    )
    return path


class Responder:
    """Возвращает заранее заданные ответы по фрагменту текста приглашения."""

    def __init__(self, answers: dict[str, str | list[str] | None]):
        self.answers = answers
        self.seen_prompts: list[str] = []
        self._positions: dict[str, int] = {}

    def __call__(self, prompt: str) -> str:
        self.seen_prompts.append(prompt)
        for fragment, answer in self.answers.items():
            if fragment in prompt:
                if answer is None:
                    return ''
                if isinstance(answer, list):
                    position = self._positions.get(fragment, 0)
                    self._positions[fragment] = position + 1
                    return answer[min(position, len(answer) - 1)]
                return answer
        return ''


def valid_answers(service_account: Path, **overrides: str | list[str] | None) -> dict[str, str | list[str] | None]:
    answers: dict[str, str | list[str] | None] = {
        'Логин почты': 'investor@example.com',
        'Номер брокерского счёта': '12345678',
        'IMAP-сервер': 'imap.example.com',
        'Имя базы данных': 'portfolio',
        'Пользователь базы данных': 'portfolio_user',
        'Путь к JSON-файлу': str(service_account),
        'ID Google-таблицы': (
            'https://docs.google.com/spreadsheets/d/abc_123-XYZ/edit#gid=0'
        ),
    }
    answers.update(overrides)
    return answers


def valid_secret_answers(**overrides: str | list[str] | None) -> dict[str, str | list[str] | None]:
    answers: dict[str, str | list[str] | None] = {
        'Пароль приложения': "app pass #1 'quoted' \\ $HOME",
        'Пароль пользователя базы данных': 'db:p@ss #1 with spaces',
    }
    answers.update(overrides)
    return answers


class SchemaTests(unittest.TestCase):
    def test_example_contains_all_settings(self) -> None:
        example = dotenv_values(
            PROJECT_ROOT / '.env.example',
            interpolate=False,
        )
        for spec in SETTINGS:
            self.assertIn(spec.key, example)

    def test_placeholder_detection(self) -> None:
        self.assertTrue(is_placeholder('your_db_password'))
        self.assertTrue(is_placeholder('  YOUR_VALUE  '))
        self.assertTrue(is_placeholder('<absolute path>'))
        self.assertFalse(is_placeholder('portfolio_db'))
        self.assertFalse(is_placeholder(''))

    def test_port_normalization_and_validation(self) -> None:
        spec = SETTINGS_BY_KEY['DB_PORT']
        self.assertEqual(normalize_setting_value(spec, ' 05432 '), '5432')
        self.assertIsNone(validate_setting_value(spec, '5432'))
        self.assertIsNotNone(validate_setting_value(spec, '65536'))
        self.assertIsNotNone(validate_setting_value(spec, 'not-a-port'))
        self.assertIsNotNone(validate_setting_value(spec, ''))

    def test_spreadsheet_url_normalized(self) -> None:
        spec = SETTINGS_BY_KEY['SPREADSHEET_ID']
        normalized = normalize_setting_value(
            spec,
            'https://docs.google.com/spreadsheets/d/abc_123-XYZ/edit#gid=0',
        )
        self.assertEqual(normalized, 'abc_123-XYZ')
        self.assertIsNone(validate_setting_value(spec, normalized))
        shared_url = (
            'https://docs.google.com/spreadsheets/d/'
            '166ISbD_vu36NuBBDPetkY8qWl2reV0excTN2faN-yiw/edit?usp=sharing'
        )
        self.assertEqual(
            normalize_setting_value(spec, shared_url),
            '166ISbD_vu36NuBBDPetkY8qWl2reV0excTN2faN-yiw',
        )
        self.assertIsNotNone(validate_setting_value(spec, 'https://example.com/nope'))

    def test_service_account_json_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            good = make_service_account(tmp)
            self.assertIsNone(validate_service_account_file(good))

            broken = tmp / 'broken.json'
            broken.write_text('{not json', encoding='utf-8')
            self.assertIsNotNone(validate_service_account_file(broken))

            wrong_type = tmp / 'wrong-type.json'
            wrong_type.write_text(
                json.dumps({'type': 'authorized_user', 'private_key': 'x'}),
                encoding='utf-8',
            )
            self.assertIsNotNone(validate_service_account_file(wrong_type))

            absent = tmp / 'absent.json'
            self.assertIsNotNone(validate_service_account_file(absent))


class ConfigTests(unittest.TestCase):
    def test_app_data_dir_has_no_author_component(self) -> None:
        expected = Path(
            user_data_dir(appname='InvestmentCalculator', appauthor=False)
        )
        self.assertEqual(config.APP_DATA_DIR, expected)
        self.assertNotIn('StasVostrov', config.APP_DATA_DIR.parts)
        self.assertEqual(config.ENV_PATH, config.APP_DATA_DIR / '.env')
        self.assertEqual(
            config.GOOGLE_CREDENTIALS_DIR,
            config.APP_DATA_DIR / 'credentials',
        )
        self.assertEqual(
            config.GOOGLE_SERVICE_ACCOUNT_FILE,
            config.GOOGLE_CREDENTIALS_DIR / 'google-service-account.json',
        )

    def test_missing_config_includes_mail_credentials(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            missing = config.get_missing_config()
        self.assertIn('MAIL_USERNAME', missing)
        self.assertIn('MAIL_PASSWORD', missing)
        self.assertIn('DB_PASSWORD', missing)
        self.assertIn('SERVICE_ACCOUNT_FILE', missing)

    def test_missing_config_recognizes_placeholders_and_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service_account = make_service_account(Path(directory))
            env = {
                spec.key: 'valid-value'
                for spec in SETTINGS
            }
            env['DB_PORT'] = '5432'
            env['SERVICE_ACCOUNT_FILE'] = str(service_account)

            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(config.get_missing_config(), {})
                os.environ['MAIL_PASSWORD'] = 'your_app_password'
                os.environ['SERVICE_ACCOUNT_FILE'] = str(
                    Path(directory) / 'absent.json'
                )
                missing = config.get_missing_config()

        self.assertIn('MAIL_PASSWORD', missing)
        self.assertIn('SERVICE_ACCOUNT_FILE', missing)

    def test_get_setting_normalizes_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service_account = make_service_account(Path(directory))
            env = {
                'DB_PORT': ' 05432 ',
                'SPREADSHEET_ID': (
                    'https://docs.google.com/spreadsheets/d/id_from_url/edit'
                ),
                'SERVICE_ACCOUNT_FILE': str(service_account),
                'DB_PASSWORD': ' password with spaces ',
            }
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(config.get_setting('DB_PORT'), '5432')
                self.assertEqual(config.get_setting('SPREADSHEET_ID'), 'id_from_url')
                self.assertEqual(
                    config.get_setting('SERVICE_ACCOUNT_FILE'),
                    str(service_account.resolve()),
                )
                self.assertEqual(
                    config.get_setting('DB_PASSWORD'),
                    ' password with spaces ',
                )

    def test_reload_env_reads_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_path = Path(directory) / '.env'
            env_path.write_text(
                "DB_NAME='reloaded_db'\nDB_PASSWORD='secret # value'\n",
                encoding='utf-8',
            )
            with (
                mock.patch.object(config, 'ENV_PATH', env_path),
                mock.patch.dict(os.environ, {}, clear=True),
            ):
                config.reload_env()
                self.assertEqual(config.get_setting('DB_NAME'), 'reloaded_db')
                self.assertEqual(
                    config.get_setting('DB_PASSWORD'),
                    'secret # value',
                )


class WizardTests(unittest.TestCase):
    def test_first_run_creates_and_fills_env(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            service_account = make_service_account(tmp)
            regular = Responder(valid_answers(service_account))
            secret = Responder(valid_secret_answers())
            messages: list[str] = []

            saved = run_wizard(
                env_path=env_path,
                input_func=regular,
                secret_input_func=secret,
                output_func=messages.append,
            )

            self.assertTrue(saved)
            self.assertTrue(env_path.is_file())
            values = dotenv_values(env_path, interpolate=False)
            self.assertEqual(values['MAIL_USERNAME'], 'investor@example.com')
            self.assertEqual(
                values['MAIL_PASSWORD'],
                "app pass #1 'quoted' \\ $HOME",
            )
            self.assertEqual(
                values['DB_PASSWORD'],
                'db:p@ss #1 with spaces',
            )
            self.assertEqual(values['IMAP_FOLDER'], 'INBOX')
            self.assertEqual(values['DB_HOST'], 'localhost')
            self.assertEqual(values['DB_PORT'], '5432')
            self.assertEqual(values['WORKSHEET_NAME'], 'Portfolio')
            self.assertEqual(values['SPREADSHEET_ID'], 'abc_123-XYZ')
            copied_service_account = (
                tmp / 'credentials' / 'google-service-account.json'
            ).resolve()
            self.assertTrue(copied_service_account.is_file())
            self.assertEqual(
                copied_service_account.read_bytes(),
                service_account.read_bytes(),
            )
            self.assertEqual(
                values['SERVICE_ACCOUNT_FILE'],
                str(copied_service_account),
            )
            self.assertNotIn('your_', env_path.read_text(encoding='utf-8'))
            # Секреты не должны появляться в выводе мастера.
            output = '\n'.join(messages)
            self.assertNotIn("app pass #1", output)
            self.assertNotIn('db:p@ss #1', output)
            if os.name != 'nt':
                self.assertEqual(
                    stat.S_IMODE(env_path.stat().st_mode),
                    0o600,
                )
                self.assertEqual(
                    stat.S_IMODE(copied_service_account.stat().st_mode),
                    0o600,
                )

    def test_existing_values_kept_without_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            service_account = make_service_account(tmp)
            self.assertTrue(
                run_wizard(
                    env_path=env_path,
                    input_func=Responder(valid_answers(service_account)),
                    secret_input_func=Responder(valid_secret_answers()),
                    output_func=lambda _: None,
                )
            )
            original = env_path.read_bytes()
            messages: list[str] = []

            saved = run_wizard(
                env_path=env_path,
                input_func=Responder({}),
                secret_input_func=Responder({}),
                output_func=messages.append,
            )

            self.assertTrue(saved)
            self.assertEqual(env_path.read_bytes(), original)
            self.assertEqual(list(tmp.glob('.env.bak-*')), [])
            self.assertIn('Изменений нет', '\n'.join(messages))
            # Убеждаемся, что для существующих секретов предлагается Enter.
            secret_prompts: list[str] = []

            def capture_secret(prompt: str) -> str:
                secret_prompts.append(prompt)
                return ''

            run_wizard(
                env_path=env_path,
                input_func=Responder({}),
                secret_input_func=capture_secret,
                output_func=lambda _: None,
            )
            self.assertTrue(
                all('оставить текущее' in prompt for prompt in secret_prompts)
            )

    def test_reconfiguration_preserves_secrets_unknown_keys_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            service_account = make_service_account(tmp)
            self.assertTrue(
                run_wizard(
                    env_path=env_path,
                    input_func=Responder(valid_answers(service_account)),
                    secret_input_func=Responder(valid_secret_answers()),
                    output_func=lambda _: None,
                )
            )
            with env_path.open('a', encoding='utf-8') as stream:
                stream.write("\n# пользовательский комментарий\nREPORTS_DIR=custom-reports\n")
            before = env_path.read_bytes()

            saved = run_wizard(
                env_path=env_path,
                input_func=Responder({'Имя базы данных': 'new_portfolio'}),
                secret_input_func=Responder({}),
                output_func=lambda _: None,
            )

            self.assertTrue(saved)
            values = dotenv_values(env_path, interpolate=False)
            self.assertEqual(values['DB_NAME'], 'new_portfolio')
            self.assertEqual(values['MAIL_PASSWORD'], "app pass #1 'quoted' \\ $HOME")
            self.assertEqual(values['DB_PASSWORD'], 'db:p@ss #1 with spaces')
            self.assertEqual(values['REPORTS_DIR'], 'custom-reports')
            self.assertIn('# пользовательский комментарий', env_path.read_text(encoding='utf-8'))
            backups = list(tmp.glob('.env.bak-*'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), before)
            if os.name != 'nt':
                self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)

    def test_invalid_values_are_reasked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            service_account = make_service_account(tmp)
            answers = valid_answers(
                service_account,
                **{
                    'Имя базы данных': ['', '', 'your_db_name', 'real_db'],
                    'Порт базы данных': ['not-a-port', '70000', '6543'],
                },
            )
            messages: list[str] = []

            saved = run_wizard(
                env_path=env_path,
                input_func=Responder(answers),
                secret_input_func=Responder(valid_secret_answers()),
                output_func=messages.append,
            )

            self.assertTrue(saved)
            values = dotenv_values(env_path, interpolate=False)
            self.assertEqual(values['DB_NAME'], 'real_db')
            self.assertEqual(values['DB_PORT'], '6543')
            output = '\n'.join(messages)
            self.assertIn('не может быть пустым', output)
            self.assertIn('заглушку', output)
            self.assertIn('Порт должен быть', output)

    def test_shared_spreadsheet_url_after_empty_line_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            service_account = make_service_account(tmp)
            shared_url = (
                'https://docs.google.com/spreadsheets/d/'
                '166ISbD_vu36NuBBDPetkY8qWl2reV0excTN2faN-yiw/edit?usp=sharing'
            )
            answers = valid_answers(
                service_account,
                **{'ID Google-таблицы': ['', shared_url]},
            )
            messages: list[str] = []

            saved = run_wizard(
                env_path=env_path,
                input_func=Responder(answers),
                secret_input_func=Responder(valid_secret_answers()),
                output_func=messages.append,
            )

            self.assertTrue(saved)
            values = dotenv_values(env_path, interpolate=False)
            self.assertEqual(
                values['SPREADSHEET_ID'],
                '166ISbD_vu36NuBBDPetkY8qWl2reV0excTN2faN-yiw',
            )
            self.assertNotIn('Значение не может быть пустым', '\n'.join(messages))

    def test_empty_console_input_switches_to_text_dialog(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            credentials_dir = tmp / 'credentials'
            credentials_dir.mkdir()
            placed_key = make_service_account(credentials_dir, 'downloaded.json')
            shared_url = (
                'https://docs.google.com/spreadsheets/d/'
                '166ISbD_vu36NuBBDPetkY8qWl2reV0excTN2faN-yiw/edit?usp=sharing'
            )
            console = Responder(
                valid_answers(placed_key, **{'ID Google-таблицы': ''})
            )
            messages: list[str] = []

            with (
                mock.patch('builtins.input', side_effect=console),
                mock.patch.object(
                    setup_wizard,
                    '_can_use_dialog_for_text',
                    return_value=True,
                ),
                mock.patch.object(
                    setup_wizard,
                    '_read_text_dialog',
                    side_effect=[shared_url, ''],
                ) as text_dialog,
            ):
                saved = run_wizard(
                    env_path=env_path,
                    secret_input_func=Responder(valid_secret_answers()),
                    output_func=messages.append,
                )

            self.assertTrue(saved)
            values = dotenv_values(env_path, interpolate=False)
            self.assertEqual(
                values['SPREADSHEET_ID'],
                '166ISbD_vu36NuBBDPetkY8qWl2reV0excTN2faN-yiw',
            )
            self.assertEqual(text_dialog.call_count, 2)
            first_dialog = text_dialog.call_args_list[0]
            self.assertIn('ID Google-таблицы', first_dialog.args[0])
            second_dialog = text_dialog.call_args_list[1]
            self.assertIn('Имя листа', second_dialog.args[0])
            self.assertEqual(second_dialog.args[1], 'Portfolio')
            self.assertIn('Оставшиеся поля открываются', '\n'.join(messages))

    def test_force_requests_values_again_and_creates_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            old_service_account = make_service_account(tmp, 'old.json')
            self.assertTrue(
                run_wizard(
                    env_path=env_path,
                    input_func=Responder(valid_answers(old_service_account)),
                    secret_input_func=Responder(valid_secret_answers()),
                    output_func=lambda _: None,
                )
            )
            with env_path.open('a', encoding='utf-8') as stream:
                stream.write('REPORTS_DIR=old-custom-dir\n')

            new_regular = valid_answers(
                old_service_account,
                **{
                    'Логин почты': 'new@example.com',
                    'Имя базы данных': 'new_db',
                },
            )
            saved = run_wizard(
                force=True,
                env_path=env_path,
                input_func=Responder(new_regular),
                secret_input_func=Responder(
                    valid_secret_answers(**{
                        'Пароль приложения': 'new mail secret',
                        'Пароль пользователя базы данных': 'new db secret',
                    })
                ),
                output_func=lambda _: None,
            )

            self.assertTrue(saved)
            values = dotenv_values(env_path, interpolate=False)
            self.assertEqual(values['MAIL_USERNAME'], 'new@example.com')
            self.assertEqual(values['MAIL_PASSWORD'], 'new mail secret')
            self.assertEqual(values['DB_NAME'], 'new_db')
            self.assertEqual(
                values['SERVICE_ACCOUNT_FILE'],
                str(
                    (tmp / 'credentials' / 'google-service-account.json').resolve()
                ),
            )
            self.assertEqual(values['REPORTS_DIR'], 'old-custom-dir')
            self.assertEqual(len(list(tmp.glob('.env.bak-*'))), 1)

    def test_service_account_can_be_placed_into_managed_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            external = make_service_account(tmp)
            credentials_dir = tmp / 'credentials'
            placed_key = credentials_dir / 'downloaded-key.json'
            base_input = Responder(
                valid_answers(external, **{'Путь к JSON-файлу': None})
            )
            messages: list[str] = []

            def input_func(prompt: str) -> str:
                if 'Путь к JSON-файлу' in prompt:
                    # Каталог уже создан мастером до приглашения.
                    self.assertTrue(credentials_dir.is_dir())
                    placed_key.write_bytes(external.read_bytes())
                    return ''
                return base_input(prompt)

            saved = run_wizard(
                env_path=env_path,
                input_func=input_func,
                secret_input_func=Responder(valid_secret_answers()),
                output_func=messages.append,
            )

            self.assertTrue(saved)
            values = dotenv_values(env_path, interpolate=False)
            self.assertEqual(
                values['SERVICE_ACCOUNT_FILE'],
                str(placed_key.resolve()),
            )
            output = '\n'.join(messages)
            self.assertIn('Каталог для JSON сервисного аккаунта', output)
            self.assertIn(f'Используется JSON: {placed_key.resolve()}', output)

    def test_invalid_service_account_path_is_reasked_external_file_is_copied(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            external = make_service_account(tmp)
            missing = tmp / 'missing.json'
            answers = valid_answers(
                external,
                **{
                    'Путь к JSON-файлу': [
                        f'"{missing}"',
                        f'"{external}"',
                    ]
                },
            )
            messages: list[str] = []

            saved = run_wizard(
                env_path=env_path,
                input_func=Responder(answers),
                secret_input_func=Responder(valid_secret_answers()),
                output_func=messages.append,
            )

            self.assertTrue(saved)
            output = '\n'.join(messages)
            self.assertIn('Файл не найден', output)
            copied_key = (
                tmp / 'credentials' / 'google-service-account.json'
            ).resolve()
            self.assertTrue(copied_key.is_file())
            values = dotenv_values(env_path, interpolate=False)
            self.assertEqual(values['SERVICE_ACCOUNT_FILE'], str(copied_key))

    def test_existing_external_service_account_is_copied_on_reconfiguration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            env_path = tmp / '.env'
            external = make_service_account(tmp, 'legacy-key.json')
            self.assertTrue(
                run_wizard(
                    env_path=env_path,
                    input_func=Responder(valid_answers(external)),
                    secret_input_func=Responder(valid_secret_answers()),
                    output_func=lambda _: None,
                )
            )
            # Имитируем старый .env, который ссылался на файл вне APP_DATA_DIR.
            set_key(
                env_path,
                'SERVICE_ACCOUNT_FILE',
                str(external),
                quote_mode='always',
                encoding='utf-8',
            )
            messages: list[str] = []

            saved = run_wizard(
                env_path=env_path,
                input_func=Responder({}),
                secret_input_func=Responder({}),
                output_func=messages.append,
            )

            self.assertTrue(saved)
            managed = (
                tmp / 'credentials' / 'google-service-account.json'
            ).resolve()
            self.assertEqual(managed.read_bytes(), external.read_bytes())
            values = dotenv_values(env_path, interpolate=False)
            self.assertEqual(values['SERVICE_ACCOUNT_FILE'], str(managed))
            self.assertIn(
                'JSON скопирован в пользовательский каталог',
                '\n'.join(messages),
            )

    def test_save_error_is_reported_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            blocked_path = tmp / '.env'
            blocked_path.mkdir()
            service_account = make_service_account(tmp)
            messages: list[str] = []

            saved = run_wizard(
                env_path=blocked_path,
                input_func=Responder(valid_answers(service_account)),
                secret_input_func=Responder(valid_secret_answers()),
                output_func=messages.append,
            )

            self.assertFalse(saved)
            self.assertIn('Не удалось сохранить настройки', '\n'.join(messages))
            self.assertTrue(blocked_path.is_dir())


class VerificationTests(unittest.TestCase):
    def test_warning_from_check_does_not_raise(self) -> None:
        def good() -> verify.CheckResult:
            return verify.CheckResult('Тест', True, 'работает')

        def broken() -> verify.CheckResult:
            raise RuntimeError('сервис временно недоступен')

        messages: list[str] = []
        with mock.patch.object(config, 'get_missing_config', return_value={}):
            result = verify.run_verification(
                checks=(good, broken),
                output_func=messages.append,
            )

        self.assertFalse(result)
        output = '\n'.join(messages)
        self.assertIn('[OK] Тест: работает', output)
        self.assertIn('[ВНИМАНИЕ] broken: внутренняя ошибка проверки', output)
        self.assertIn('1 из 2', output)
        self.assertIn('--verify', output)

    def test_missing_config_skips_network_checks(self) -> None:
        def should_not_run() -> verify.CheckResult:
            raise AssertionError('проверка не должна вызываться')

        messages: list[str] = []
        with mock.patch.object(
            config,
            'get_missing_config',
            return_value={'DB_PASSWORD': 'Пароль PostgreSQL'},
        ):
            result = verify.run_verification(
                checks=(should_not_run,),
                output_func=messages.append,
            )

        self.assertFalse(result)
        output = '\n'.join(messages)
        self.assertIn('Конфигурация неполна', output)
        self.assertIn('DB_PASSWORD', output)

    def test_check_imap_success(self) -> None:
        connection = mock.MagicMock()
        connection.select.return_value = ('OK', [b'1'])
        env = {
            'IMAP_SERVER': 'imap.example.com',
            'MAIL_USERNAME': 'user@example.com',
            'MAIL_PASSWORD': 'app-password',
            'IMAP_FOLDER': 'INBOX',
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(
                verify.imaplib,
                'IMAP4_SSL',
                return_value=connection,
            ) as constructor,
        ):
            result = verify.check_imap()

        self.assertTrue(result.ok)
        constructor.assert_called_once_with('imap.example.com', timeout=10)
        connection.login.assert_called_once_with('user@example.com', 'app-password')
        connection.select.assert_called_once_with('INBOX', readonly=True)
        connection.logout.assert_called_once_with()
        self.assertIn("папка 'INBOX' доступна", result.message)

    def test_check_imap_failure_is_warning_and_redacts_password(self) -> None:
        connection = mock.MagicMock()
        connection.login.side_effect = imaplib.IMAP4.error(
            'authentication failed for secret-mail-password'
        )
        env = {
            'IMAP_SERVER': 'imap.example.com',
            'MAIL_USERNAME': 'user@example.com',
            'MAIL_PASSWORD': 'secret-mail-password',
            'IMAP_FOLDER': 'INBOX',
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(
                verify.imaplib,
                'IMAP4_SSL',
                return_value=connection,
            ),
        ):
            result = verify.check_imap()

        self.assertFalse(result.ok)
        self.assertIn('Проверьте IMAP_SERVER', result.message)
        self.assertIn('***', result.message)
        self.assertNotIn('secret-mail-password', result.message)
        connection.logout.assert_called_once_with()

    def test_check_database_executes_only_select_one(self) -> None:
        connection = mock.MagicMock()
        env = {
            'DB_HOST': 'localhost',
            'DB_PORT': '5432',
            'DB_NAME': 'portfolio',
            'DB_USER': 'portfolio_user',
            'DB_PASSWORD': 'db-secret',
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch('psycopg2.connect', return_value=connection) as connect,
        ):
            result = verify.check_database()

        self.assertTrue(result.ok)
        connect.assert_called_once_with(
            host='localhost',
            port=5432,
            dbname='portfolio',
            user='portfolio_user',
            password='db-secret',
            connect_timeout=10,
        )
        connection.cursor.return_value.__enter__.return_value.execute.assert_called_once_with(
            'SELECT 1'
        )
        connection.close.assert_called_once_with()
        self.assertIn("базе 'portfolio'", result.message)

    def test_check_database_failure_is_warning(self) -> None:
        env = {
            'DB_HOST': 'localhost',
            'DB_PORT': '5432',
            'DB_NAME': 'portfolio',
            'DB_USER': 'portfolio_user',
            'DB_PASSWORD': 'secret-db-password',
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch(
                'psycopg2.connect',
                side_effect=RuntimeError('cannot connect: secret-db-password'),
            ),
        ):
            result = verify.check_database()

        self.assertFalse(result.ok)
        self.assertIn('Проверьте параметры DB_*', result.message)
        self.assertNotIn('secret-db-password', result.message)
        self.assertIn('***', result.message)

    def test_check_google_sheets_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service_account = make_service_account(Path(directory))
            env = {
                'SERVICE_ACCOUNT_FILE': str(service_account),
                'SPREADSHEET_ID': 'sheet-id',
                'WORKSHEET_NAME': 'Portfolio',
            }
            client = mock.MagicMock()
            spreadsheet = mock.MagicMock()
            client.open_by_key.return_value = spreadsheet
            with (
                # Не очищаем окружение целиком: gspread при импорте
                # обращается к системным переменным Windows (APPDATA).
                mock.patch.dict(os.environ, env),
                mock.patch(
                    'google.oauth2.service_account.Credentials.from_service_account_file',
                    return_value=object(),
                ),
                mock.patch('gspread.authorize', return_value=client),
            ):
                result = verify.check_google_sheets()

        self.assertTrue(result.ok)
        client.set_timeout.assert_called_once_with(15)
        client.open_by_key.assert_called_once_with('sheet-id')
        spreadsheet.worksheet.assert_called_once_with('Portfolio')
        self.assertIn("лист 'Portfolio' доступны", result.message)

    def test_check_google_sheets_failure_is_warning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service_account = make_service_account(Path(directory))
            env = {
                'SERVICE_ACCOUNT_FILE': str(service_account),
                'SPREADSHEET_ID': 'sheet-id',
                'WORKSHEET_NAME': 'Portfolio',
            }
            client = mock.MagicMock()
            client.open_by_key.side_effect = RuntimeError('403 access denied')
            with (
                mock.patch.dict(os.environ, env),
                mock.patch(
                    'google.oauth2.service_account.Credentials.from_service_account_file',
                    return_value=object(),
                ),
                mock.patch('gspread.authorize', return_value=client),
            ):
                result = verify.check_google_sheets()

        self.assertFalse(result.ok)
        self.assertIn('Проверьте SPREADSHEET_ID', result.message)
        self.assertIn('403 access denied', result.message)

    def test_check_google_sheets_missing_file_is_warning(self) -> None:
        env = {
            'SERVICE_ACCOUNT_FILE': str(Path(tempfile.gettempdir()) / 'absent-google-key.json'),
            'SPREADSHEET_ID': 'sheet-id',
            'WORKSHEET_NAME': 'Portfolio',
        }
        with mock.patch.dict(os.environ, env):
            result = verify.check_google_sheets()

        self.assertFalse(result.ok)
        self.assertIn('Файл не найден', result.message)


class SecretInputTests(unittest.TestCase):
    @staticmethod
    def _non_tty_stdin() -> mock.MagicMock:
        stdin = mock.MagicMock()
        stdin.isatty.return_value = False
        return stdin

    def test_pycharm_non_tty_uses_dialog_without_warning(self) -> None:
        with (
            mock.patch.object(setup_wizard.sys, 'stdin', self._non_tty_stdin()),
            mock.patch.dict(os.environ, {'PYCHARM_HOSTED': '1'}),
            mock.patch.object(
                setup_wizard,
                '_read_secret_dialog',
                return_value='dialog-secret',
            ) as dialog,
            mock.patch.object(setup_wizard.getpass, 'getpass') as getpass_func,
        ):
            result = setup_wizard._read_secret_input('Пароль: ')

        self.assertEqual(result, 'dialog-secret')
        dialog.assert_called_once_with('Пароль: ')
        getpass_func.assert_not_called()

    def test_dialog_cancel_propagates_without_getpass_fallback(self) -> None:
        with (
            mock.patch.object(setup_wizard.sys, 'stdin', self._non_tty_stdin()),
            mock.patch.dict(os.environ, {'PYCHARM_HOSTED': '1'}),
            mock.patch.object(
                setup_wizard,
                '_read_secret_dialog',
                side_effect=KeyboardInterrupt,
            ),
            mock.patch.object(setup_wizard.getpass, 'getpass') as getpass_func,
        ):
            with self.assertRaises(KeyboardInterrupt):
                setup_wizard._read_secret_input('Пароль: ')

        getpass_func.assert_not_called()

    def test_noninteractive_input_reads_stdin_without_getpass_warning(self) -> None:
        stdout = io.StringIO()
        with (
            mock.patch.object(
                setup_wizard.sys,
                'stdin',
                io.StringIO('secret\n'),
            ),
            mock.patch.dict(os.environ, {'PYCHARM_HOSTED': ''}),
            redirect_stdout(stdout),
            mock.patch.object(setup_wizard.getpass, 'getpass') as getpass_func,
        ):
            result = setup_wizard._read_secret_input('Пароль: ')

        self.assertEqual(result, 'secret')
        self.assertEqual(stdout.getvalue(), 'Пароль: ')
        self.assertNotIn('Warning', stdout.getvalue())
        self.assertNotIn('GetPassWarning', stdout.getvalue())
        getpass_func.assert_not_called()

    def test_dialog_unavailable_falls_back_to_stdin(self) -> None:
        stdout = io.StringIO()
        with (
            mock.patch.object(
                setup_wizard.sys,
                'stdin',
                io.StringIO('fallback-secret\n'),
            ),
            mock.patch.dict(os.environ, {'PYCHARM_HOSTED': '1'}),
            mock.patch.object(
                setup_wizard,
                '_read_secret_dialog',
                side_effect=setup_wizard._SecretDialogUnavailable,
            ),
            redirect_stdout(stdout),
        ):
            result = setup_wizard._read_secret_input('Пароль: ')

        self.assertEqual(result, 'fallback-secret')
        self.assertNotIn('Warning', stdout.getvalue())

    def test_empty_redirected_input_raises_eof(self) -> None:
        with (
            mock.patch.object(setup_wizard.sys, 'stdin', io.StringIO('')),
            mock.patch.dict(os.environ, {'PYCHARM_HOSTED': ''}),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(EOFError):
                setup_wizard._read_secret_input('Пароль: ')

    @unittest.skipUnless(importlib.util.find_spec('tkinter'), 'tkinter не установлен')
    def test_secret_dialog_uses_masked_entry(self) -> None:
        root = mock.MagicMock()
        with (
            mock.patch('tkinter.Tk', return_value=root),
            mock.patch(
                'tkinter.simpledialog.askstring',
                return_value='dialog-secret',
            ) as askstring,
        ):
            result = setup_wizard._read_secret_dialog(
                'Пароль [Enter — оставить текущее]: '
            )

        self.assertEqual(result, 'dialog-secret')
        root.withdraw.assert_called_once_with()
        root.destroy.assert_called_once_with()
        kwargs = askstring.call_args.kwargs
        self.assertEqual(kwargs['show'], '*')
        self.assertIs(kwargs['parent'], root)
        self.assertIn('Оставьте поле пустым', kwargs['prompt'])
        self.assertNotIn('Enter', kwargs['prompt'])


class MoexTrustTests(unittest.TestCase):
    def test_moex_ssl_context_trusts_russian_root_and_verifies_certificates(self) -> None:
        context = build_moex_ssl_context()

        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        fingerprints = {
            hashlib.sha256(der).hexdigest()
            for der in context.get_ca_certs(binary_form=True)
        }
        self.assertIn(MOEX_ROOT_CA_SHA256, fingerprints)
        # Публичные корни из certifi при этом остаются доступны.
        self.assertGreater(len(fingerprints), 50)

    def test_moex_client_uses_its_adapter_only_for_moex(self) -> None:
        client = MoexClient()
        adapter = client.session.get_adapter(f'{BASE_URL}/shares/boards/TQBR/')

        self.assertIsInstance(adapter, MoexHTTPAdapter)
        self.assertNotIsInstance(
            client.session.get_adapter('https://example.com/'),
            MoexHTTPAdapter,
        )
        request = requests.Request(
            'GET',
            f'{MOEX_ORIGIN}/iss/engines/stock/markets/shares.json',
        ).prepare()
        _, pool_kwargs = adapter.build_connection_pool_key_attributes(
            request,
            True,
        )
        self.assertIs(pool_kwargs['ssl_context'], adapter._ssl_context)
        self.assertEqual(pool_kwargs['cert_reqs'], 'CERT_REQUIRED')


class BootstrapTests(unittest.TestCase):
    def test_force_requires_setup(self) -> None:
        with self.assertRaises(SystemExit) as raised, redirect_stderr(io.StringIO()):
            bootstrap._parse_args(['--force'])
        self.assertEqual(raised.exception.code, 2)

    def test_first_run_launches_wizard_and_validates(self) -> None:
        with (
            mock.patch.object(config, 'is_configured', return_value=False),
            mock.patch.object(bootstrap, '_print_wizard_intro') as intro,
            mock.patch('app.setup_wizard.run_wizard', return_value=True) as wizard,
            mock.patch.object(config, 'reload_env') as reload_env,
            mock.patch.object(bootstrap, '_validate_or_exit') as validate,
        ):
            args = bootstrap.ensure_configured([])

        self.assertFalse(args.setup)
        self.assertFalse(args.verify)
        intro.assert_called_once_with(config.ENV_PATH)
        wizard.assert_called_once_with(force=False)
        reload_env.assert_called_once_with()
        validate.assert_called_once_with(config)

    def test_cancelled_wizard_exits_without_success_message(self) -> None:
        with (
            mock.patch.object(config, 'is_configured', return_value=False),
            mock.patch.object(bootstrap, '_print_wizard_intro'),
            mock.patch('app.setup_wizard.run_wizard', return_value=False),
            mock.patch.object(config, 'reload_env') as reload_env,
            mock.patch.object(bootstrap, '_validate_or_exit') as validate,
        ):
            with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
                bootstrap.ensure_configured([])

        self.assertEqual(raised.exception.code, 1)
        reload_env.assert_not_called()
        validate.assert_not_called()

    def test_setup_uses_force_flag(self) -> None:
        with (
            mock.patch('app.setup_wizard.run_wizard', return_value=True) as wizard,
            mock.patch.object(config, 'reload_env'),
            mock.patch.object(bootstrap, '_validate_or_exit') as validate,
        ):
            args = bootstrap.ensure_configured(['--setup', '--force'])

        self.assertTrue(args.setup)
        wizard.assert_called_once_with(force=True)
        validate.assert_called_once_with(config)

    def test_verify_is_called_after_existing_configuration(self) -> None:
        with (
            mock.patch.object(config, 'is_configured', return_value=True),
            mock.patch.object(
                bootstrap,
                '_run_verification_safely',
            ) as verify_call,
            mock.patch('app.setup_wizard.run_wizard') as wizard,
        ):
            args = bootstrap.ensure_configured(['--verify'])

        self.assertTrue(args.verify)
        wizard.assert_not_called()
        verify_call.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
