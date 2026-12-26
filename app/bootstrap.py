"""Bootstrap-модуль: проверка конфигурации и запуск мастера первичной настройки.

Вызывается из точки входа ДО импорта модулей, которые читают обязательные
переменные из app.config (mailer, ORM, parser и т.д.). Обеспечивает:

  - автоматический запуск мастера при первом старте (неполная конфигурация);
  - обработку флагов --setup, --force, --verify;
  - перезагрузку .env после мастера и финальную проверку полноты.

Правила безопасности этого модуля:
  - НЕ делать `from app.config import <ОБЯЗАТЕЛЬНАЯ_ПЕРЕМЕННАЯ>` — упадёт
    до мастера. Доступ только через `config.<func>()`, `config.ENV_PATH`,
    `config.APP_DATA_DIR`.
  - НЕ импортировать app.mailer, ORM.*, app.parser и т.п. — они могут
    читать обязательные переменные на уровне модуля.
  - Импорт мастера (app.setup_wizard) — ВНУТРИ функций, чтобы не тянуть
    лишние зависимости до того, как они понадобятся.
"""
import argparse
import sys
from pathlib import Path


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы запуска. Неизвестные игнорируются (parse_known_args),
    чтобы не ломать будущие расширения CLI."""
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name,
        description='InvestmentCalculator — CLI-калькулятор инвестиций',
    )
    parser.add_argument(
        '--setup',
        action='store_true',
        help='Принудительно запустить мастер настройки и выйти',
    )
    parser.add_argument(
        '--force',
        action='store_true',
        help='Вместе с --setup: запросить все значения заново, не используя текущие',
    )
    parser.add_argument(
        '--verify',
        action='store_true',
        help='Проверить подключения к IMAP, БД и Google Sheets и выйти',
    )
    args, _unknown = parser.parse_known_args(argv)
    if args.force and not args.setup:
        parser.error('--force используется только вместе с --setup')
    return args


def ensure_configured(argv: list[str] | None = None) -> argparse.Namespace:
    """Гарантирует, что конфигурация готова к работе.

    Возвращает разобранные аргументы. Вызывающий код может проверить
     `args.setup` и `args.verify`, чтобы решить, продолжать ли запуск
     приложения (после --setup или --verify приложение завершается).

    Raises:
        SystemExit: если мастер отменён или не смог сохранить .env.
    """
    args = _parse_args(argv)

    # Импортируем config БЕЗ обращения к обязательным переменным.
    # Это безопасно благодаря ленивому __getattr__ в app.config.
    import app.config as config

    # --- Явный --setup: мастер → валидация → возврат ---------------------
    # Вызывающий код увидит args.setup=True и завершит приложение.
    if args.setup:
        from app.setup_wizard import run_wizard
        if not _run_wizard_safely(run_wizard, force=args.force):
            print('[ОШИБКА] Настройки не сохранены. Конфигурация не изменена.')
            sys.exit(1)
        config.reload_env()
        _validate_or_exit(config)
        if args.verify:
            _run_verification_safely()
        return args

    # --- Автоматический мастер при первом старте -------------------------
    if not config.is_configured():
        _print_wizard_intro(config.ENV_PATH)
        from app.setup_wizard import run_wizard
        if not _run_wizard_safely(run_wizard, force=False):
            print('[ОШИБКА] Настройки не сохранены. Приложение не может работать '
                  'без конфигурации.')
            sys.exit(1)
        config.reload_env()
        _validate_or_exit(config)

    # --- Верификация по запросу ------------------------------------------
    if args.verify:
        _run_verification_safely()

    return args


def _print_wizard_intro(env_path: Path) -> None:
    """Короткое приветствие перед запуском мастера."""
    print()
    print('=' * 60)
    print('  Первый запуск: требуется первичная настройка приложения')
    print('=' * 60)
    print(f'  Файл .env: {env_path}')
    print('  Мастер задаст вопросы и создаст .env автоматически.')
    print()


def _run_wizard_safely(run_wizard, *, force: bool) -> bool:
    """Запускает мастер, мягко обрабатывая Ctrl+C и недоступный ввод."""
    try:
        return bool(run_wizard(force=force))
    except KeyboardInterrupt:
        print('\n[ОТМЕНЕНО] Мастер настройки прерван пользователем.')
        print('Приложение не может работать без конфигурации.')
        # 130 — стандартный код возврата при SIGINT (128 + 2)
        sys.exit(130)
    except EOFError:
        print('\n[ОТМЕНЕНО] Ввод недоступен: мастер настройки не завершён.')
        print('Приложение не может работать без конфигурации.')
        sys.exit(130)


def _validate_or_exit(config) -> None:
    """Выводит понятную ошибку вместо traceback, если настройка неполная."""
    try:
        config.validate_config()
    except EnvironmentError as exc:
        print(f'\n[ОШИБКА] {exc}')
        sys.exit(1)


def _run_verification_safely() -> None:
    """Запускает верификацию подключений. Пока модуль app.verify может
    отсутствовать — это не должно ронять приложение."""
    try:
        from app.verify import run_verification
    except ImportError:
        print('[ПРЕДУПРЕЖДЕНИЕ] Модуль app.verify ещё не реализован — '
              'проверка подключений пропущена.')
        return
    try:
        run_verification()
    except KeyboardInterrupt:
        print('\n[ОТМЕНЕНО] Проверка подключений прервана.')
    except Exception as exc:
        # Проверка необязательна и не должна ронять приложение.
        print(f'\n[ВНИМАНИЕ] Проверка подключений не выполнена: '
              f'{type(exc).__name__}: {exc}')
