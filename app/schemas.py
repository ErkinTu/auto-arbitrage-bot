from typing import Annotated, Literal

from datetime import date, datetime

from pydantic import BaseModel, BeforeValidator, Field


def _listing_token(value: object) -> object:
    """Число объявления из базы → токен (`services/public_ids.py`). Наружу объявление
    уходит только токеном: сервисы работают с числом, а превращение — здесь, в схеме
    ответа, чтобы ни одна ручка не отдала число по забывчивости."""
    if isinstance(value, int) and not isinstance(value, bool):
        from app.services.public_ids import encode

        return encode(value)
    return value


# Токен объявления: 11 символов base62. В ответах — вместо числового id.
ListingToken = Annotated[str, BeforeValidator(_listing_token)]


class EstimateResponse(BaseModel):
    currency: str
    estimated_price: float
    estimated_range: dict[str, float]
    market_average: float
    market_median: float
    samples: int
    confidence: str
    used_mileage_window: str
    criteria: dict


class TrendPoint(BaseModel):
    date: str
    average_price_usd: float
    sample_count: int


class TrendResponse(BaseModel):
    mileage_bucket: str
    points: list[TrendPoint]


class DashboardSummary(BaseModel):
    total_listings: int
    active_listings: int
    analytics_eligible_listings: int
    brand_count: int
    model_count: int
    average_price_usd: float
    median_price_usd: float
    last_seen_at: datetime | None


class BrandStat(BaseModel):
    brand: str
    active_count: int
    average_price_usd: float
    median_price_usd: float


class MarketIntakeDay(BaseModel):
    day: date
    mashina: int
    lalafo: int
    total: int


class MarketPriceDistribution(BaseModel):
    step: float
    bins: list["PriceBin"]
    below: int
    above: int
    total: int
    median_usd: float | None


class BrandLiquidity(BaseModel):
    brand: str
    removed: int
    median_days: float


class TopModel(BaseModel):
    brand_id: int
    brand: str
    model_id: int
    model: str
    active: int
    new_7d: int
    median_price_usd: int
    p25_price_usd: int
    p75_price_usd: int
    median_year: int | None
    median_mileage_km: int | None
    price_change_30d: float | None


class MarketOverview(BaseModel):
    """Графики раздела «Аналитика» сайта (services/market_overview.py)."""

    intake: list[MarketIntakeDay]
    price_distribution: MarketPriceDistribution
    liquidity: list[BrandLiquidity]
    liquidity_days: int


class BrandItem(BaseModel):
    id: int
    name: str
    active_count: int


class ModelItem(BaseModel):
    id: int
    name: str
    active_count: int


class YearItem(BaseModel):
    year: int
    active_count: int
    analytics_eligible_count: int


class RepresentativeListing(BaseModel):
    id: ListingToken
    title: str
    image_url: str | None
    source_url: str


class AnomalyItem(BaseModel):
    id: ListingToken
    title: str
    year: int
    mileage_km: int | None
    city: str | None
    price_usd: float
    deviation_percent: float
    source_url: str


class AnomalySummary(BaseModel):
    count: int
    low_count: int
    high_count: int
    items: list[AnomalyItem]


class VehicleSummaryTrendPoint(BaseModel):
    period: str
    period_start: date
    average_price_usd: float
    median_price_usd: float
    # Среднее число активных объявлений в сутки внутри периода, а не сумма
    # суточных срезов: суммировать значило бы посчитать одну машину семь раз.
    sample_count: int


class VehicleIntakePoint(BaseModel):
    """Сколько объявлений появилось у нас за период (по `first_seen_at`)."""

    period: str
    period_start: date
    count: int


class VehicleHeader(BaseModel):
    brand: str
    model: str
    generation: str | None
    year: int


class AdminLoginRequest(BaseModel):
    token: str


