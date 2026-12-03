import logging
from datetime import date
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

# Минимальная длина ключа токенов объявлений на боевом окружении (символов).
LISTING_TOKEN_KEY_MIN_LENGTH = 16
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
# Зарезервированные под примеры и тесты имена (RFC 2606/6761) — боевыми не бывают.
_RESERVED_SUFFIXES = (".localhost", ".test", ".example", ".invalid", ".example.com", ".example.net", ".example.org")
_RESERVED_HOSTS = {"example", "example.com", "example.net", "example.org"}


def _is_public_https(url: str) -> bool:
    """https-адрес не на локальной машине и не тестовый домен — признак боевого окружения."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if parts.scheme != "https" or not host or host in _LOCAL_HOSTS or host in _RESERVED_HOSTS:
        return False
    return not host.endswith(_RESERVED_SUFFIXES)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://car_user:car_password@localhost:5432/car_analytics"
    # Postgres сам рвёт сессию, простоявшую с открытой транзакцией дольше N
    # секунд (страховка от «забытой» транзакции, которая держит DDL при выкатке
    # и весь трафик за ним — 21.10.2026). Не 60, а 300: парсеры между запросами
    # к БД ходят в HTTP с ретраями (до ~3 мин при лежащем прокси), и короткий
    # таймаут ронял бы их прогоны. 0 = выключено.
    db_idle_in_transaction_timeout_seconds: int = 300

    mashina_api_url: str = "https://mashina.kg/api/mbank-proxy/v1/ads/listings"
    lalafo_base_url: str = "https://lalafo.kg"
    # Прокси ТОЛЬКО для lalafo-запросов: Cloudflare lalafo блокирует
    # датацентровые IP (AWS -> 403), нужен резидентный выход. Пусто = напрямую.
    # Форматы: http://user:pass@host:port или socks5://127.0.0.1:1080.
    lalafo_proxy_url: str = ""
    nbkr_rates_url: str = "https://www.nbkr.kg/XML/daily.xml"
    request_timeout_seconds: float = 20.0
    request_delay_seconds: float = 2.0
    request_retry_attempts: int = 5
    request_retry_backoff_seconds: float = 10.0
    user_agent: str = "CarAnalyticsMVP/0.1 (contact: your-email@example.com)"

    allowed_brands: str = "BMW,Audi,Toyota,Kia"
    missing_full_scans_before_deactivation: int = 2
    default_page_size: int = 100
    default_max_pages: int = 5
    default_max_items: int = 500
    default_sync_interval_minutes: int = 60

    # Кэш ответов публичных справочников и аналитики (`core/cache.py`). Данные
    # меняются раз в цикл бота (10 мин), так что 5 минут — безопасно. 0 = выкл.
    api_cache_ttl_seconds: int = 300
    # Потолок записей в кэше: ключ = ручка + параметры, перебор параметров
    # снаружи не должен раздуть память процесса.
    api_cache_max_entries: int = 2000
    # Сколько браузер/CDN может держать публичный GET (заголовок Cache-Control).
    # Меньше серверного TTL: клиент не должен залипать на старых данных.
    api_public_max_age_seconds: int = 60

    # --- Внешний API: лимиты и защита (`core/ratelimit.py`, `core/http.py`) ----
    # Swagger/OpenAPI. На проде выключать: схема — карта всех ручек для чужих.
    api_docs_enabled: bool = True
    # Swagger для внешнего разработчика на домене сайта (`api/partner_docs.py`):
    # `/api/v1/docs`, только открытые наружу ручки, HTTP Basic. Формат —
    # `логин:пароль,логин2:пароль2`. Пусто — ручки нет (404). Убрать человека —
    # удалить его пару и перезапустить api.
    partner_docs_users: str = ""
    # Потолок тела запроса. Самый большой легитимный — webhook Finik (~1-2 КБ).
    api_max_body_bytes: int = 65_536
    # Выключатель лимитов целиком (аварийный, не для прода).
    rate_limit_enabled: bool = True
    # Токен-бакет на IP: N запросов в минуту в среднем, всплеск до BURST.
    # public — справочники/дашборд; heavy — оценка и графики (тяжёлые SQL);
    # admin — панель (экран делает 5-10 запросов разом, лимит щедрый).
    rate_limit_public_per_minute: int = 120
    rate_limit_public_burst: int = 60
    rate_limit_heavy_per_minute: int = 30
    rate_limit_heavy_burst: int = 15
    rate_limit_admin_per_minute: int = 600
    rate_limit_admin_burst: int = 200
    # Общий на всех потолок тяжёлых ручек: распределённый скрейпинг с сотни IP
    # не должен положить базу, даже если каждый IP в своей норме. 0 = без него.
    rate_limit_heavy_global_per_minute: int = 600
    # Серверный рендер сайта из кэша (Nuxt swr, 18.11.2026): кэшированный рендер
    # не знает IP посетителя (Nitro передаёт ему только cookie), и все его запросы
    # пришли бы с одного адреса контейнера web. Сайт подписывает их заголовком
    # `X-SSR-Key` = SSR_SHARED_KEY (тот же в NUXT_API_SSR_KEY у web); такие запросы
    # БЕЗ X-Forwarded-For считаются отдельным ведром «ssr» со своим лимитом.
    # Пусто — выключено (всё как раньше, по IP).
    ssr_shared_key: str = ""
    rate_limit_ssr_per_minute: int = 1200
    rate_limit_ssr_burst: int = 300
    # Медленный запрос — warning в лог (с X-Request-ID), чтобы видеть, что
    # тормозит, до того как начнутся таймауты. 0 = не логировать.
    api_slow_request_ms: int = 1500
    # Потолок одного SQL-запроса из API (мс). База общая с ботом и worker:
    # тяжёлый запрос снаружи не должен держать её дольше этого. Ставится только
    # соединениям процесса `api` (main.py); бот и worker его не получают —
    # у rebuild-stats запросы законно длинные. 0 = без потолка.
    api_statement_timeout_ms: int = 10_000

    # --- Публичный сайт (services/public_feed.py, api/public/) -----------------
    # Адрес сайта: канонические ссылки, Open Graph, sitemap. Пока sslip.io,
    # переезд на свой домен — только смена переменной (PLATFORM_ADR.md § Домен).
    site_url: str = ""
    # Порог раскраски «выгодно / в рынке / дорого» по отклонению от средней, %.
    public_deal_threshold_percent: float = 5.0
    # Кэш ленты короче общего: она пополняется каждые 10 минут, и «Новые» не
    # должны запаздывать на полный TTL справочников.
    public_feed_cache_seconds: int = 60
    # Прогрев кэша главной сайта (services/warmup.py): раз в N секунд пересчитываем
    # ленту/счётчик/«лучшее»/справочники ДО истечения TTL, чтобы посетитель не ждал
    # холодного запроса. 0 — выключить.
    public_warmup_interval_seconds: int = 45
    # Новые объявления появляются в ленте сайта по одному за это время после
    # обхода (sync._schedule_feed_reveal); 0 — сразу, как раньше.
    site_feed_spread_seconds: int = 300
    public_feed_max_limit: int = 48
    # Вход на сайт через бота (`/login`): срок ссылки.
    site_login_token_ttl_minutes: int = 10
    # Вход кнопкой «Войти через Telegram»: сколько живёт запрос входа (подтвердить в
    # боте и вернуться на сайт), `services/site_tg_login.py`.
    site_tg_login_ttl_minutes: int = 5
    # Сессия сайта (cookie): дней без визита до выхода — срок скользящий,
    # продлевается при использовании (задача 87, 03.12.2026; было 7 дней от входа).
    site_session_ttl_days: int = 15
    # Права админа на сайте — часов с момента входа (было: вся сессия админа 1 ч).
    # Дальше сессия жива, но роль — как у обычного аккаунта, пока не войдёт заново.
    site_admin_fresh_hours: int = 12
    # Устройств (сессий) на пользователя сайта: новый вход выбивает самое
    # старое — подписку не раздать на всех (решение владельца 11.11.2026).
    site_max_sessions: int = 2
    # Приложение (задача 87): access-токен в `Authorization: Bearer` (минуты) и
    # refresh (дни без использования; одноразовый, ротация). Лимит устройств —
    # отдельно от браузеров: сайт + приложение не выбивают друг друга.
    site_app_access_ttl_minutes: int = 15
    site_app_refresh_ttl_days: int = 15
    site_app_max_sessions: int = 2
    # Избранное в аккаунте (задача 88): сколько машин хранить по ролям. Гость — в
    # localStorage браузера (50, держит сайт). Лишнее не отрезается молча — 409.
    site_favorites_user_limit: int = 200
    site_favorites_subscriber_limit: int = 1000

    # --- Вход по почте: код из письма (задача 87, services/email_login.py) -----
    # Пусто — вход по почте выключен (ручки отвечают 503). `console` — письмо
    # пишется в лог (ТОЛЬКО разработка: код виден в логах), `smtp` — отправка.
    mail_backend: str = ""
    mail_from: str = ""  # «SKUPKA <no-reply@домен>»; домен — с SPF/DKIM/DMARC
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True  # 587 + STARTTLS; для 465 — smtp_ssl
    smtp_ssl: bool = False
    smtp_timeout_seconds: float = 15.0
    email_code_ttl_minutes: int = 10
    # Неверных попыток на «окно» активных кодов адреса (не на каждый код): исчерпали —
    # гаснут все активные коды адреса; новый код открывает новое окно.
    email_code_max_attempts: int = 5
    # Сколько последних неиспользованных кодов адреса действуют одновременно (письма
    # приходят с задержкой — человек мог ввести код из предыдущего).
    email_active_codes: int = 3
    # Повтор письма на тот же адрес — не раньше чем через N секунд; потолки в сутках:
    # на пару (адрес, IP), общий на адрес (чужие запросы с других IP не должны запереть
    # владельцу вход его же адресом) и на IP. У `purpose=link` счётчики отдельные от
    # login. Считаются по `auth_codes` в базе, а не в памяти процесса: переживают
    # рестарт и годятся для нескольких воркеров.
    email_resend_seconds: int = 60
    email_pair_sends_per_day: int = 5
    email_sends_per_day: int = 30
    email_ip_sends_per_hour: int = 10
    email_ip_sends_per_day: int = 30
    # Фильтры уведомлений с сайта (`api/me_filters.py`): пауза между изменениями
    # одного человека и потолок в час (создать/изменить/удалить) — сайт не должен
    # стать способом дёргать базу и бота сериями; сообщение «фильтр изменён на
    # сайте» в бота — не чаще раза в N минут (серия правок ≠ серия сообщений).
    site_filter_write_pause_seconds: int = 5
    site_filter_writes_per_hour: int = 30
    site_filter_bot_notify_minutes: int = 10
    # Предпросмотр фильтра уведомлений без подписки: расчётов в сутки на
    # человека (тяжёлый запрос) — и без самих машин, только цифры.
    site_filter_preview_free_per_day: int = 30
    # Описание lalafo по открытию страницы авто — запрос через платный прокси.
    # Выключено: описание пишет обход из карточки, которую он и так берёт.
    site_description_lalafo_on_demand: bool = False
    # Живая проверка «не снято ли» (services/liveness.py, 12.11.2026): снятое —
    # из «Лучшего», избранного и со страницы авто раньше, чем дойдёт обход.
    liveness_enabled: bool = True
    liveness_lalafo: bool = True  # lalafo — через прокси (~4–9 КБ на карточку)
    liveness_best_minutes: int = 5  # «Лучшее сейчас» на сайте
    liveness_watched_minutes: int = 30  # избранное (id из /public/listings?ids=)
    liveness_watched_hours: int = 24  # сколько помним запрошенные id
    liveness_open_minutes: int = 60  # страница авто по открытию
    liveness_max_per_pass: int = 200

    # Хэши фото для поиска той же машины (services/photo_hashes.py, 19.11.2026):
    # первые кадры активных объявлений, только хэш. CDN mashina и lalafo
    # отдают картинки без прокси; входящий трафик Lightsail бесплатный.
    photo_hash_enabled: bool = True
    photo_hash_frames: int = 3
    photo_hash_requests_per_second: float = 5.0
    photo_hash_batch: int = 100
    # Пары «вероятно, та же машина» (services/same_car.py): порог dHash из замера 19.11
    # (та же машина 0–4, разные 16–31) и как часто пересчитывать.
    same_car_max_distance: int = 8
    same_car_rebuild_minutes: int = 60

    cors_origins: str = "http://localhost:5173,http://localhost:5174,http://localhost:5175"

    telegram_bot_token: str = ""
    telegram_access_chat_id: str = ""  # id закрытой группы/канала вида -100...; бот должен быть админом
    bot_fresh_interval_minutes: int = 10
    bot_fresh_period: str = "1d"
    bot_fresh_page_size: int = 20  # объявлений на марку за цикл (1 страница)
    # lalafo: авто больше, чем на mashina; API отдаёт максимум 50 на страницу
    # (при большем per-page молча ужимает до 50) + VIP-поднятые сверху.
    lalafo_fresh_page_size: int = 50
    # Раздельные паузы lalafo: лента марки — тяжелый запрос (3с; до 31.10.2026
    # было 5с — 2.2 плана PUSH_PIPELINE_PLAN, откат этой же переменной),
    # карточка — лёгкий GET. При 429 парсер сам удваивает detail-паузу до конца цикла.
    lalafo_feed_delay_seconds: float = 3.0
    lalafo_detail_delay_seconds: float = 0.5
    # Catch-up: если ВСЯ fresh-страница оказалась новой, значит между циклами
    # был пропуск (простой) — дочитываем до N дополнительных страниц.
    bot_catchup_max_pages: int = 3
    # Окно, в котором событие new/price_changed ещё считается кандидатом на пуш.
    # Шире = больше попыток сматчиться, пока daily_market_stats догоняет цену
    # (sent_notifications дедуплицирует, повторов не будет).
    bot_new_lookback_minutes: int = 180
    # Уведомлять только о свежих по дате ПУБЛИКАЦИИ на источнике: VIP-поднятые
    # старые объявления всплывают в «свежей» ленте, но «новинками» не являются.
    bot_max_listing_age_hours: int = 12
    bot_below_avg_factor: float = 0.95
    bot_below_avg_min_samples: int = 5
    bot_access_cache_ttl_seconds: int = 600
    # Потолок фильтров на пользователя: ограничивает объём матчинга и флуд.
    # Проверяется в начале визарда (/add_filter) и защитно при создании фильтра.
    # Действует ТОЛЬКО на создание: у кого фильтров уже больше (лимит снижали
    # с 10), они продолжают работать — молча выключать чужую настройку хуже,
    # чем временно нарушенный инвариант. См. db.py::filters_quota.
    bot_max_filters_per_user: int = 5
    # Порог «ниже рынка» базового фильтра (кнопка «триал + фильтр» в онбординге,
    # пресеты «КР»/«Бишкек»). 20% — выбор 52% пользователей и самый тихий вариант;
    # перед сменой — замер объёма: `cli.py preset-volume`.
    bot_base_filter_percent: int = 20
    # Пуши — только объявления с настоящим фото (`images.real_photo`: заглушка
    # mashina не фото). Пробег для пуша НЕ обязателен (решение владельца
    # 02.11.2026, вместо прежнего BOT_REQUIRE_COMPLETE_LISTINGS): пуши идут по
    # всем пробегам и без пробега — рынок для них считается по всем пробегам
    # модели и года. Превью нового фильтра — по тем же правилам. Полные данные
    # (`matching.is_complete_listing`) требует только витрина «Лучшее сейчас».
    # False — без проверки фото.
    bot_push_require_photo: bool = True
    # Скидка к рынку больше этого — почти всегда не находка, а ошибка цены,
    # аренда или «цена за долю» (Lexus ES 2020 за $1800 = «−93%»). Такие не
    # шлём и не показываем нигде. 0 = без отсечки.
    bot_max_below_market_percent: float = 60.0
    # Витрина «Лучшее сейчас» (01.11.2026): машины не старше стольких лет —
    # у старых (1993 г., 450 тыс. км) средняя по рынку шумная, и они забивали
    # топ «скидками» 50–59%. 0 = без ограничения.
    bot_showcase_max_age_years: int = 21  # 2005+ допускаются при хорошем скоре (best_picks)
    # «Лучшее сейчас» (сайт `/public/best` и бот `/best`) — общий скоринг
    # `services/best_picks.py`, описание — `docs/planning/BEST_PICKS.md`.
    best_min_photos: int = 3
    best_new_age_years: int = 8  # «новая» = не старше 8 лет (2018+ в 2026)
    best_new_slots: int = 5  # первые N мест — новые машины
    best_min_year: int = 2005  # старше — не берём вообще
    best_old_min_score: float = 0.55  # не новые — только с хорошим скором
    best_max_per_model: int = 2
    # Сайт: первые N мест — свежий расчёт; вытесненные оттуда держатся в карусели ещё
    # `best_pin_hours` часов, уже за этими местами (решение владельца 19.11.2026).
    best_top_slots: int = 12
    best_pin_hours: int = 12
    # Потолок пушей одному чату за цикл — ПО ТАРИФУ (`plans.effective_tier`):
    # full = группа/триал/платный полный, delayed = платный медленный (и фолбэк).
    # Сверх лимита объявление пропускаем без записи в sent_notifications — придёт
    # в следующем цикле. Кто именно проходит в лимит, решает не порядок прихода,
    # а приоритет фильтра (`matching.filter_priority`: «ниже рынка» → марка/
    # модель → «все авто», внутри уровня — по % ниже рынка). Замер на проде
    # (2026-09-06): плоский потолок 10 упирался у 15 юзеров, у одного из них
    # «все авто» вытеснял «ниже рынка» в ноль. 0 = без ограничения.
    # Старое имя BOT_MAX_NOTIFICATIONS_PER_USER_PER_CYCLE больше не читается.
    bot_max_notifications_per_user_per_cycle_full: int = 50
    bot_max_notifications_per_user_per_cycle_delayed: int = 20
    # Повтор «цена снижена» (задача 51, решение владельца 27.11.2026): машина,
    # которая уже приходила человеку, приходит ещё раз, если подешевела заметно —
    # на `min_usd` И на `min_percent` от цены в прошлом пуше этому человеку.
    # Только фильтрам с маркой/моделью или «ниже рынка» («все авто» — нет).
    # Первый повтор — не раньше `first_delay_minutes` после исходного пуша
    # (продавец часто правит цену сразу после подачи), дальше — не чаще раза в
    # `repeat_hours`. Снижение старше `window_hours` уже не новость.
    # Выключено по умолчанию: включать после замера `cli.py price-drop-volume`.
    bot_price_drop_enabled: bool = False
    bot_price_drop_min_usd: float = 100.0
    bot_price_drop_min_percent: float = 3.0
    bot_price_drop_first_delay_minutes: int = 60
    bot_price_drop_repeat_hours: int = 24
    bot_price_drop_window_hours: int = 24
    # Разовая подборка сразу после создания фильтра — противовес точке отсчёта
    # (без неё человек сидит в тишине до первой новой машины).
    # 3, а не 10: превью — доказательство «фильтр работает», а не лента; десять
    # карточек подряд новичку читаются как спам ещё до первой настоящей рассылки.
    bot_filter_preview_limit: int = 3
    bot_filter_preview_max_age_hours: int = 24
    # Группировка: если за цикл одному человеку набирается столько и больше
    # объявлений ОДНОЙ марки, они уезжают одним сообщением-списком вместо N
    # карточек. 0 = выключено (по карточке на объявление, как сейчас).
    # Замер на проде (14 дней): обычный цикл — 5 сообщений на человека (p90 12),
    # а первый цикл после ночной паузы — в среднем 28, максимум 55. Значение 3
    # сжимает утренний залп в несколько раз; лимиты Telegram при этом те же
    # (≈30 сообщений/с суммарно, не чаще 1/с в один чат).
    # С 22.10.2026 (этап 2 плана): если сверх топа с фото набралось столько и
    # больше — всё это уходит ОДНИМ списком с разделами по маркам и кнопкой
    # «📷 Показать с фото» (по 3 карточки, кнопка переезжает вниз); меньше —
    # карточками. У самого списка нет «Не то» — она у карточек.
    # Рекомендация — 3, значение по замеру на проде.
    bot_group_min_listings: int = 0
    # Карточки с фото (план 22.10.2026): сколько лучших объявлений человеку за
    # цикл уходят фото + подписью + кнопками «Не то»/«Открыть»; остальные —
    # текстовыми карточками нового вида. Те же N — у витрины (/best, /start) и
    # превью фильтра. 0 = откат: прежний текст карточки и прежняя кнопка
    # «не показывать такие», без фото (правка .env и рестарт bot).
    bot_rich_cards_per_cycle: int = 3
    # «📷 Все фото» (план 01.11.2026, п. А): если объявление не видели дольше
    # стольких часов, перед альбомом один запрос к источнику — не снято ли (фото
    # на CDN живут дольше объявления). Свежие пуши fresh-цикл видит каждые 10 мин
    # и задержку не получают. 0 = не проверять (только флаг is_active).
    bot_photos_recheck_hours: float = 6.0
    # Сколько альбомов «Все фото» человек получает за час (п. Г плана 01.11):
    # защита от выкачивания фото через бота. Сверх — объяснение и ссылка на
    # сайт. 0 = без лимита.
    bot_photos_albums_per_hour: int = 30
    # Номер продавца в WhatsApp под альбомом «Все фото» (01.11.2026, п. Ж):
    # под спойлером, только номер — без имени. false = прежняя кнопка
    # «Связаться на сайте» и без запроса страницы mashina ради номера.
    bot_seller_phone_enabled: bool = True
    # Ключ HMAC признака номера `listings.seller_phone_hash` (18.11.2026,
    # services/phones.py). Секрет: с ним номер подбирается перебором. Пусто —
    # признак не считается. Сменить ключ = все признаки разойдутся со старыми.
    seller_phone_hash_key: str = ""
    # Токен объявления (03.12.2026, services/public_ids.py): единственный id объявления
    # наружу — сайт, API, приложение, кнопки бота. Ключ шифрования id — СЕКРЕТ, НЕ
    # МЕНЯТЬ после запуска (все выданные ссылки перестанут открываться). Боевое окружение
    # (`is_production`) без ключа или с ключом короче 16 символов не стартует; локально
    # пусто — ключ разработки с предупреждением в логе (openssl rand -base64 32).
    listing_token_key: str = ""
    # Старые ссылки (services/numeric_links.py): алфавит Sqids, по которому сайт
    # выдавал ссылки 18.11–03.12 (только чтобы их узнавать), и последний день, когда
    # старые ссылки (Sqids и числа) ещё принимаются. Пусто/прошло — только токены.
    public_id_alphabet: str = ""
    legacy_refs_until: date | None = None
    # В окне перехода: старых адресов в сутки с IP (число — ещё и только отправленное
    # ботом) и старых id в `?ids=`/импорте избранного в сутки с IP.
    numeric_link_daily_limit: int = 30
    numeric_ids_daily_limit: int = 100
    # Фото в Telegram файлом, скачанным самим ботом (18.11.2026): Telegram
    # запоминает неудачную загрузку по ссылке и потом отвечает из кэша ошибки.
    # false = прежнее поведение (только ссылка, потом ссылка с ?cb=).
    bot_photo_upload_enabled: bool = True
    # Защита от частых нажатий (план 01.11.2026, п. К).
    # Потоки: каждый запрос бота к базе идёт через пул потоков. Пул Python по
    # умолчанию — min(32, CPU+4) = 6 на проде, и медленный источник по нажатию
    # «Все фото» выедал его целиком: бот не отвечал никому. Теперь пул базы
    # задан явно, а запросы к источникам по нажатию — в своём маленьком пуле.
    bot_db_threads: int = 20
    bot_click_source_threads: int = 3
    # Таймаут запроса к источнику ПО НАЖАТИЮ (у fresh-цикла свой, общий):
    # человек 20 с не ждёт — не успели, работаем с тем, что в базе.
    bot_click_timeout_seconds: float = 8.0
    # Общий ограничитель апдейтов на человека («ведро токенов»): BURST действий
    # подряд, дальше RATE в секунду. Сверх — апдейт отбрасывается. 0 = выключен.
    bot_throttle_burst: int = 5
    bot_throttle_rate_per_second: float = 1.0
    # «Лучшее сейчас» / «Показать ещё»: не чаще раза в N с и не больше M страниц
    # за 10 минут на чат. 0 = без ограничения.
    bot_showcase_cooldown_seconds: float = 5.0
    bot_showcase_pages_per_10min: int = 20
    # Витрина в /start — не чаще раза в N минут на чат (дальше только текст).
    bot_start_showcase_every_minutes: int = 10
    # Превью после создания фильтра — не чаще раза в N минут на человека.
    bot_preview_every_minutes: int = 2
    # Повторное нажатие того же тарифа в течение N минут — та же ссылка оплаты,
    # а не новый pending-платёж и запрос в Finik. 0 = всегда новый.
    bot_payment_reuse_minutes: int = 15
    # Защита контента: sendMessage с protect_content=true убирает «Переслать»/
    # «Сохранить» и включает блокировку скриншотов там, где клиент это умеет
    # (Android). iOS/Desktop/Web скриншоты НЕ блокируют — гарантии нет, это
    # барьер, а не DRM. Whitelist — те, кому пересылка разрешена (свои id через
    # запятую); для них сообщения уходят без protect_content.
    bot_protect_content: bool = True
    bot_share_whitelist_ids: str = ""

    # --- Подписка / Finik (finik.kg, Web SDK) ---------------------------------
    # Пока finik_api_key/finik_account_id/public_base_url пусты — подписочная
    # логика спит: /subscribe отвечает «временно недоступно», доступ гейтится
    # только группой (как раньше).
    finik_api_key: str = ""
    finik_account_id: str = ""
    # Приватный RSA-ключ ФАЙЛОМ (монтируется в контейнер bot), а не значением в
    # .env: не утечёт в docker inspect/логи.
    finik_private_key_path: str = "/run/secrets/finik_private.pem"
    finik_env: str = "beta"  # beta | prod — выбирает хост и публичный ключ Finik
    # name_en: имя, которое плательщик видит на странице оплаты. Латиницей.
    finik_qr_name: str = "Car Analytics Bot"
    # Срок жизни ссылки на оплату (endDate у QR), секунды.
    finik_payment_lifetime_seconds: int = 3600
    # Публичный HTTPS-адрес (за Caddy), от которого строятся webhook/redirect URL.
    # Напр. https://pay.example.com (без хвостового /).
    public_base_url: str = ""
    # Username бота без @ — чтобы после оплаты возвращать юзера сразу в бота.
    bot_username: str = ""
    # Обкатка оплаты на проде: пока список НЕ пуст, платить может только тот, чей
    # telegram_id в нём есть — остальные получают «оплата скоро», платёж им даже
    # не заводится (иначе в payments копились бы pending, а воронка врала бы).
    # Пусто = оплата открыта всем (боевой режим).
    subscription_tester_ids: str = ""
    # Цена и срок живут не здесь, а в реестре планов (`app/services/plans.py`):
    # у плана есть ещё и скорость с текстами, а два источника правды о цене
    # дают расхождение вида «в кнопке 990, а списали 1990».
    #
    # Отставание «дешёвых» тарифов: пуш уходит, когда с квалифицирующего события
    # (`listing_status_history.observed_at`) прошло столько минут. Отсчёт от
    # события в НАШЕЙ базе, а не от даты публикации: иначе задержка зависела бы
    # от того, как быстро мы сами добрались до объявления, и первый цикл после
    # ночной паузы превратил бы «отставание» в мгновенную рассылку.
    # 0 = АВАРИЙНЫЙ ВЫКЛЮЧАТЕЛЬ: фильтрация не применяется вовсе, все платные
    # едут как полные (нужен без релиза, если отставание начнёт съедать пуши).
    delayed_tier_lag_minutes: int = 60
    # Насколько вперёд разрешено оплачивать доступ. Возвратов у нас нет (Finik —
    # разовые платежи, возврат только руками через их поддержку), а чем дальше
    # горизонт, тем вероятнее просьба вернуть деньги. Два месяца при месячном
    # максимальном плане = продлить заранее можно ровно один раз. 0 = без лимита.
    subscription_max_horizon_days: int = 60
    # За сколько дней до истечения слать напоминание о продлении.
    subscription_reminder_days_before: int = 1
    # Finik сообщает ТОЛЬКО об успешных оплатах, поэтому неоплаченные платежи
    # гасим сами: pending старше этого срока -> expired.
    payment_pending_ttl_hours: int = 6

    # --- Пожизненный доступ «Основатель» (ограниченный тираж) -----------------
    # Цены и этапы — в коде (`services/lifetime.py::STAGES`), как у тарифов:
    # здесь только выключатели и операционные параметры. Разбор —
    # `docs/payments/LIFETIME_SEATS.md`.
    # Главный выключатель продажи. false = кнопки нет, платёж не заводится;
    # уже купленные места работают всегда (доступ не зависит от флага).
    lifetime_sale_enabled: bool = False
    # Начало продажи по бишкекскому времени, ISO без зоны: "2026-12-04T10:00".
    # Пусто = сразу при включённом флаге. До начала кнопка показывает дату.
    lifetime_sale_starts_at: str = ""
    # Тираж. Менять только вверх: номера уже выданных мест не пересчитываются.
    lifetime_seats_total: int = 2000
    # Сколько держим место за тем, кто нажал «Оплатить» и ещё не заплатил.
    # Без резерва последние места продались бы с перебором: Finik подтверждает
    # оплату через минуты, а нажимают одновременно десятки людей.
    # Не меньше срока жизни ссылки Finik (FINIK_PAYMENT_LIFETIME_SECONDS=3600):
    # иначе человек оплатит по живой ссылке уже отданное место (перебор).
    lifetime_reservation_minutes: int = 60
    # Закрытая группа основателей (необязательно). Бот — админ группы с правом
    # приглашать; ссылка создаётся с «заявкой на вступление», бот одобряет
    # только владельцев места. Пусто = группы нет, остальное работает.
    lifetime_group_chat_id: str = ""
    lifetime_group_invite_link: str = ""

    # --- Админ-панель ---------------------------------------------------------
    # Публичный адрес панели, напр. https://admin.example.kg (без хвостового /).
    # Пусто = вход выключен целиком: /admin в боте молчит даже для админа. Это
    # выключатель по умолчанию — забытый на чужом стенде код ничего не открывает.
    admin_panel_url: str = ""
    # Срок жизни ссылки входа. Пять минут — компромисс: ссылка живёт в истории
    # чата вечно, но за это время её успевает открыть только тот, кто её и
    # запросил. Одноразовость (used_at) страхует отдельно.
    admin_login_token_ttl_minutes: int = 5
    # Сколько живёт открытая сессия. Сутки — многовато для доступа к боевой базе
    # с телефона, который могут забыть в такси; половина рабочего дня достаточна,
    # а повторный вход стоит одного сообщения боту.
    admin_session_ttl_hours: int = 12

    # --- Триал и рефералка ----------------------------------------------------
    # Бесплатный период по кнопке в /start — выдаётся один раз на telegram_id.
    # 0 = триал выключен (кнопки нет, доступ как раньше: группа ИЛИ подписка).
    trial_days: int = 3
    # «Пригласи N друзей — получи +M дней». Друг засчитывается только после того,
    # как активировал триал: иначе накрутка сводится к созданию пустых аккаунтов.
    referral_friends_per_bonus: int = 3
    referral_bonus_days: int = 7
    # Сколько бонусов максимум может получить ОДИН пригласивший. 1 = «+7 дней
    # один раз в жизни»: телеграм-ботов middleware отсекает (`user.is_bot`), но
    # мультиаккаунтинг живым человеком не ловится ничем, а без потолка 30
    # приглашённых = 70 бесплатных дней. 0 = без ограничения.
    referral_max_bonuses: int = 1

    scheduler_timezone: str = "Asia/Bishkek"
    # Сигнал «парсер молчит» (задача 44, `services/parser_alert.py`): нет новых
    # объявлений от источника столько минут внутри окна бота → сообщение в рабочий
    # чат (`ops_alert_chat_id`, вида -100…; пусто — админам is_superuser в личку).
    # 0 — выключено.
    parser_alert_silence_minutes: int = 60
    ops_alert_chat_id: str = ""
    bot_active_start_hour: int = 8  # fresh-циклы бота только в окне [start, end)
    bot_active_end_hour: int = 24  # 24 = до полуночи
    # Ежедневное напоминание «вы на паузе, включить?» — не раньше этого часа
    # (локальное время, по умолчанию обед), одно в день, пока человек сам не
    # нажмёт /play (решение владельца 31.10.2026).
    bot_pause_reminder_hour: int = 13
    full_scan_hour: int = 2  # полная сверка по выходным не раньше этого часа
    # Топливо у mashina (план 01.11.2026, п. Е): в ленте его нет, ставим по
    # спискам API «объявления типа X». Свежая разметка — после каждого обхода
    # mashina в боте, столько страниц по 100 на каждый из 5 типов (0 = выкл.).
    # Полная — worker раз в сутки ночью, с full_scan_hour до начала окна бота
    # (~550 запросов, ~20 мин); выключатель — MASHINA_FUEL_FULL_ENABLED=false.
    mashina_fuel_fresh_pages: int = 1
    # Дата обновления у продавца (задача 99, services/source_dates.py): после
    # fresh-обхода mashina — столько страниц «последние 100 по upped_at» по всем
    # маркам (fresh идёт по created_at и поднятые старые не видит). 0 — выключено.
    mashina_ups_fresh_pages: int = 1
    # Первый «ups» после старта бота или ночной паузы (перерыв дольше двух циклов
    # BOT_FRESH_INTERVAL_MINUTES): 100 поднятий ≈ 3 ч днём, за ночь их больше —
    # берём столько страниц, дальше снова mashina_ups_fresh_pages.
    mashina_ups_catchup_pages: int = 5
    mashina_fuel_full_enabled: bool = True
    # Привод mashina — разметка по спискам API, как топливо (services/drive_labeling.py).
    # 0 страниц — свежая разметка в боте выключена; полная идёт ночью вместе с топливом.
    mashina_drive_fresh_pages: int = 1
    mashina_drive_full_enabled: bool = True
    # Растаможка mashina — разметка по спискам API `is_customs_cleared` (services/customs_labeling.py).
    # 0 страниц — свежая разметка в боте выключена; полная идёт ночью вслед за приводом.
    mashina_customs_fresh_pages: int = 1
    mashina_customs_full_enabled: bool = True
    full_scan_brand_pause_seconds: int = 60
    full_scan_page_size: int = 100
    full_scan_max_pages: int = 100
    full_scan_max_items: int = 10000
    # Пересчёт daily_market_stats (только сегодня) каждый час в окне активности
    # бота [bot_active_start_hour, bot_active_end_hour): свежие данные приходят
    # лишь пока идёт fresh-парс, ночью пересчитывать нечего (см. worker.py).
    stats_rebuild_start_hour: int = 8
    stats_rebuild_interval_hours: int = 1
    # У lalafo нет full-scan → проданное авто висело бы is_active навсегда:
    # агрегаты строятся только по недавно виденным объявлениям, а «зависшие»
    # (last_seen_at старше stale_listing_days) деактивируются worker-ом раз в сутки.
    stats_max_last_seen_days: int = 30
    stale_listing_days: int = 30
    # Отсев выбросов цены по когорте «модель+год» при построении агрегатов: в
    # когортах ≥ outlier_min_cohort исключаем цены вне [median/K, median*K],
    # K = outlier_price_median_multiple. K=3 (было 4, решение 18.11.2026) сохраняет разброс по
    # комплектациям/пробегу, но режет мусор в десятки раз (Accord 2003 за $520k).
    # Когорты меньше порога не трогаем — там граница неосмысленна (полагаемся на
    # абсолютный предохранитель price_implausibly_high в нормализаторе).
    outlier_price_median_multiple: float = 3.0
    outlier_min_cohort: int = 5
    # Точечный валидатор lalafo: мы видим только новейшие 50 на марку, поэтому
    # живое объявление со временем уходит из ленты навсегда. Карточка отвечает
    # 200 живым (продлеваем last_seen_at) и 410 Gone удалённым (деактивация
    # раньше 30-дневного фолбэка); 200 с мёртвым status_id (8, 3) — тоже
    # деактивация. Раз в сутки, не больше max_per_run карточек, от самых давних.
    # Потолок ОБЯЗАН превышать суточный поток объявлений, доживающих до
    # 30-дневного порога (на проде 09.2026 ~2100/сутки при 24 марках): фолбэк
    # гасит только то, что валидатор уже пытался проверить, остальное копится
    # активным (worker пишет warning). 500 было мало: ~1600/сутки уходили
    # вслепую, треть — живые. 3000 карточек ≈ 80 мин через прокси, ~25 МБ трафика.
    lalafo_validate_after_days: int = 3
    lalafo_validate_max_per_run: int = 3000

    @model_validator(mode="before")
    @classmethod
    def _empty_env_is_unset(cls, data: Any) -> Any:
        """Пустая переменная (`LEGACY_REFS_UNTIL=`) у нестроковых полей = не задана.

        pydantic не превращает '' в None/дату/число и роняет `get_settings()` — а в
        `.env.example` такие строки стоят пустыми. Optional-поле получает None,
        остальные (int/float/bool/date) — значение по умолчанию. Строки не трогаем:
        пустая строка у них — законное значение («выключено»)."""
        if not isinstance(data, dict):
            return data
        cleaned = dict(data)
        for name, value in data.items():
            if not (isinstance(value, str) and value.strip() == ""):
                continue
            field = cls.model_fields.get(name) or cls.model_fields.get(str(name).lower())
            if field is None or field.annotation is str:
                continue
            del cleaned[name]
        return cleaned

    @model_validator(mode="after")
    def _require_listing_token_key_in_production(self) -> "Settings":
        """Без ключа токены объявлений считаются ключом разработки из открытого кода —
        любой расшифрует токен в id и переберёт базу. На боевом окружении падаем на
        старте (все сервисы читают настройки при запуске), а не молча."""
        key = self.listing_token_key.strip()
        if self.is_production and len(key) < LISTING_TOKEN_KEY_MIN_LENGTH:
            raise ValueError(
                "LISTING_TOKEN_KEY пуст или короче "
                f"{LISTING_TOKEN_KEY_MIN_LENGTH} символов на боевом окружении "
                "(SITE_URL/PUBLIC_BASE_URL/ADMIN_PANEL_URL — https не localhost). "
                "Сгенерировать: openssl rand -base64 32; после запуска НЕ МЕНЯТЬ."
            )
        return self

    @property
    def is_production(self) -> bool:
        """Боевое окружение: хотя бы один публичный адрес — https и не localhost.
        Локально (пусто, http://localhost) и в тестах — нет."""
        return any(_is_public_https(url) for url in (self.site_url, self.public_base_url, self.admin_panel_url))

    @model_validator(mode="after")
    def _warn_if_lag_eats_the_lookback_window(self) -> "Settings":
        """Отставание обязано быть заметно меньше окна кандидатов на пуш.

        Окно `bot_new_lookback_minutes` — единственный шанс объявления попасть в
        рассылку: дозревшее позже уже выпало из выборки. При lag > lookback/2 у
        отстающего почти не остаётся циклов (а часть пушей ещё и откладывает
        потолок на цикл), и он перестаёт получать что-либо — без единой ошибки
        в логах. Поэтому ругаемся на старте, а не выясняем это по жалобам.
        """
        if 0 < self.bot_new_lookback_minutes < self.delayed_tier_lag_minutes * 2:
            logger.warning(
                "DELAYED_TIER_LAG_MINUTES=%s слишком велико при "
                "BOT_NEW_LOOKBACK_MINUTES=%s: отстающие тарифы будут терять "
                "уведомления (нужно lag <= lookback/2)",
                self.delayed_tier_lag_minutes,
                self.bot_new_lookback_minutes,
            )
        return self

    @property
    def allowed_brand_list(self) -> list[str]:
        return [item.strip() for item in self.allowed_brands.split(",") if item.strip()]

    @property
    def cors_allow_origins(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def share_whitelist_id_set(self) -> frozenset[int]:
        """Telegram-id, которым пересылка разрешена; нечисловой мусор игнорируем."""
        ids: set[int] = set()
        for item in self.bot_share_whitelist_ids.split(","):
            item = item.strip()
            if not item:
                continue
            try:
                ids.add(int(item))
            except ValueError:
                logger.warning("BOT_SHARE_WHITELIST_IDS: не число, пропущено: %r", item)
        return frozenset(ids)

    def protect_content_for(self, chat_id: object) -> bool:
        """Нужна ли защита контента для чата: да, если включена и чат не в whitelist."""
        if not self.bot_protect_content:
            return False
        try:
            numeric_id = int(chat_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            # chat_id вида "@channel": по id в whitelist не попадает — защищаем.
            return True
        return numeric_id not in self.share_whitelist_id_set

    @property
    def subscription_enabled(self) -> bool:
        """Подписка активна, только когда заданы креды Finik и публичный URL.

        Приватный ключ здесь намеренно НЕ проверяется: он нужен лишь боту, а
        `api` (webhook) обходится публичным ключом Finik.
        """
        return bool(self.finik_api_key and self.finik_account_id and self.public_base_url)

    @property
    def subscription_tester_id_set(self) -> frozenset[int]:
        """Telegram-id тестировщиков оплаты; нечисловой мусор игнорируем."""
        ids: set[int] = set()
        for item in self.subscription_tester_ids.split(","):
            item = item.strip()
            if not item:
                continue
            try:
                ids.add(int(item))
            except ValueError:
                logger.warning("SUBSCRIPTION_TESTER_IDS: не число, пропущено: %r", item)
        return frozenset(ids)

    @property
    def subscription_testing(self) -> bool:
        """Режим обкатки: оплата включена, но доступна не всем."""
        return self.subscription_enabled and bool(self.subscription_tester_id_set)

    def subscription_allowed_for(self, telegram_id: int) -> bool:
        """Может ли этот пользователь начать оплату прямо сейчас."""
        if not self.subscription_enabled:
            return False
        testers = self.subscription_tester_id_set
        return not testers or telegram_id in testers

    @property
    def admin_panel_enabled(self) -> bool:
        """Панель включена, только когда известен её публичный адрес."""
        return bool(self.admin_panel_url)

    def site_login_url(self, token: str) -> str:
        return f"{self.site_url.rstrip('/')}/login?t={token}"

    def admin_login_url(self, token: str) -> str:
        return f"{self.admin_panel_url.rstrip('/')}/login?t={token}"

    @property
    def trial_enabled(self) -> bool:
        """Триал выдаём, только если он вообще что-то даёт по сроку."""
        return self.trial_days > 0

    @property
    def referral_enabled(self) -> bool:
        """Рефералка работает поверх триала: друг засчитывается по его активации."""
        return self.trial_enabled and self.referral_bonus_days > 0 and self.referral_friends_per_bonus > 0

    @property
    def finik_base_url(self) -> str:
        if self.finik_env == "prod":
            return "https://api.acquiring.averspay.kg"
        return "https://beta.api.acquiring.averspay.kg"

    @property
    def finik_webhook_url(self) -> str:
        return f"{self.public_base_url.rstrip('/')}/api/v1/payments/finik"

    @property
    def finik_redirect_url(self) -> str:
        """Куда Finik вернёт юзера после оплаты: лучше сразу в бота."""
        if self.bot_username:
            return f"https://t.me/{self.bot_username.lstrip('@')}"
        return f"{self.public_base_url.rstrip('/')}/api/v1/payments/success"


@lru_cache
def get_settings() -> Settings:
    return Settings()
