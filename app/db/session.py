import logging
import re
import time

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.db.base import Base

logger = logging.getLogger(__name__)

settings = get_settings()


def _connect_args() -> dict:
    """Серверные таймауты Postgres на каждое соединение.

    `idle_in_transaction_session_timeout` — страховка от «забытой» транзакции:
    21.10.2026 выкатка повисла на ALTER TABLE listings, потому что чья-то
    транзакция стояла открытой, а ждущий ALTER, в свою очередь, блокировал все
    запросы к таблице. Сервер сам рвёт такую сессию через N секунд.
    """
    if not settings.database_url.startswith("postgresql"):
        return {}
    timeout_ms = settings.db_idle_in_transaction_timeout_seconds * 1000
    if timeout_ms <= 0:
        return {}
    return {"options": f"-c idle_in_transaction_session_timeout={timeout_ms}"}


engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=10,
    connect_args=_connect_args(),
)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)


def get_session():
    with SessionLocal() as session:
        yield session


def _upgrade_postgres_schema() -> None:
    """Small idempotent upgrade path for the MVP before Alembic is introduced."""
    if engine.dialect.name != "postgresql":
        return
    statements = (
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS source_make_text VARCHAR(100)",
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS source_model_text VARCHAR(160)",
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS source_generation_text VARCHAR(200)",
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS normalization_status VARCHAR(40) NOT NULL DEFAULT 'pending_catalog_resolution'",
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS normalization_confidence VARCHAR(40)",
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS quality_flags JSON NOT NULL DEFAULT '[]'::json",
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS analytics_eligible BOOLEAN NOT NULL DEFAULT FALSE",
        "CREATE INDEX IF NOT EXISTS ix_listing_normalization_status ON listings (normalization_status)",
        "CREATE INDEX IF NOT EXISTS ix_listing_analytics_eligible ON listings (analytics_eligible)",
        # NULL brand_id в фильтре бота = "все марки".
        "ALTER TABLE user_filters ALTER COLUMN brand_id DROP NOT NULL",
        # Подписка: renewal_reminded_at — новая колонка на существующей bot_users
        # (create_all не добавляет колонки в уже созданные таблицы). Таблица
        # payments — новая, её create_all создаёт сам, ALTER не нужен.
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS renewal_reminded_at TIMESTAMPTZ",
        # Триал и рефералка — колонки на существующей bot_users. Таблицу
        # user_events create_all создаёт сам (она новая), ALTER для неё не нужен.
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS trial_started_at TIMESTAMPTZ",
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS trial_expires_at TIMESTAMPTZ",
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS trial_expired_notified_at TIMESTAMPTZ",
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS invite_code VARCHAR(16)",
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS referrer_id INTEGER REFERENCES bot_users(id) ON DELETE SET NULL",
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS referral_bonuses_granted INTEGER NOT NULL DEFAULT 0",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_bot_users_invite_code ON bot_users (invite_code)",
        "CREATE INDEX IF NOT EXISTS ix_bot_users_referrer_id ON bot_users (referrer_id)",
        # Метка источника первого /start (18.11.2026, services/start_source.py).
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS start_source VARCHAR(64)",
        "CREATE INDEX IF NOT EXISTS ix_bot_users_start_source ON bot_users (start_source)",
        # Чёрный список — новая таблица, её создаёт create_all; ALTER не нужен.
        # Админ-панель: is_superuser — колонка на существующей bot_users, поэтому
        # ALTER обязателен. Значения не задаём: DEFAULT FALSE — единственно
        # безопасный старт, а права выдаются вручную (`docs/admin/ADMIN.md`). Таблицу
        # admin_login_tokens create_all создаёт сам.
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS is_superuser BOOLEAN NOT NULL DEFAULT FALSE",
        # Пауза бота (/pause, /play): nullable, правка метаданных без перезаписи.
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ",
        "ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS pause_reminded_on DATE",
        # Тарифная сетка (4 плана): payments.plan_code — колонка на существующей
        # таблице, поэтому ALTER обязателен. Таблицу access_blocks (вместе с её
        # partial unique index по payment_id) создаёт create_all.
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS plan_code VARCHAR(20)",
        # Бэкфилл ОБЯЗАТЕЛЕН в том же релизе: NULL читается как 'month_full', но
        # доступ, выданный ДО тарифов, никакого блока не имеет — а без блока
        # `effective_tier` честно отвечает 'delayed' (fail-safe по умолчанию), и
        # заплатившие 2000 сом за полную скорость наутро получили бы отставание.
        "UPDATE payments SET plan_code = 'month_full' WHERE plan_code IS NULL",
        # Идемпотентно по NOT EXISTS, поэтому живёт здесь, а не ручным шагом на
        # сервере. Побочный эффект осознанный: реферальные и CLI-дни, выданные до
        # тарифов, тоже станут полными — их немного, а отбирать выданное задним
        # числом хуже.
        """
        INSERT INTO access_blocks (user_id, tier, starts_at, ends_at, origin)
        SELECT u.id, 'full', now(), u.subscription_expires_at, 'backfill'
          FROM bot_users u
         WHERE u.subscription_expires_at > now()
           AND NOT EXISTS (SELECT 1 FROM access_blocks b WHERE b.user_id = u.id)
        """,
        # Пресеты фильтров (services/filter_presets.py): группа марок и «не старше
        # N лет» — колонки на существующей user_filters.
        "ALTER TABLE user_filters ADD COLUMN IF NOT EXISTS brand_group VARCHAR(16)",
        "ALTER TABLE user_filters ADD COLUMN IF NOT EXISTS max_age_years INTEGER",
        # Итоги триала: % ниже рынка на момент отправки.
        "ALTER TABLE sent_notifications ADD COLUMN IF NOT EXISTS below_market_percent NUMERIC(5, 1)",
        # Карточка с фото: главное фото объявления. raw_payloads галерею не хранят
        # (safe_payload её отбрасывает), поэтому бэкфилла нет — колонку заполняют
        # парсеры при следующей встрече объявления.
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS image_url TEXT",
        # Галерея для «📷 Все фото» (31.10.2026): nullable, без бэкфилла.
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS image_urls JSON",
        # Дайджест: номер пачки у строк, ушедших списком (кнопка «Показать с фото»).
        "ALTER TABLE sent_notifications ADD COLUMN IF NOT EXISTS batch_id INTEGER",
        "CREATE INDEX IF NOT EXISTS ix_sent_notifications_user_batch ON sent_notifications (user_id, batch_id)",
        # Повтор «цена снижена» (задача 51): цена в последнем пуше этому человеку
        # и учёт повторов. Старым строкам цену восстанавливает матчер по истории
        # (`price_drop.price_at_send`), бэкфилл не нужен.
        "ALTER TABLE sent_notifications ADD COLUMN IF NOT EXISTS price_usd NUMERIC(12, 2)",
        "ALTER TABLE sent_notifications ADD COLUMN IF NOT EXISTS price_drop_sent_at TIMESTAMP WITH TIME ZONE",
        "ALTER TABLE sent_notifications ADD COLUMN IF NOT EXISTS price_drop_count INTEGER NOT NULL DEFAULT 0",
        # Фильтр по топливу (план 01.11.2026, п. Е): группа объявления и выбор
        # в фильтре. Nullable; бэкфилл — `cli.py fuel-backfill` (lalafo из
        # fuel_type, mashina — разметкой через API).
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS fuel_group VARCHAR(16)",
        "ALTER TABLE user_filters ADD COLUMN IF NOT EXISTS fuel_groups VARCHAR(64)",
        # Описание продавца для сайта (11.11.2026, services/descriptions.py).
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS description TEXT",
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS description_fetched_at TIMESTAMPTZ",
        # Видео продавца и живая проверка «не снято ли» (12.11.2026, services/liveness.py).
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS video_id VARCHAR(16)",
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ",
        # Цена вне [медиана/K, медиана×K] своей когорты «модель+год» — ставит
        # пересчёт статистики (stats.py, 18.11.2026); лента сайта такие прячет.
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS price_suspect BOOLEAN",
        # Плавное появление новых в ленте сайта (11.11.2026, sync._schedule_feed_reveal).
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS feed_at TIMESTAMPTZ",
        # Список устройств в профиле сайта (11.11.2026).
        "ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS device VARCHAR(80)",
        # Несколько марок в фильтре бота (10.11.2026, services/filter_brands.py).
        "ALTER TABLE user_filters ADD COLUMN IF NOT EXISTS brand_ids VARCHAR(255)",
        # Цена «от» в фильтре пушей (задача 95): nullable, у старых фильтров — без нижней границы.
        "ALTER TABLE user_filters ADD COLUMN IF NOT EXISTS price_min_usd NUMERIC(14, 2)",
        # Выгода в $ к «ниже рынка» (задача 95): nullable, у старых фильтров — только процент.
        "ALTER TABLE user_filters ADD COLUMN IF NOT EXISTS below_market_min_usd INTEGER",
        # Несколько моделей в фильтре пушей (задача 102): nullable, без бэкфилла —
        # старая car_model_id читается как список из одной модели (services/filter_models.py).
        "ALTER TABLE user_filters ADD COLUMN IF NOT EXISTS car_model_ids VARCHAR(255)",
        # Телефон продавца для «WhatsApp» под альбомом (01.11.2026); nullable,
        # без бэкфилла — lalafo заполнит лента, mashina — нажатия.
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS seller_phone VARCHAR(20)",
        # Признак номера (HMAC, 18.11.2026, services/phones.py): объявления одного
        # продавца, в том числе снятые — не стирается.
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS seller_phone_hash VARCHAR(64)",
        "CREATE INDEX IF NOT EXISTS ix_listings_seller_phone_hash ON listings (seller_phone_hash)",
        # Лента сайта (09.11.2026): «свежие» с курсором по (first_seen_at, id),
        # только активные — частичный индекс в разы меньше полного.
        "CREATE INDEX IF NOT EXISTS ix_listing_feed_fresh ON listings (first_seen_at DESC, id DESC) WHERE is_active",
        # «Отправлял ли бот это объявление» — проверка перехода по числовому id
        # (задача 97, services/numeric_links.py); уникальный индекс начинается с user_id.
        "CREATE INDEX IF NOT EXISTS ix_sent_notifications_listing ON sent_notifications (listing_id)",
        # Дата обновления у продавца (задача 99, 01.12.2026, services/source_dates.py):
        # nullable, бэкфилл — `cli.py source-updated-backfill` после выката.
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMPTZ",
        # «Свежие» = по дате обновления у продавца, без неё — по дате получения.
        # Индекс по тому же выражению, что в `public_feed._fresh_key` (иначе
        # планировщик его не сопоставит), частичный — как ix_listing_feed_fresh.
        "CREATE INDEX IF NOT EXISTS ix_listing_feed_updated ON listings "
        "((COALESCE(source_updated_at, first_seen_at)) DESC, id DESC) WHERE is_active",
        # Вход по почте (задача 87): аккаунт без Telegram. Только снятие NOT NULL —
        # правка метаданных без перезаписи таблицы. Таблицы user_identities и
        # auth_codes новые — их создаёт create_all.
        "ALTER TABLE bot_users ALTER COLUMN telegram_id DROP NOT NULL",
        # Единые сессии: web (cookie) / app (Bearer) и способ входа.
        "ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS client VARCHAR(8) NOT NULL DEFAULT 'web'",
        "ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS method VARCHAR(16)",
        "ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS access_hash VARCHAR(64)",
        "ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS access_expires_at TIMESTAMPTZ",
        "ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS prev_token_hash VARCHAR(64)",
        "ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS rotated_at TIMESTAMPTZ",
        # Семейство refresh-токенов: использовано ли текущее поколение (повтор прошлого
        # refresh допустим, только пока нет — ответ ротации мог потеряться).
        "ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS token_used_at TIMESTAMPTZ",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_site_sessions_access_hash ON site_sessions (access_hash)",
        "CREATE INDEX IF NOT EXISTS ix_site_sessions_prev_token_hash ON site_sessions (prev_token_hash)",
        "ALTER TABLE site_login_requests ADD COLUMN IF NOT EXISTS link_user_id INTEGER REFERENCES bot_users(id) ON DELETE CASCADE",
        "ALTER TABLE site_login_requests ADD COLUMN IF NOT EXISTS client VARCHAR(8) NOT NULL DEFAULT 'web'",
        # Группа «та же машина» (задача 98): nullable, обе колонки пишет пересчёт пар
        # (services/same_car.py). Отдельного бэкфилла нет: worker делает пересчёт сразу
        # при старте (до статистики), вручную — `cli.py same-car-rebuild`. До него все
        # объявления без группы — лента как до задачи 98. Индекс частичный: строк с
        # группой — единицы процентов, нужен только поиск соседей по группе.
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS car_group_id INTEGER",
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS car_group_rank SMALLINT",
        "CREATE INDEX IF NOT EXISTS ix_listings_car_group ON listings (car_group_id, car_group_rank) WHERE car_group_id IS NOT NULL",
    )
    for statement in statements:
        _apply(statement)