class AdminMe(BaseModel):
    # None — админ вошёл на сайт по почте (аккаунт без Telegram, задача 87).
    telegram_id: int | None
    username: str | None
    first_name: str | None
    session_expires_at: datetime


class AdminUserItem(BaseModel):
    id: int
    telegram_id: int | None
    username: str | None
    first_name: str | None
    # Статус на момент запроса, по датам (`admin_users.effective_status`), а не
    # сохранённый ботом при последнем сообщении человека.
    access_status: str
    is_superuser: bool
    # Срок, который что-то значит для этого пользователя: триалу — свой,
    # подписчику — свой, члену группы — ничего.
    expires_at: datetime | None
    # Для «Нет доступа»: что закончилось (subscription | trial) и когда.
    lapsed_kind: str | None
    lapsed_at: datetime | None
    subscription_active: bool
    trial_active: bool
    filters_count: int
    blocks_count: int
    # Только оплаченные платежи; все попытки — в карточке.
    paid_payments_count: int
    last_event_at: datetime | None


class AdminUserPage(BaseModel):
    items: list[AdminUserItem]
    total: int
    limit: int
    offset: int
    # Сколько людей в каждом статусе при текущем поиске — для чипов-фильтров.
    status_counts: dict[str, int]


class AdminUserAccess(BaseModel):
    status: str
    in_group: bool
    # Скорость уведомлений прямо сейчас (`plans.effective_tier`): панель должна
    # отвечать «почему человек получает медленно», а не только «пускает ли».
    tier: str
    full_speed_from: datetime | None
    checked_at: datetime | None
    subscription_active: bool
    subscription_expires_at: datetime | None
    trial_used: bool
    trial_active: bool
    trial_started_at: datetime | None
    trial_expires_at: datetime | None


class AdminUserShort(BaseModel):
    id: int
    telegram_id: int | None
    username: str | None


class AdminUserReferral(BaseModel):
    invite_code: str | None
    invited_count: int
    bonuses_granted: int
    referrer: AdminUserShort | None


class AdminUserFilter(BaseModel):
    id: int
    enabled: bool
    label: str


class AdminUserBlock(BaseModel):
    id: int
    kind: str
    label: str


class AdminUserPayment(BaseModel):
    id: int
    amount: float
    currency: str
    status: str
    period_days: int
    # Код тарифа (`services/plans.py`); NULL = платёж до тарифной сетки.
    plan_code: str | None
    created_at: datetime | None
    paid_at: datetime | None


class AdminAccessBlock(BaseModel):
    """Отрезок оплаченного доступа: с какой скоростью и за что.

    Панель показывает расписание как есть (без склейки смежных): админу нужно
    видеть, какой блок каким платежом создан, а не красивую сводку.
    """

    tier: str  # full | delayed
    starts_at: datetime | None
    ends_at: datetime | None
    origin: str  # payment | referral | manual | backfill
    payment_id: int | None


class AdminUserEvent(BaseModel):
    event: str
    created_at: datetime | None


class AdminUserNotifications(BaseModel):
    sent_count: int
    last_sent_at: datetime | None


class AdminSiteSession(BaseModel):
    """Вход на сайт: устройство и время, без IP и без токена."""

    device: str | None
    created_at: datetime | None
    last_seen_at: datetime | None
    expires_at: datetime | None


class AdminUserDetail(BaseModel):
    id: int
    telegram_id: int | None
    username: str | None
    first_name: str | None
    access_status: str
    is_superuser: bool
    is_active: bool
    created_at: datetime | None
    access: AdminUserAccess
    referral: AdminUserReferral
    filters: list[AdminUserFilter]
    blocks: list[AdminUserBlock]
    payments: list[AdminUserPayment]
    access_blocks: list[AdminAccessBlock]
    events: list[AdminUserEvent]
    notifications: AdminUserNotifications
    # Сайт (раздел /admin, 19.11.2026): откуда пришёл, пауза, оплачено всего, входы на сайт.
    start_source: str | None = None
    paused_at: datetime | None = None
    paid_total: dict[str, float] = {}
    site_sessions: list[AdminSiteSession] = []


