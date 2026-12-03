from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Source(Base, TimestampMixin):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    base_url: Mapped[str | None] = mapped_column(Text)


class Brand(Base, TimestampMixin):
    __tablename__ = "brands"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    slug: Mapped[str | None] = mapped_column(String(120), unique=True)


class CarModel(Base, TimestampMixin):
    __tablename__ = "car_models"
    __table_args__ = (UniqueConstraint("brand_id", "name", name="uq_car_model_brand_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    brand_id: Mapped[int] = mapped_column(ForeignKey("brands.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    slug: Mapped[str | None] = mapped_column(String(150))


class Generation(Base, TimestampMixin):
    __tablename__ = "generations"
    __table_args__ = (UniqueConstraint("car_model_id", "name", name="uq_generation_model_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    car_model_id: Mapped[int] = mapped_column(ForeignKey("car_models.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    code: Mapped[str | None] = mapped_column(String(80))
    is_facelift: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class ModelAlias(Base, TimestampMixin):
    __tablename__ = "model_aliases"
    __table_args__ = (
        UniqueConstraint("brand_id", "normalized_alias", name="uq_model_alias_brand_normalized"),
        Index("ix_model_alias_model", "car_model_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    brand_id: Mapped[int] = mapped_column(ForeignKey("brands.id", ondelete="CASCADE"), nullable=False)
    car_model_id: Mapped[int] = mapped_column(ForeignKey("car_models.id", ondelete="CASCADE"), nullable=False)
    alias: Mapped[str] = mapped_column(String(160), nullable=False)
    normalized_alias: Mapped[str] = mapped_column(String(180), nullable=False)
    source: Mapped[str] = mapped_column(String(30), default="manual", nullable=False)


class GenerationAlias(Base, TimestampMixin):
    __tablename__ = "generation_aliases"
    __table_args__ = (
        UniqueConstraint("car_model_id", "normalized_alias", name="uq_generation_alias_model_normalized"),
        Index("ix_generation_alias_generation", "generation_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    car_model_id: Mapped[int] = mapped_column(ForeignKey("car_models.id", ondelete="CASCADE"), nullable=False)
    generation_id: Mapped[int] = mapped_column(ForeignKey("generations.id", ondelete="CASCADE"), nullable=False)
    alias: Mapped[str] = mapped_column(String(200), nullable=False)
    normalized_alias: Mapped[str] = mapped_column(String(220), nullable=False)
    source: Mapped[str] = mapped_column(String(30), default="manual", nullable=False)


class NormalizationIssue(Base, TimestampMixin):
    __tablename__ = "normalization_issues"
    __table_args__ = (
        UniqueConstraint("brand_id", "normalized_source_model", name="uq_normalization_issue_brand_model"),
        Index("ix_normalization_issue_status_count", "status", "occurrence_count"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    brand_id: Mapped[int] = mapped_column(ForeignKey("brands.id", ondelete="CASCADE"), nullable=False)
    resolved_model_id: Mapped[int | None] = mapped_column(ForeignKey("car_models.id", ondelete="SET NULL"))
    source_model_text: Mapped[str] = mapped_column(String(160), nullable=False)
    normalized_source_model: Mapped[str] = mapped_column(String(180), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="open", nullable=False)
    occurrence_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class Listing(Base, TimestampMixin):
    __tablename__ = "listings"
    __table_args__ = (
        UniqueConstraint("source_id", "external_id", name="uq_listing_source_external"),
        Index("ix_listing_similarity", "brand_id", "car_model_id", "generation_id", "year"),
        Index("ix_listing_active_price", "is_active", "current_price_usd"),
        # Соседи по группе «та же машина» (`same_car.one_per_car`); строк с группой — единицы %.
        Index(
            "ix_listings_car_group", "car_group_id", "car_group_rank",
            postgresql_where=text("car_group_id IS NOT NULL"), sqlite_where=text("car_group_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), nullable=False, index=True)
    external_id: Mapped[str] = mapped_column(String(100), nullable=False)

    brand_id: Mapped[int | None] = mapped_column(ForeignKey("brands.id"), index=True)
    car_model_id: Mapped[int | None] = mapped_column(ForeignKey("car_models.id"), index=True)
    generation_id: Mapped[int | None] = mapped_column(ForeignKey("generations.id"), index=True)

    title: Mapped[str | None] = mapped_column(Text)
    source_slug: Mapped[str | None] = mapped_column(String(255))
    source_make_text: Mapped[str | None] = mapped_column(String(100))
    source_model_text: Mapped[str | None] = mapped_column(String(160))
    source_generation_text: Mapped[str | None] = mapped_column(String(200))
    normalization_status: Mapped[str] = mapped_column(
        String(40), default="pending_catalog_resolution", nullable=False, index=True
    )
    normalization_confidence: Mapped[str | None] = mapped_column(String(40))
    quality_flags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    analytics_eligible: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)

    year: Mapped[int | None] = mapped_column(Integer, index=True)
    mileage_km: Mapped[int | None] = mapped_column(Integer, index=True)
    body_type: Mapped[str | None] = mapped_column(String(80))
    engine_volume: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))
    fuel_type: Mapped[str | None] = mapped_column(String(80))
    gearbox: Mapped[str | None] = mapped_column(String(80))
    drive_type: Mapped[str | None] = mapped_column(String(80))
    steering_wheel: Mapped[str | None] = mapped_column(String(40))
    city: Mapped[str | None] = mapped_column(String(80), index=True)
    # Главное фото (ссылка на CDN источника) — для карточки с фото в боте.
    # Отдельной колонкой, потому что raw_payloads галерею не хранят.
    image_url: Mapped[str | None] = mapped_column(Text)
    # Вся галерея (JSON-список ссылок, главное первым) — для кнопки «📷 Все фото».
    # NULL = ещё не видели (объявления до 31.10.2026): у lalafo кнопка дотянет
    # карточку и допишет сюда, у mashina — заполнится при следующей встрече.
    # none_as_null: иначе None пишется JSON-литералом `null`, и `IS NULL` в SQL
    # его не видит.
    image_urls: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    # Каноническая группа топлива (services/fuel.py): petrol | petrol_gas |
    # hybrid | electric | diesel, NULL = неизвестно. Вне `payload_hash` — у
    # mashina её ставит отдельная разметка (services/fuel_labeling.py), а не
    # нормализатор: в ленте mashina топлива нет.
    fuel_group: Mapped[str | None] = mapped_column(String(16))
    # Телефон продавца, только цифры («996500328668») — для «WhatsApp» под
    # альбомом «Все фото». Персональные данные: не в raw_payloads/логах/админке/
    # API, стирается при деактивации (services/phones.py). lalafo — из ленты
    # (`mobile`, если не `hide_phone`), mashina — со страницы по нажатию.
    seller_phone: Mapped[str | None] = mapped_column(String(20))
    # Цена — выброс своей когорты (> K× или < 1/K медианы «модель+год», K =
    # OUTLIER_PRICE_MEDIAN_MULTIPLE). Ставит/снимает пересчёт статистики; NULL —
    # не проверялось (мелкая когорта, зарубежное, давно не видели). Лента прячет True.
    price_suspect: Mapped[bool | None] = mapped_column(Boolean)
    # Группа «та же машина» (задача 98, services/same_car.py): у всех копий одной машины —
    # наименьший id группы; `car_group_rank` — порядок копии (0 — лучшая). NULL — копий нет
    # (или группа больше `same_car.MAX_GROUP_SIZE`). Лента, «Лучшее», счётчики и средняя
    # цена показывают лучшую копию СРЕДИ ПРОШЕДШИХ условия выборки (`same_car.one_per_car`);
    # копии открываются по ссылке и видны блоком «та же машина» на странице авто.
    car_group_id: Mapped[int | None] = mapped_column(Integer)
    car_group_rank: Mapped[int | None] = mapped_column(SmallInteger)
    # Признак номера: HMAC-SHA256 цифр (services/phones.py). Не стирается при
    # снятии, ставится сам при записи номера (слушатель внизу файла).
    seller_phone_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    # Описание продавца для сайта (services/descriptions.py): по запросу со
    # страницы авто, телефоны замаскированы; вне payload_hash.
    description: Mapped[str | None] = mapped_column(Text)
    description_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Видео продавца (YouTube id) — с живой проверки (services/liveness.py). Вне payload_hash, как фото.
    video_id: Mapped[str | None] = mapped_column(String(16))
    # Последняя живая проверка «не снято ли» у источника (services/liveness.py).
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # С какого момента новое объявление видно в ленте сайта (плавное появление,
    # sync._schedule_feed_reveal); NULL — сразу. Бот этим полем не пользуется.
    feed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    customs_status: Mapped[str] = mapped_column(String(30), default="unknown", nullable=False, index=True)
    seller_type: Mapped[str | None] = mapped_column(String(30))
    is_verified_seller: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_official_dealer: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    current_price_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    current_price_currency: Mapped[str | None] = mapped_column(String(10))
    current_price_kgs: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    current_price_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))

    status: Mapped[str] = mapped_column(String(30), default="active", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    source_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_upped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Когда продавец последний раз обновил/поднял объявление на источнике:
    # max(создано, поднято) — mashina `upped_at` («Обновлено» на сайте),
    # lalafo `updated_time` (переподача у lalafo сама сдвигает `created_time`).
    # Лента «Свежие» сортируется по COALESCE(source_updated_at, first_seen_at)
    # (services/source_dates.py). Вне payload_hash: выводится из полей хэша.
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    missing_full_scans: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)


class ListingPriceHistory(Base):
    __tablename__ = "listing_price_history"
    __table_args__ = (Index("ix_price_history_listing_observed", "listing_id", "observed_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    listing_id: Mapped[int] = mapped_column(ForeignKey("listings.id", ondelete="CASCADE"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)  # initial | price_changed
    price_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    price_currency: Mapped[str | None] = mapped_column(String(10))
    price_kgs: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    price_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), index=True)
    mileage_km_snapshot: Mapped[int | None] = mapped_column(Integer)
    customs_status_snapshot: Mapped[str] = mapped_column(String(30), default="unknown", nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class ListingStatusHistory(Base):
    __tablename__ = "listing_status_history"
    __table_args__ = (Index("ix_status_history_listing_observed", "listing_id", "observed_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    listing_id: Mapped[int] = mapped_column(ForeignKey("listings.id", ondelete="CASCADE"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    old_status: Mapped[str | None] = mapped_column(String(30))
    new_status: Mapped[str | None] = mapped_column(String(30))
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class SyncTarget(Base, TimestampMixin):
    __tablename__ = "sync_targets"
    __table_args__ = (
        UniqueConstraint("source_id", "brand_filter", "model_filter", "generation_filter", name="uq_sync_target"),
        Index("ix_sync_target_due", "enabled", "priority", "last_success_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), nullable=False, index=True)
    brand_filter: Mapped[str] = mapped_column(String(100), nullable=False)
    model_filter: Mapped[str | None] = mapped_column(String(120))
    generation_filter: Mapped[str | None] = mapped_column(String(160))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    fresh_period: Mapped[str] = mapped_column(String(20), default="1d", nullable=False)
    page_size: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    max_pages: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    max_items: Mapped[int] = mapped_column(Integer, default=500, nullable=False)
    sync_interval_minutes: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_full_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ParserRun(Base):
    __tablename__ = "parser_runs"
    __table_args__ = (Index("ix_parser_run_source_started", "source_id", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), nullable=False)
    target_id: Mapped[int | None] = mapped_column(ForeignKey("sync_targets.id"))
    mode: Mapped[str] = mapped_column(String(20), nullable=False)  # fresh | full
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="running", nullable=False)
    new_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    price_changed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reactivated_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    deactivated_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    processed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text)


class RawPayload(Base):
    __tablename__ = "raw_payloads"
    __table_args__ = (Index("ix_raw_payload_source_external", "source_id", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), nullable=False)
    listing_id: Mapped[int | None] = mapped_column(ForeignKey("listings.id", ondelete="CASCADE"))
    parser_run_id: Mapped[int | None] = mapped_column(ForeignKey("parser_runs.id", ondelete="SET NULL"))
    external_id: Mapped[str] = mapped_column(String(100), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DailyMarketStat(Base):
    __tablename__ = "daily_market_stats"
    __table_args__ = (
        UniqueConstraint(
            "stat_date",
            "brand_id",
            "car_model_id",
            "generation_id",
            "year",
            "mileage_bucket",
            "customs_status",
            name="uq_daily_market_stat",
        ),
        Index("ix_daily_stat_vehicle_date", "brand_id", "car_model_id", "generation_id", "year", "stat_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    brand_id: Mapped[int] = mapped_column(ForeignKey("brands.id"), nullable=False)
    car_model_id: Mapped[int] = mapped_column(ForeignKey("car_models.id"), nullable=False)
    generation_id: Mapped[int | None] = mapped_column(ForeignKey("generations.id"))
    year: Mapped[int | None] = mapped_column(Integer)
    mileage_bucket: Mapped[str] = mapped_column(String(30), nullable=False)
    customs_status: Mapped[str] = mapped_column(String(30), nullable=False)
    avg_price_usd: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    median_price_usd: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    min_price_usd: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    max_price_usd: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False)


class ExchangeRate(Base, TimestampMixin):
    """Официальный дневной курс НБКР: сколько KGS стоит 1 единица валюты."""

    __tablename__ = "exchange_rates"
    __table_args__ = (UniqueConstraint("currency", "rate_date", name="uq_exchange_rate_currency_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    rate_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    rate_kgs: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)


class BotUser(Base, TimestampMixin):
    __tablename__ = "bot_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    # NULL — аккаунт без Telegram (вошёл по почте, задача 87): бот ему не пишет,
    # `is_active=False` («чата нет») отсекает его от всех рассылок.
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, nullable=True, index=True)
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(120))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    access_status: Mapped[str] = mapped_column(String(20), default="member", nullable=False)  # member | subscriber | trial | revoked

    # --- Привилегии -----------------------------------------------------------
    # Админ бота и единственный, кого пускает админ-панель. Выдаётся ТОЛЬКО
    # прямым SQL (`docs/admin/ADMIN.md`): ни команды, ни кнопки, ни приглашения —
    # список админов меняется так же контролируемо, как схема БД. Флаг на
    # bot_users, а не отдельной таблицей: telegram_id уже здесь, и матчинг
    # всё равно джойнит BotUser, так что проверка не стоит лишнего запроса.
    # Fail-safe: отсутствующий или false — обычный пользователь.
    is_superuser: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    subscription_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_access_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Когда юзеру ушло напоминание о продлении текущей подписки (чтобы не слать
    # повторно за один период). Сбрасывается в NULL при успешной оплате.
    renewal_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # --- Бесплатный триал ---------------------------------------------------
    # Срок триала держим ОТДЕЛЬНОЙ колонкой, а не в subscription_expires_at:
    # иначе бесплатный доступ неотличим от оплаченного (метрики воронки врут,
    # напоминание о продлении уходит тем, кто ничего не покупал), а платёж
    # поверх триала пришлось бы отличать по «а платил ли он когда-нибудь».
    # trial_started_at — метка «триал уже выдавали» (одноразовость на telegram_id);
    # обнулять её нельзя, даже когда триал истёк.
    trial_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trial_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Пейвол-сообщение об окончании триала — ровно одно на пользователя.
    trial_expired_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # --- Пауза (/pause, /play) ---------------------------------------------
    # NULL = не на паузе. Отдельно от is_active: тот значит «чат жив» (ставит
    # False блокировка бота), и смешав их, мы бы не отличили паузу от ухода.
    # Доступ на паузе идёт как обычно — заморозки срока нет.
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Локальная дата последнего напоминания «вы на паузе» — не больше одного в
    # день, и рестарт worker второго не пошлёт.
    pause_reminded_on: Mapped[date | None] = mapped_column(Date)

    # --- Рефералка ----------------------------------------------------------
    # Код в deep-link t.me/<bot>?start=ref_<code>; выдаётся лениво, при первом
    # /invite (у существующей базы иначе понадобился бы бэкфилл).
    invite_code: Mapped[str | None] = mapped_column(String(16), unique=True, index=True)
    referrer_id: Mapped[int | None] = mapped_column(
        ForeignKey("bot_users.id", ondelete="SET NULL"), index=True
    )
    # Сколько бонусов уже начислено (1 бонус = REFERRAL_BONUS_DAYS дней за
    # REFERRAL_FRIENDS_PER_BONUS засчитанных друзей). Счётчик, а не флаг:
    # начисление идемпотентно — сравниваем с числом заслуженных бонусов.
    referral_bonuses_granted: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Метка первого касания из t.me/<бот>?start=<метка> (`hrd`, `ig`, `site_345153`…);
    # ставится один раз, на первом /start. Каждый переход — событие `start_link`.
    start_source: Mapped[str | None] = mapped_column(String(64), index=True)


class AdminLoginToken(Base):
    """Одноразовый вход в админ-панель по ссылке из бота.

    Хранится ХЭШ токена, а не сам токен: ссылка уезжает в мессенджер, а дамп
    базы не должен давать вход в панель. Подписанный stateless-токен здесь не
    годится — его нельзя ни отозвать, ни погасить после первого обмена, а
    ссылка живёт в истории чата вечно.

    Пишет строку бот (`bot/db.py`), читает и гасит API (`api/admin/auth.py`) —
    оба ходят в БД напрямую, HTTP между ботом и API не появляется.
    """

    __tablename__ = "admin_login_tokens"
    __table_args__ = (Index("ix_admin_login_token_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False
    )
    # sha256 в hex — ровно 64 символа.
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # NULL = ещё не использован. Гасим отметкой, а не удалением: попытка войти
    # по сгоревшей ссылке должна отвечать «уже использована», а не «неизвестна».
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class AdminSession(Base):
    """Сессия админ-панели: непрозрачный токен в httpOnly-куке.

    Не JWT. Подписанный токен здесь дал бы ровно один плюс — не ходить в БД, —
    но у API сессия и так открыта на каждый запрос, а платой были бы новая
    зависимость, секрет в окружении и невозможность выйти: JWT живёт до
    `exp`, отозвать его нечем. Строка в таблице отзывается удалением.

    Как и у ссылки входа, в базе лежит sha256 — кража дампа не должна давать
    готовую сессию.
    """

    __tablename__ = "admin_sessions"
    __table_args__ = (Index("ix_admin_session_user", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Обновляем не чаще раза в минуту: иначе каждый GET списка превращался бы в
    # запись, а знание «заходил сегодня» такой точности не требует.
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )



class SiteLoginToken(Base):
    """Одноразовая ссылка входа на САЙТ — для любого пользователя бота.

    Тот же принцип, что у `AdminLoginToken` (sha256, срок, гашение отметкой), но
    отдельная таблица: админский вход на проде живёт своей жизнью, а роль на
    сайте вычисляется при каждом запросе (`services/site_auth.py`), а не
    фиксируется при входе. Команда в боте — `/login`.
    """

    __tablename__ = "site_login_tokens"
    __table_args__ = (Index("ix_site_login_token_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class SiteLoginRequest(Base):
    """Вход на сайт кнопкой «Войти через Telegram» (18.11.2026, `services/site_tg_login.py`).

    Сайт заводит запрос → человек открывает бота по `t.me/<бот>?start=login_<nonce>`
    и выбирает код, который видит на экране → сайт, опрашивающий по `poll`-токену,
    получает сессию. Сессию берёт тот браузер, где нажали кнопку (PWA на iPhone,
    встроенный браузер Telegram), а не тот, где откроется ссылка. Оба секрета —
    sha256, как у `site_login_tokens`. Срок — `SITE_TG_LOGIN_TTL_MINUTES`.
    """

    __tablename__ = "site_login_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    nonce_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    poll_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    # Код на экране сайта (2 цифры): в боте человек выбирает его из трёх —
    # защита от «подтверди вход» по чужой ссылке.
    code: Mapped[str] = mapped_column(String(4), nullable=False)
    # pending → confirmed → consumed; или denied / истёк по expires_at.
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    # Первый, кто открыл ссылку в боте: подтвердить может только он.
    claimed_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("bot_users.id", ondelete="CASCADE"))
    device: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Привязка Telegram к уже вошедшему аккаунту (вошёл по почте → «Подключить
    # Telegram»): чей аккаунт начал запрос. NULL — обычный вход.
    link_user_id: Mapped[int | None] = mapped_column(ForeignKey("bot_users.id", ondelete="CASCADE"))
    # web — сессия в cookie; app — токен в ответе опроса (Bearer).
    client: Mapped[str] = mapped_column(String(8), default="web", server_default="web", nullable=False)


class UserIdentity(Base):
    """Способ входа в аккаунт, кроме Telegram (задача 87): почта, позже телефон и Apple.

    Аккаунт — строка `bot_users`; Telegram — её `telegram_id` (исторически и потому,
    что бот ищет по нему на каждом апдейте). Остальные способы — здесь. Один адрес —
    один аккаунт (`kind`, `value` уникальны); значение нормализовано (почта — в
    нижнем регистре). Строка появляется только после подтверждения кодом.
    """

    __tablename__ = "user_identities"
    # Один адрес — один аккаунт; один способ каждого вида на аккаунт (одна почта):
    # инвариант держит база, а не только код слияния (`accounts.attach_email`).
    __table_args__ = (
        UniqueConstraint("kind", "value", name="uq_user_identity_kind_value"),
        UniqueConstraint("user_id", "kind", name="uq_user_identity_user_kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # email | phone | apple
    value: Mapped[str] = mapped_column(String(254), nullable=False)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserFavorite(Base):
    """Избранное аккаунта (задача 88, `services/favorites.py`): общее для сайта,
    приложения и (позже) бота. Гость держит избранное в localStorage; при входе сайт
    переносит его сюда (`POST /me/favorites/import`), дальше источник правды — сервер.

    `price_usd_at_add` — цена в момент добавления: «подешевело с тех пор, как вы
    сохранили» и будущее уведомление «было → стало» (`last_notified_price_usd` —
    своя дедупликация, не `sent_notifications`).
    """

    __tablename__ = "user_favorites"
    __table_args__ = (Index("ix_user_favorites_user_added", "user_id", "added_at"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("bot_users.id", ondelete="CASCADE"), primary_key=True)
    listing_id: Mapped[int] = mapped_column(ForeignKey("listings.id", ondelete="CASCADE"), primary_key=True, index=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    price_usd_at_add: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    notify_drop: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), nullable=False)
    last_notified_price_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))


class AuthCode(Base):
    """Код входа из письма (6 цифр) и ссылка из того же письма (задача 87, `services/email_login.py`).

    В базе — только хэши: код и IP — HMAC с серверным ключом, ссылка — sha256. Код живёт
    `EMAIL_CODE_TTL_MINUTES`; действуют `EMAIL_ACTIVE_CODES` последних кодов адреса,
    `attempts` самого нового — счётчик окна попыток (`EMAIL_CODE_MAX_ATTEMPTS` на все
    действующие коды). Строки — заодно журнал для лимитов на адрес, пару и IP.
    """

    __tablename__ = "auth_codes"
    __table_args__ = (
        Index("ix_auth_code_email_created", "email", "created_at"),
        Index("ix_auth_code_ip_created", "ip_hash", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    # login — вход/регистрация; link — привязать почту к вошедшему аккаунту.
    purpose: Mapped[str] = mapped_column(String(8), nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("bot_users.id", ondelete="CASCADE"))
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    link_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    ip_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SiteSession(Base):
    """Сессия аккаунта (sha256 в базе, отзыв удалением): сайт — токен в httpOnly-куке
    `sk_session`, приложение — refresh в `token_hash` + короткий access (`services/site_auth.py`).

    Роль в сессии НЕ хранится: гость/пользователь/подписчик/админ считается
    на каждом запросе по `bot_users` — истёкшая подписка или снятый флаг
    админа действуют сразу, без перелогина.
    """

    __tablename__ = "site_sessions"
    __table_args__ = (Index("ix_site_session_user", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # «Chrome · Android» — грубая метка из User-Agent для списка устройств в
    # профиле (services/site_auth.py::device_label); IP не храним.
    device: Mapped[str | None] = mapped_column(String(80))
    # web — токен в httpOnly-cookie; app — тот же токен в `Authorization: Bearer`
    # (срок дольше и скользящий, лимит устройств — свой).
    client: Mapped[str] = mapped_column(String(8), default="web", server_default="web", nullable=False)
    # Чем вошли: link | button | email | email_link — для списка устройств.
    method: Mapped[str | None] = mapped_column(String(16))
    # Только app: `token_hash` — refresh-токен, здесь — текущий access (короткий)
    # и прошлый refresh (повтор погашенного = кража → сессия закрывается).
    access_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    access_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    prev_token_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Только app: когда текущее поколение токенов впервые использовано (запрос с новым
    # access или refresh по новому refresh). NULL после ротации = ответ мог потеряться:
    # повтор прошлого refresh ещё допустим (`site_auth.refresh_app_tokens`).
    token_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class UserEvent(Base):
    """Лог событий воронки: старт → триал → оплата.

    `bot_users` хранит только текущее состояние, поэтому «отвал по дням» по нему
    не построить — нужен именно журнал переходов. Пишется из бота и из webhook,
    читается CLI-командой `funnel`.
    """

    __tablename__ = "user_events"
    __table_args__ = (Index("ix_user_event_event_created", "event", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class UserFilter(Base, TimestampMixin):
    __tablename__ = "user_filters"
    __table_args__ = (Index("ix_user_filter_enabled_brand", "enabled", "brand_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    brand_id: Mapped[int | None] = mapped_column(ForeignKey("brands.id"))  # NULL = любая марка
    car_model_id: Mapped[int | None] = mapped_column(ForeignKey("car_models.id"))  # NULL = любая модель
    year_from: Mapped[int | None] = mapped_column(Integer)
    year_to: Mapped[int | None] = mapped_column(Integer)
    mileage_max_km: Mapped[int | None] = mapped_column(Integer)
    price_max_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    # Цена «от» (задача 95, просьба владельца 23.11.2026: не видеть машины за $1000).
    price_min_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    below_market_only: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Порог «ниже рынка» в процентах (5/10/15/20); NULL = глобальный BOT_BELOW_AVG_FACTOR.
    below_market_percent: Mapped[int | None] = mapped_column(Integer)
    # Выгода в $ (задача 95): «ниже рынка минимум на $X» вдобавок к проценту —
    # −20 % от $1500 это $300, такие пуши шумят. Только вместе с «ниже рынка».
    below_market_min_usd: Mapped[int | None] = mapped_column(Integer)
    # Пропускать зарубежные объявления (city = страна: Китай, США...) — там цены без растаможки.
    # Legacy: до региональных фильтров. Новые фильтры вместо этого задают region.
    skip_foreign: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Регион объявления (см. app/services/regions.py): код области/города/'foreign'.
    # NULL = «Все авто» (без ограничения по географии).
    region: Mapped[str | None] = mapped_column(String(16))
    # Группа марок (services/filter_presets.py::BRAND_GROUPS), напр. 'japan'.
    # Одно поле, а не N фильтров по марке: иначе пресет «Японцы» съел бы 4 слота.
    brand_group: Mapped[str | None] = mapped_column(String(16))
    # Несколько марок (10.11.2026): id через запятую по возрастанию, только при
    # двух и более — одна марка живёт в brand_id (services/filter_brands.py).
    brand_ids: Mapped[str | None] = mapped_column(String(255))
    # Несколько моделей (задача 102, 01.12.2026): пары «марка:модель» через
    # запятую. Одна марка + одна модель — по-прежнему car_model_id, здесь NULL
    # (services/filter_models.py).
    car_model_ids: Mapped[str | None] = mapped_column(String(255))
    # «Не старше N лет» — год считается при матчинге, поэтому не устаревает,
    # в отличие от year_from. NULL = без ограничения.
    max_age_years: Mapped[int | None] = mapped_column(Integer)
    # Типы топлива через запятую в каноническом порядке (services/fuel.py::
    # pack_fuel_groups), напр. 'hybrid,electric'. NULL = все типы.
    fuel_groups: Mapped[str | None] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class UserBlock(Base):
    """Чёрный список пользователя: «это не показывать никогда».

    Отдельная сущность, а не поле фильтра: фильтр отвечает на вопрос «что
    показывать», и отрицание пришлось бы дублировать в каждый из пяти. Здесь же
    запрет глобальный — применяется поверх ВСЕХ фильтров пользователя
    (`matching.py`, после `filter_matches`).

    Гранулярность задаётся `kind`; заполнена ровно одна колонка-значение:
      brand  — марка целиком (`brand_id`);
      model  — модель (`car_model_id`; марка выводится из самой модели);
      city   — город/локация как её пишет источник (`city`, регистр сохраняем
               для показа, сравниваем нормализованно).
    Продавца заблокировать нельзя: в `listings` нет его идентификатора.
    """

    __tablename__ = "user_blocks"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "value", name="uq_user_block_value"),
        Index("ix_user_block_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # brand | model | city
    # Нормализованное значение для сравнения и уникальности: id как строка для
    # brand/model, приведённый к нижнему регистру город для city. Одна колонка
    # вместо трёх nullable-полей в UNIQUE — потому что в Postgres NULL не равен
    # NULL, и уникальность по кортежу с NULL-ами не сработала бы.
    value: Mapped[str] = mapped_column(String(120), nullable=False)
    # Человекочитаемая подпись на момент добавления: показываем в /blacklist,
    # не резолвя каждый раз марки/модели.
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SentNotification(Base):
    __tablename__ = "sent_notifications"
    __table_args__ = (
        UniqueConstraint("user_id", "listing_id", name="uq_sent_notification_user_listing"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False)
    listing_id: Mapped[int] = mapped_column(ForeignKey("listings.id", ondelete="CASCADE"), nullable=False)
    filter_id: Mapped[int | None] = mapped_column(ForeignKey("user_filters.id", ondelete="SET NULL"))
    # % ниже рынка НА МОМЕНТ отправки (NULL — не ниже или статистики не было).
    # Нужен итогам триала («лучшая скидка — N%»): пересчитать задним числом
    # нельзя, рынок и цена с тех пор сдвинулись.
    below_market_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 1))
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Номер пачки (цикл рассылки, unix-минуты) — ТОЛЬКО у объявлений, ушедших
    # списком-дайджестом: по нему кнопка «Показать с фото» находит «объявления
    # этого списка». Карточки (топ с фото, одиночные) и строки до выката — NULL:
    # вычислять список по близости sent_at и марке было бы хрупко.
    batch_id: Mapped[int | None] = mapped_column(Integer)
    # Повтор «цена снижена» (задача 51). `price_usd` — цена в ПОСЛЕДНЕМ пуше
    # этому человеку (исходном или повторе): с ней сравнивается следующее
    # снижение, поэтому серия мелких снижений дойдёт, когда наберёт порог, а одно
    # большое не придёт дважды. NULL — строка до выката, цену восстанавливает
    # история (`price_drop.price_at_send`). `sent_at` при повторе не меняется:
    # по нему считают итоги триала и счётчики фильтров.
    price_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    price_drop_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    price_drop_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class Payment(Base, TimestampMixin):
    """Разовый платёж за подписку через Finik (finik.kg, Web SDK).

    Один ряд на попытку оплаты. `order_id` уходит в Finik как `PaymentId` (UUID)
    и возвращается в webhook в `fields.paymentId` — по нему находим платёж и
    пользователя. `finik_transaction_id` = `transactionId` из webhook (номер на
    стороне Finik, для сверок с их поддержкой). Статус двигают init_payment
    (pending) и webhook (paid); `expired` ставит джанитор в worker, потому что об
    неуспешных оплатах Finik не сообщает вовсе.
    """

    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    order_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    finik_transaction_id: Mapped[str | None] = mapped_column(String(64))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), default="KGS", nullable=False)
    period_days: Mapped[int] = mapped_column(Integer, nullable=False)
    # Код тарифа из `services/plans.py`. Нужен именно здесь: webhook приходит
    # через минуты и знает о заказе только эту строку, а без плана он не сможет
    # решить, какой блок доступа создавать (полный или с отставанием).
    # NULL = исторические платежи до тарифов, читаются как `month_full`.
    plan_code: Mapped[str | None] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(
        String(20), default="pending", nullable=False, index=True
    )  # pending | paid | expired
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw_callback: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class AccessBlock(Base):
    """Оплаченный отрезок доступа с известной скоростью уведомлений.

    Почему таблица, а не колонка `full_tier_until` на юзере: купленный «быстрый»
    тариф встаёт В ХВОСТ уже оплаченному «медленному» (доплаты разницы нет),
    поэтому доступ — это расписание, а не состояние. Пара колонок не выражает
    последовательность `full → delayed → full` и не даёт назвать человеку точную
    дату «полная скорость с 30.08», а назвать её обязательно: иначе оплативший
    дорогой тариф прочтёт первый же тихий час как обман.

    `subscription_expires_at` остаётся горизонтом доступа (кэш `MAX(ends_at)`) —
    эта таблица отвечает только на вопрос «с какой скоростью», а не «есть ли
    доступ». Арифметика хвоста — `services/access_schedule.py`.
    """

    __tablename__ = "access_blocks"
    __table_args__ = (
        Index("ix_access_blocks_user_ends", "user_id", "ends_at"),
        # Идемпотентность webhook на уровне схемы: повторная доставка по тому же
        # платежу физически не может создать второй блок.
        Index(
            "ux_access_blocks_payment",
            "payment_id",
            unique=True,
            postgresql_where=text("payment_id IS NOT NULL"),
            sqlite_where=text("payment_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tier: Mapped[str] = mapped_column(String(10), nullable=False)  # full | delayed
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # payment | referral | manual | backfill — «за что дни», см. plans.ORIGIN_*.
    origin: Mapped[str] = mapped_column(String(20), nullable=False)
    payment_id: Mapped[int | None] = mapped_column(
        ForeignKey("payments.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LifetimeSeat(Base, TimestampMixin):
    """Место «Основателя» — пожизненный доступ, ограниченный тираж (2 000 мест).

    Одна строка = одна попытка купить место. Жизненный цикл:
    `reserved` (заведён платёж, место держим `reserved_until`) → `active`
    (webhook подтвердил оплату, выдан номер `seat_no`) → `revoked` (снято
    вручную: возврат, нарушение правил). Просроченный резерв остаётся
    `reserved` с прошедшим `reserved_until` и в подсчёт мест не входит.

    Почему не колонка на `bot_users`: место — это товар с ценой, курсом,
    этапом продажи и номером, а резерв нужен ДО оплаты (иначе 2 000 мест
    продались бы с перебором: Finik подтверждает через минуты). Логика —
    `services/lifetime.py`, разбор — `docs/payments/LIFETIME_SEATS.md`.
    """

    __tablename__ = "lifetime_seats"
    __table_args__ = (
        # Номер места уникален; у резерва его ещё нет.
        Index(
            "ux_lifetime_seats_seat_no",
            "seat_no",
            unique=True,
            postgresql_where=text("seat_no IS NOT NULL"),
            sqlite_where=text("seat_no IS NOT NULL"),
        ),
        # Одно действующее место на человека.
        Index(
            "ux_lifetime_seats_active_user",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
        Index("ix_lifetime_seats_status_reserved", "status", "reserved_until"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("bot_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    payment_id: Mapped[int | None] = mapped_column(
        ForeignKey("payments.id", ondelete="SET NULL"), unique=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # reserved|active|revoked
    seat_no: Mapped[int | None] = mapped_column(Integer)
    stage: Mapped[int] = mapped_column(Integer, nullable=False)  # номер этапа цены (1, 2, 3)
    price_usd: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    price_kgs: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    # Курс НБКР, по которому цена в $ переведена в сомы (NULL — цена в сомах задана явно).
    fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    origin: Mapped[str] = mapped_column(String(20), nullable=False)  # payment | manual
    reserved_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(255))
    # Закрытая группа основателей: когда бот одобрил заявку на вступление.
    group_joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WatchedListing(Base):
    """Объявления, которые сайт недавно запрашивал по id (избранное в браузере).

    Избранное живёт в localStorage — сервер не знает, у кого что лежит. Ручка
    `/public/listings?ids=` отмечает здесь запрошенные id, а проверка «не снято
    ли» (services/liveness.py) раз в полчаса сверяет их с источником. Без
    пользователей и устройств — только id объявления и время запроса.
    """

    __tablename__ = "watched_listings"

    listing_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ListingPhotoHash(Base):
    """Перцептивные хэши первых кадров объявления (services/photo_hashes.py, 19.11.2026).

    Отдельной таблицей, а не колонкой `listings`: не трогаем горячую таблицу при
    каждом хэшировании и выкате. Сами фото не храним — только dHash (64 бита) кадра.
    `cover_url` — обложка, по которой считали: сменилась (продавец перезалил) —
    хэшируем заново. `frames` = 0 — ни один кадр не скачался (повтор через сутки).
    """

    __tablename__ = "listing_photo_hashes"

    listing_id: Mapped[int] = mapped_column(ForeignKey("listings.id", ondelete="CASCADE"), primary_key=True)
    cover_url: Mapped[str | None] = mapped_column(Text)
    # dHash кадров по порядку (целые 0..2^64-1); пропущенный кадр — не пишется.
    hashes: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    frames: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    hashed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ListingSameCar(Base):
    """«Вероятно, та же машина» (services/same_car.py, план 18.11 № 20): пары
    объявлений с совпавшим фото при той же марке, модели и годе. Пара лежит в обе
    стороны (поиск по `listing_id`). Пересчитывается целиком раз в час worker-ом;
    ничего не скрывает — только метка на сайте."""

    __tablename__ = "listing_same_car"

    listing_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    other_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Наименьшее расстояние dHash между кадрами пары (0 — тот же снимок).
    distance: Mapped[int] = mapped_column(Integer, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BestPin(Base):
    """«Лучшее сейчас» на сайте: когда объявление последний раз стояло в первых
    `BEST_TOP_SLOTS` местах (решение владельца 19.11.2026). Вытесненное новыми
    находками не пропадает из карусели `BEST_PIN_HOURS` часов, а уезжает за первые
    12 мест. Только сайт: витрина бота это не читает. Старые строки чистит сам
    `public_feed.best_now`."""

    __tablename__ = "best_pins"

    listing_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_top_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class BotShownListing(Base):
    """Карточки, которые бот показал человеку не рассылкой (03.12.2026): витрина `/best`,
    её первые 3 в `/start`. Нужна кнопкам карточек (`handlers._button_listing`):
    «📷 Все фото», «Не то» работают, только если бот показывал это объявление этому
    человеку — пуши и превью фильтра для этого уже лежат в `sent_notifications`.

    Отдельная таблица, а не строки `sent_notifications`: та значит «прислано
    рассылкой» — по ней matching не шлёт машину повторно, считаются итоги триала,
    счётчики фильтров и «цена снижена»; показ в витрине не должен это менять. Одна
    строка на пару (upsert обновляет `shown_at`), старше 90 дней чистит worker."""

    __tablename__ = "bot_shown_listings"

    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    listing_id: Mapped[int] = mapped_column(
        ForeignKey("listings.id", ondelete="CASCADE"), primary_key=True
    )
    shown_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


@event.listens_for(Listing.seller_phone, "set")
def _hash_seller_phone(target: Listing, value: str | None, _old: Any, _initiator: Any) -> None:
    """Номер записан — обновить его признак; стёрт (None) — признак остаётся.

    Одна точка вместо правки каждого пути записи (sync, лента lalafo, карточка):
    новый путь не сможет «забыть» хэш. Bulk `update()` событие минует —
    `bot/db.save_seller_phone` считает хэш сам."""
    from app.services.phones import phone_hash

    digest = phone_hash(value)
    if digest is not None:
        target.seller_phone_hash = digest