# `ALTER TABLE t ADD COLUMN IF NOT EXISTS c ...` / `CREATE [UNIQUE] INDEX IF NOT
# EXISTS i ...` — разбираем, чтобы проверить наличие ДО запроса блокировки.
_ADD_COLUMN_RE = re.compile(
    r"^\s*ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)", re.IGNORECASE
)
_DROP_NOT_NULL_RE = re.compile(
    r"^\s*ALTER TABLE (\w+) ALTER COLUMN (\w+) DROP NOT NULL", re.IGNORECASE
)
_CREATE_INDEX_RE = re.compile(
    r"^\s*CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (\w+)", re.IGNORECASE
)

# Сколько ждать блокировку на DDL и сколько раз повторить. Пять секунд — с
# запасом для обычного запроса, но мало, чтобы очередь за ждущим ALTER успела
# парализовать бота и API.
DDL_LOCK_TIMEOUT = "5s"
DDL_ATTEMPTS = 6
DDL_RETRY_PAUSE_SECONDS = 5.0


def _already_applied(connection, statement: str) -> bool:
    """Нужен ли DDL вообще — по каталогу, без блокировки таблицы.

    `IF NOT EXISTS` сам по себе не спасает: Postgres берёт `ACCESS EXCLUSIVE`
    ДО проверки наличия колонки. Любая долгая транзакция на `listings` держит
    этот ALTER, а он — все запросы к таблице за собой (выкатка 21.10.2026).
    Чтение information_schema/pg_indexes блокировок на таблицу не берёт.
    """
    if match := _ADD_COLUMN_RE.match(statement):
        table, column = match.groups()
        return (
            connection.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = :table AND column_name = :column"
                ),
                {"table": table, "column": column},
            ).first()
            is not None
        )
    if match := _DROP_NOT_NULL_RE.match(statement):
        table, column = match.groups()
        return (
            connection.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = :table AND column_name = :column "
                    "AND is_nullable = 'YES'"
                ),
                {"table": table, "column": column},
            ).first()
            is not None
        )
    if match := _CREATE_INDEX_RE.match(statement):
        return (
            connection.execute(
                text(
                    "SELECT 1 FROM pg_indexes "
                    "WHERE schemaname = current_schema() AND indexname = :name"
                ),
                {"name": match.group(1)},
            ).first()
            is not None
        )
    return False  # DML-бэкфиллы идемпотентны сами и таблицу целиком не блокируют


def _apply(statement: str) -> None:
    """Один шаг апгрейда в своей транзакции, с `lock_timeout` и повтором.

    Не дождались блокировки за DDL_LOCK_TIMEOUT — откатываемся и пробуем снова:
    короткое ожидание не даёт ждущему DDL собрать очередь из всех запросов.
    """
    for attempt in range(1, DDL_ATTEMPTS + 1):
        try:
            with engine.begin() as connection:
                if _already_applied(connection, statement):
                    return
                connection.execute(text(f"SET LOCAL lock_timeout = '{DDL_LOCK_TIMEOUT}'"))
                connection.execute(text(statement))
                return
        except OperationalError as exc:
            # 55P03 lock_not_available — таблицу держит чужая транзакция.
            if getattr(exc.orig, "sqlstate", None) != "55P03" or attempt == DDL_ATTEMPTS:
                raise
            logger.warning(
                "schema upgrade: lock timeout (attempt %s/%s), retrying: %s",
                attempt,
                DDL_ATTEMPTS,
                " ".join(statement.split())[:120],
            )
            time.sleep(DDL_RETRY_PAUSE_SECONDS)


def init_db() -> None:
    # Import models before create_all so SQLAlchemy knows every table.
    import app.models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    _upgrade_postgres_schema()