class AdminFunnelStep(BaseModel):
    event: str
    title: str
    users: int
    of_start_percent: float | None
    of_previous_percent: float | None


class AdminFunnel(BaseModel):
    days: int
    steps: list[AdminFunnelStep]


class AdminOverviewListings(BaseModel):
    total: int
    active: int
    analytics_eligible: int
    new_last_day: int
    average_price_usd: float | None
    median_price_usd: float | None
    last_seen_at: datetime | None


class AdminOverviewUsers(BaseModel):
    total: int
    member: int
    subscriber: int
    trial: int
    revoked: int


class AdminSourceRun(BaseModel):
    source: str
    mode: str
    status: str
    started_at: datetime | None
    finished_at: datetime | None
    new_count: int
    updated_count: int
    error_count: int
    error_message: str | None


class AdminOverview(BaseModel):
    listings: AdminOverviewListings
    users: AdminOverviewUsers
    sources: list[AdminSourceRun]
    funnel: AdminFunnel


class AdminParserRun(BaseModel):
    id: int
    source: str
    mode: str
    status: str
    started_at: datetime | None
    finished_at: datetime | None
    new_count: int
    updated_count: int
    price_changed_count: int
    deactivated_count: int
    error_count: int
    error_message: str | None


class AdminListingItem(BaseModel):
    id: int
    # Токен объявления (`public_ids.encode(id)`) — как в ссылке сайта `/car/<токен>`.
    token: str
    title: str
    price_usd: float | None
    year: int | None
    mileage_km: int | None
    city: str | None
    source: str
    is_active: bool
    analytics_eligible: bool
    quality_flags: list[str]
    last_seen_at: datetime | None
    deactivated_at: datetime | None


class AdminListingPage(BaseModel):
    items: list[AdminListingItem]
    total: int
    limit: int
    offset: int


class AdminPricePoint(BaseModel):
    observed_at: datetime | None
    price_usd: float | None
    event_type: str


class AdminStatusPoint(BaseModel):
    observed_at: datetime | None
    event_type: str
    old_status: str | None
    new_status: str | None
    details: dict | None


class AdminListingDetail(BaseModel):
    id: int
    token: str  # как в ссылке сайта `/car/<токен>`
    title: str
    raw_title: str | None
    brand: str | None
    model: str | None
    generation: str | None
    source: str
    external_id: str
    source_url: str
    image_url: str | None
    price_usd: float | None
    price_currency: str | None
    market_average_usd: float | None
    deviation_percent: float | None
    year: int | None
    mileage_km: int | None
    city: str | None
    body_type: str | None
    engine_volume: float | None
    fuel_type: str | None
    gearbox: str | None
    drive_type: str | None
    customs_status: str
    seller_type: str | None
    is_active: bool
    status: str
    analytics_eligible: bool
    normalization_status: str
    quality_flags: list[str]
    source_created_at: datetime | None
    first_seen_at: datetime | None
    last_seen_at: datetime | None
    deactivated_at: datetime | None
    price_history: list[AdminPricePoint]
    status_history: list[AdminStatusPoint]


class MileageInfo(BaseModel):
    """Что сделали с пробегом: без него честнее показать «поправки не было»."""

    requested_km: int | None
    window: str
    samples_in_window: int
    adjustment_usd: float


class PriceBin(BaseModel):
    from_usd: float
    to_usd: float
    count: int


class PriceDistribution(BaseModel):
    """Гистограмма цен когорты: корзины в усах IQR + хвосты отдельно."""

    step: float
    bins: list[PriceBin]
    below: int
    above: int
    total: int


class VehicleSummaryFuel(BaseModel):
    fuel: str | None  # None — топливо не указано
    label: str
    samples: int
    median_usd: float


class VehicleSummary(BaseModel):
    vehicle: VehicleHeader
    currency: str
    estimated_price: float
    estimated_range: dict[str, float]
    market_average: float
    market_median: float
    samples: int
    confidence: str
    mileage: MileageInfo
    representative_listing: RepresentativeListing | None
    anomalies: AnomalySummary
    price_distribution: PriceDistribution
    granularity: str
    trend: list[VehicleSummaryTrendPoint]
    intake: list[VehicleIntakePoint]
    # Топливо (19.11.2026): выбранный тип (None — все) и сравнение типов в когорте.
    fuel: str | None = None
    fuels: list[VehicleSummaryFuel] = []


# --- Публичный сайт (api/public/) --------------------------------------------
# Это контракт с фронтом: из этих моделей генерируются TS-типы
# (openapi-typescript). Полей с ПДн (seller_phone) здесь нет и быть не должно —
# тест tests/test_public_feed.py::test_no_personal_data_in_public_schema.


class PublicMarket(BaseModel):
    avg_price_usd: int
    samples: int
    diff_usd: int
    diff_percent: float
    verdict: Literal["good", "market", "high"]
    # Пробег в оценке: учтён — сравнили с корзиной `mileage_range` («50–100 тыс. км»);
    # не учтён (не указан или выше 300 тыс.) — сайт пишет это и красит бейдж серым.
    mileage_accounted: bool = False
    mileage_range: str | None = None
    # Индекс достоверности 0–100 (services/confidence.py) и баллы по составляющим
    # (samples / spread / mileage) для блока «Как посчитано».
    confidence_score: int = 0
    confidence_level: Literal["high", "good", "medium", "low"] = "low"
    confidence_parts: dict[str, int] = {}


class PublicDescription(BaseModel):
    """Описание продавца (телефоны замаскированы); text=None — описания нет."""

    text: str | None
    fetched_at: datetime | None


class PublicListing(BaseModel):
    # Токен объявления (`/car/<id>`, все ручки принимают его). Числа наружу нет.
    id: ListingToken
    # То же, что `id` (поле осталось для клиентов, которые читали `public_id`; уберём).
    public_id: ListingToken | None = None
    brand: str
    model: str
    year: int | None
    mileage_km: int | None
    engine_volume: float | None
    fuel_group: str | None
    gearbox: str | None
    body_type: str | None
    drive_type: str | None
    steering_wheel: str | None
    customs_status: str | None
    city: str | None
    is_foreign: bool
    seller_type: str | None
    source: str
    source_url: str
    image_url: str | None
    image_url_hd: str | None
    photo_count: int
    # До 3 лёгких фото (обложка первой) — веер миниатюр в карточке-строке.
    thumbs: list[str] = []
    price_usd: int | None
    price_kgs: int | None
    price_drop_usd: int | None
    market: PublicMarket | None
    # Размещено на источнике (дата создания; без неё — first_seen_at).
    published_at: datetime
    # Обновлено продавцом на источнике: max(создано, поднято) — mashina «Обновлено»
    # (`upped_at`), lalafo `updated_time`; null — источник даты не дал (задача 99).
    source_updated_at: datetime | None = None
    # Что показывать в ленте («обновлено N дн. назад») и ключ сортировки «Свежие»:
    # source_updated_at, без неё — first_seen_at. Всегда есть.
    updated_at: datetime
    # Получено нами: когда объявление впервые попало в базу.
    first_seen_at: datetime
    is_active: bool
    deactivated_at: datetime | None
    # Сколько ещё объявлений «вероятно, той же машины» (совпало фото; services/same_car.py).
    same_car_count: int = 0


class PublicPricePoint(BaseModel):
    at: datetime
    price_usd: int


class PublicListingDetail(PublicListing):
    images: list[str]
    # Видео продавца (id YouTube) — со страницы источника (services/listing_media.py).
    video_id: str | None = None
    price_history: list[PublicPricePoint]
    # Гостю и пользователю без подписки история (график) не отдаётся.
    price_history_locked: bool = False
    # «Вероятно, та же машина»: другие объявления с теми же фото (и снятые) — ближе первыми.
    same_car: list[PublicListing] = []


class PublicMedia(BaseModel):
    """Фото и видео после сверки со страницей источника (`/listings/{id}/media`)."""

    images: list[str]
    video_id: str | None
    photo_count: int
    is_active: bool


class PublicFeedPage(BaseModel):
    items: list[PublicListing]
    next_cursor: str | None


class PublicFeedCount(BaseModel):
    count: int
    approximate: bool
    # Конец последнего успешного обхода любого источника (UTC) — «обновлено N мин назад».
    updated_at: datetime | None = None


class PublicHistogram(BaseModel):
    """Корзины по `step` от `min` до `max`: последняя — «`max` и больше»,
    первая у года — «`min` и раньше»."""

    min: int
    max: int
    step: int
    counts: list[int]


class PublicFeedHistograms(BaseModel):
    price: PublicHistogram
    year: PublicHistogram
    mileage: PublicHistogram


class PublicFacetItem(BaseModel):
    value: str
    count: int
    label: str | None = None  # подпись, если value — код (регионы)


class PublicFeedFacets(BaseModel):
    """Значения для чипов панели фильтров (из базы). `value` — что слать в
    одноимённый параметр ленты; сравнение там без учёта регистра."""

    regions: list[PublicFacetItem]
    body_types: list[PublicFacetItem]
    gearboxes: list[PublicFacetItem]
    drive_types: list[PublicFacetItem]
    steering: list[PublicFacetItem]
    cities: list[PublicFacetItem]
    customs: list[PublicFacetItem]



# --- Роли сайта (api/auth.py) --------------------------------------------------


class SiteUser(BaseModel):
    id: int
    # NULL — аккаунт без Telegram (вошёл по почте).
    telegram_id: int | None
    username: str | None
    first_name: str | None
    email: str | None = None
    # Способы входа аккаунта: telegram, email.
    methods: list[str] = []


class SiteAccess(BaseModel):
    status: Literal["member", "subscriber", "trial", "revoked"]
    active: bool
    expires_at: datetime | None


class SiteDevice(BaseModel):
    id: int
    device: str | None
    client: Literal["web", "app"] = "web"
    method: str | None = None
    created_at: datetime | None
    last_seen_at: datetime | None
    current: bool


class SiteCapability(BaseModel):
    """Строка матрицы доступа для текущей роли (`services/access_matrix.py`)."""

    allowed: bool
    # Какая роль откроет: фронт показывает «Войти» (user) или «Оформить подписку» (subscriber).
    need: Literal["user", "subscriber", "admin"] | None
    # Лимит для роли; None — без ограничения. period: day — в сутки, total — всего.
    limit: int | None
    period: Literal["day", "total"] | None


class SiteMe(BaseModel):
    role: Literal["guest", "user", "subscriber", "admin"]
    user: SiteUser | None
    access: SiteAccess | None
    session_expires_at: datetime | None = None
    capabilities: dict[str, SiteCapability] = {}
    # Расширенные права (у админа) спят: вход старше SITE_ADMIN_FRESH_HOURS, роль —
    # как у обычного аккаунта, нужен повторный вход. Имя без «admin» — схема уходит партнёрам.
    reauth_required: bool = False


AuthClient = Literal["web", "app"]


class AppTokens(BaseModel):
    """Токены приложения (`client="app"`): access — в `Authorization: Bearer`,
    refresh — только в `POST /auth/refresh` (одноразовый, каждый раз новый)."""

    token_type: Literal["Bearer"] = "Bearer"
    access_token: str
    access_expires_at: datetime
    refresh_token: str
    refresh_expires_at: datetime


class AuthResult(SiteMe):
    """Ответ входа любым способом. Сайт: cookie в заголовке, `tokens` = null.
    Приложение: `tokens`. `is_new` — аккаунт только что создан (первый вход по почте)."""

    tokens: AppTokens | None = None
    is_new: bool = False


class LoginExchangeRequest(BaseModel):
    token: str
    client: AuthClient = "web"


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=10, max_length=200)


class LogoutRequest(BaseModel):
    """Приложение может прислать refresh: закроется его сессия, даже если access истёк."""

    refresh_token: str | None = Field(default=None, max_length=200)


class EmailStartRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    # login — вход/регистрация; link — привязать почту к вошедшему аккаунту (нужна сессия).
    purpose: Literal["login", "link"] = "login"


class EmailStartResult(BaseModel):
    """Ответ одинаковый для любого адреса — по нему не узнать, есть ли аккаунт."""

    sent: bool = True
    email: str  # маска: i***@gmail.com
    expires_at: datetime
    resend_after: int  # секунд до «Отправить ещё раз»
    code_length: int = 6


class EmailVerifyRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=4, max_length=12)
    purpose: Literal["login", "link"] = "login"
    client: AuthClient = "web"


class EmailLinkRequest(BaseModel):
    token: str = Field(min_length=10, max_length=100)
    client: AuthClient = "web"


class TgLoginStartRequest(BaseModel):
    client: AuthClient = "web"
    # true — подключить Telegram к вошедшему аккаунту (нужна сессия), а не войти.
    link: bool = False


class TgLoginStart(BaseModel):
    """Начало входа кнопкой: открыть `bot_url`, показать `code`, опрашивать с `poll_token`."""

    bot_url: str
    code: str
    poll_token: str
    expires_at: datetime


class TgLoginPollRequest(BaseModel):
    poll_token: str = Field(min_length=10, max_length=100)


class TgLoginPoll(BaseModel):
    """pending — ждём; confirmed — вошли (cookie уже поставлена, `me` — кто);
    denied — в боте нажали «Не я» или не тот код; expired — истёк или уже использован."""

    status: Literal["pending", "confirmed", "denied", "expired"]
    me: SiteMe | None = None
    tokens: AppTokens | None = None


# --- Избранное аккаунта (api/me_favorites.py, задача 88) -------------------------


class FavoriteIds(BaseModel):
    """id избранного (публичные; число — если публичные id выключены), новые первыми."""

    ids: list[str]
    count: int
    limit: int | None


class FavoriteChange(FavoriteIds):
    added: bool


class FavoriteItem(BaseModel):
    listing: PublicListing
    added_at: datetime
    # Цена в момент добавления: «подешевело на $N с тех пор, как вы сохранили».
    price_usd_at_add: float | None


class FavoritesList(BaseModel):
    items: list[FavoriteItem]
    count: int
    limit: int | None


class RefsResolveResult(BaseModel):
    """Старая ссылка → токен; null — не узнана, окно перехода закрыто или исчерпан лимит."""

    tokens: dict[str, str | None]


class FavoriteImport(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=200)


class FavoriteImportResult(FavoriteIds):
    added: int
    already: int
    # Не поместились в лимит роли — сайт показывает «перенесли N из M».
    skipped_limit: int
    # Непонятные или пропавшие из базы id локального списка.
    unknown: int


# --- Фильтры уведомлений (профиль сайта = фильтры бота) ------------------------


FuelGroupCode = Literal["petrol", "petrol_gas", "hybrid", "electric", "diesel"]


class PushFilterIn(BaseModel):
    """Фильтр уведомлений с сайта — те же 8 критериев, что в панели бота.

    Модели (`model_ids`, задача 102) — несколько, только выбранных марок: у
    марки с выбранными моделями приходят только они, марка без моделей — любая.
    `model_id` — прежнее поле (одна модель), принимается ради старых вкладок
    сайта и добавляется к `model_ids`. Годы — либо диапазон, либо «не старше N
    лет». `below_market_percent` = null — без «ниже рынка»; `region` = null —
    «Все авто» (вся КР и зарубеж).
    """

    brand_ids: list[int] = Field(default_factory=list, max_length=10)
    model_ids: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=10)
    model_id: int | None = Field(default=None, ge=1)
    year_from: int | None = None
    year_to: int | None = None
    max_age_years: int | None = None
    mileage_max_km: int | None = None
    price_max_usd: int | None = None
    price_min_usd: int | None = None  # цена «от» (задача 95)
    below_market_percent: int | None = None
    below_market_min_usd: int | None = None  # выгода в $, только вместе с below_market_percent
    region: str | None = Field(default=None, max_length=16)
    fuel_groups: list[FuelGroupCode] = Field(default_factory=list, max_length=5)


class PushFilterUpdate(PushFilterIn):
    """Правка: `updated_at` — версия, которую человек видел (иначе 409)."""

    updated_at: datetime | None = None


class PushFilterBrand(BaseModel):
    id: int
    name: str


class PushFilterModel(BaseModel):
    id: int
    name: str
    brand_id: int


class PushFilter(BaseModel):
    id: int
    summary: str  # та же строка, что в боте («Toyota, Lexus · до $15 000 · ниже рынка на 10%+»)
    brands: list[PushFilterBrand]
    # Выбранные модели (задача 102): по марке, затем по имени; пусто — любые.
    models: list[PushFilterModel] = Field(default_factory=list)
    # Прежние поля: заполнены, только когда марка одна и модель одна.
    model_id: int | None
    model_name: str | None
    year_from: int | None
    year_to: int | None
    max_age_years: int | None
    mileage_max_km: int | None
    price_max_usd: int | None
    price_min_usd: int | None = None
    below_market_percent: int | None
    below_market_min_usd: int | None = None
    region: str | None
    fuel_groups: list[str]
    # «Ниже рынка» без порога и «без зарубежных» — старые фильтры бота; сайт их
    # показывает, а при сохранении записывает уже в новом виде.
    legacy: bool
    sent_7d: int
    best_percent_7d: float | None
    updated_at: datetime | None


class PushFilterOptionsRegion(BaseModel):
    value: str
    label: str


class PushFilters(BaseModel):
    items: list[PushFilter]
    used: int
    limit: int
    can_edit: bool  # доступ к пушам есть (подписка, триал, группа)
    max_brands: int
    max_models: int = 10
    brands: list[PushFilterBrand]  # марки, которые есть у бота (выбирать можно только их)
    market_percents: list[int]
    regions: list[PushFilterOptionsRegion]


class PushPreviewDay(BaseModel):
    date: date
    count: int


class PushFilterPreview(BaseModel):
    """«За 7 дней прислал бы N авто»: по дням (местное время) и до 6 примеров
    (самые выгодные из ещё продающихся)."""

    days: int
    total: int
    per_day_avg: float
    by_day: list[PushPreviewDay]
    without_market: int  # из total — без оценки рынка (фильтр без «ниже рынка»)
    samples: list[PublicListing]
    # Без подписки: машин не показываем (только цифры), проверок в сутки — лимит.
    limited: bool = False
    free_left: int | None = None


class EstimateLevelYear(BaseModel):
    year: int
    count: int


class EstimateLevel(BaseModel):
    """Один уровень точности оценки (`services/estimate_levels.py`)."""

    level: int
    label: str
    available: bool
    estimated_price: float | None
    estimated_range: dict[str, float] | None
    samples: int
    confidence: str  # high | medium | low | none
    window: str | None
    years: list[EstimateLevelYear]
    archive_count: int
    year_step_percent: float | None
    year_step_source: str | None  # data | default; у уровня 1 — None


class EstimateLevels(BaseModel):
    levels: list[EstimateLevel]
