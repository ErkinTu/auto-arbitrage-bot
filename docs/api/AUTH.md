# Вход в аккаунт: Telegram и почта, сайт и приложение (задача 87, 03.12.2026)

Ветка `feature/email-otp` (от `release/2026-12-01`), дальше цепочкой
`feature/account-favorites` → `feature/listing-tokens` → `feature/dedup-groups` →
`feature/feed-multi-model` (там же правки по ревью 03.12.2026); на проде нет. Код —
`services/site_auth.py` (сессии, токены, роли), `services/accounts.py` (аккаунт и
способы входа), `services/email_login.py` (коды), `services/mailer.py` (письма),
`api/auth.py` (ручки).

## 1. Модель

- **Аккаунт** — строка `bot_users`. **Способы входа**: Telegram (`bot_users.telegram_id`)
  и почта (`user_identities`, kind=`email`). Вход любым способом открывает тот же аккаунт.
- Регистрации нет: первый вход по почте заводит аккаунт без Telegram
  (`telegram_id = NULL`, `is_active = false` — «чата нет», бот и worker такому не
  пишут; доступа нет). Фильтры уведомлений такому — `409 telegram_required`.
- **Привязка** — только из вошедшего аккаунта и с подтверждением:
  - почта → код из письма на эту почту (`POST /email/start` + `/email/verify` с `purpose: link`);
  - Telegram → «Подключить Telegram» на сайте (`POST /tg/start` с `link: true`) → бот
    показывает **не текст входа**, а «🔗 Привязать почту i***@… к вашему Telegram? После
    этого по этой почте можно будет входить в ваш аккаунт…» с предупреждением «если
    привязку начинали не вы — не нажимайте» → человек выбирает код с экрана сайта →
    опрос `POST /tg/poll` сливает аккаунт с сайта в Telegram-аккаунт.
  - Telegram админа (`is_superuser`) не привязывается: бот отказывает, опрос — `409 admin_link_forbidden`.
- **Слияние** — автоматически только «пустого» аккаунта (без Telegram, оплат, триала,
  фильтров) в полноценный: переносятся способы входа, личные данные
  (`accounts.MERGE_HOOKS`) и журнал. Два полноценных не сливаются никогда → `409`.
- **Одна почта на аккаунт** — ограничение базы `uq_user_identity_user_kind` (`user_id`,
  `kind`). Привязка Telegram, у которого уже есть своя почта, к аккаунту с почтой —
  `409 email_already_linked` («К этому Telegram уже привязана почта i***@…, сначала
  отвяжите её в профиле»), а не замена. Привязка почты к аккаунту, где почта уже есть, —
  замена (прежняя удаляется до слияния).
- **Аккаунт без Telegram никогда не `is_active`**: оплата, бонус, триал, «Основатель»
  ставят `is_active=true` только при `telegram_id IS NOT NULL`.

## 2. Сессии и токены

Одна таблица `site_sessions`, одна функция `open_site_session` для всех способов входа.
Токены непрозрачные (не JWT), в базе sha256 — отзыв мгновенный. Refresh приложения —
`<id сессии>.<секрет>` (строку хранить целиком, разбирать не нужно).

| | Сайт (`client: "web"`) | Приложение (`client: "app"`) |
|---|---|---|
| Как передаётся | httpOnly-cookie `sk_session` (Secure, SameSite=Lax) | `Authorization: Bearer <access_token>` |
| Срок | 15 дней **с последнего визита** (`SITE_SESSION_TTL_DAYS`) | access 15 мин (`SITE_APP_ACCESS_TTL_MINUTES`), refresh 15 дней без использования (`SITE_APP_REFRESH_TTL_DAYS`) |
| Продление | `/auth/me` переставляет cookie | `POST /auth/refresh` — новая пара, старый refresh гаснет |
| Устройств | `SITE_MAX_SESSIONS` = 2 | `SITE_APP_MAX_SESSIONS` = 2 — отдельно от браузеров |

Почему у сайта нет пары access/refresh: cookie недоступна JavaScript (XSS её не
украдёт), а сервер проверяет сессию на каждом запросе — короткий access нужен только
JWT, которые сервер по базе не проверяет.

**Ротация refresh («семейство токенов», `site_auth.refresh_app_tokens`).** У сессии —
текущий секрет refresh, прошлый и отметка `token_used_at`: «текущее поколение уже
использовано» = был запрос с новым access (первый успешный Bearer) или refresh по новому
refresh. Таймера нет.

| Предъявлен | Что происходит |
|---|---|
| текущий refresh | новая пара; ротация условным UPDATE (`WHERE token_hash = текущий`) — из двух одновременных запросов второй получит `401 refresh_rotated`, сессия жива |
| прошлый refresh, новыми токенами ещё не пользовались | ответ ротации потерялся — ещё одна новая пара (прошлый остаётся прошлым), выданная до этого пара больше не действует |
| прошлый refresh, новые токены уже в ходу | его копия у кого-то ещё — сессия закрыта, `401 refresh_reused` |
| незнакомый секрет живой сессии | то же — `401 refresh_reused` |
| старый формат (без точки), мусор | `401 invalid_token` (вход заново) |

Приложению: обновлять токен одним запросом за раз и хранить **последнюю полученную**
пару; на `refresh_rotated` — взять токены из параллельного ответа, на остальные 401 — экран входа.

**Админ.** Сессия как у всех, но права админа — `SITE_ADMIN_FRESH_HOURS` = 12 ч от
входа. Дальше роль — как у обычного аккаунта (подписчик/пользователь),
`/auth/me` → `reauth_required: true`; админке показать «Войдите заново».
Раньше вся сессия админа жила 1 ч и потом он становился гостем.

## 3. Ручки (`/api/v1/auth`)

Ответ любого входа — `AuthResult`: поля `SiteMe` (`role`, `user`, `access`,
`capabilities`, `session_expires_at`, `reauth_required`) + `tokens` (только app) + `is_new`.
`user`: `id`, `telegram_id` (null у аккаунта по почте), `username`, `first_name`,
`email`, `methods` (`["telegram", "email"]`).

Ошибки — `{"detail": {"code": "...", "message": "текст для человека", ...}}`.

| Ручка | Что | Ошибки |
|---|---|---|
| `POST /email/start` `{email, purpose: login\|link}` | Письмо: код 6 цифр + ссылка «Войти». **202** `{sent, email: "i***@gmail.com", expires_at, resend_after: 60, code_length: 6}` — одинаково для любого адреса | 422 `invalid_email`; 429 `too_many_requests` + `retry_after` и заголовок `Retry-After`; 401 `login_required` (link без входа); 503 `email_disabled` |
| `POST /email/verify` `{email, code, purpose, client}` | login → сессия; link → почта привязана к текущему аккаунту. Код проверяется против всех действующих кодов адреса (до 3) | 422 `invalid_email`; 400 `invalid_code` + `attempts_left`; 400 `code_expired`, `too_many_attempts` → запросить новый; 401 `login_required` (link без входа); 409 `account_conflict`; 429 `too_many_requests` |
| `POST /email/link` `{token, client}` | Вход по ссылке из письма — действует, пока жив код этого письма. Страница сайта `/login/email?t=…` зовёт её **по кнопке**, не при открытии (почтовые сканеры открывают ссылки) | 400 `code_expired`; 429 |
| `DELETE /email` | Отвязать почту | 409 `last_method` |
| `POST /tg/start` `{client, link}` | Вход кнопкой Telegram; `link: true` — подключить Telegram к вошедшему аккаунту | 401 при link без входа |
| `POST /tg/poll` `{poll_token}` | `confirmed` → сессия (cookie или `tokens`) | 409 `telegram_already_linked`, `account_conflict`, `email_already_linked` (у Telegram своя почта), `admin_link_forbidden` (Telegram админа) |
| `POST /exchange` `{token, client}` | Ссылка `/login` из бота | 401 |
| `POST /refresh` `{refresh_token}` | Новая пара токенов приложения (§ 2, «семейство токенов») | 401 `refresh_rotated` (параллельный запрос), `refresh_reused` (сессия закрыта), `session_expired`, `invalid_token` (в т. ч. старый формат без точки) |
| `GET /me` | Кто я (гость — 200 `role: guest`) | Bearer не принят — **401** `token_expired` (обновить) / иное (вход) |
| `GET /sessions`, `DELETE /sessions/{id}`, `POST /sessions/logout-others` | Устройства (`client`, `method`) | |
| `POST /logout` `{refresh_token?}` | Сайт — по cookie; приложение — по Bearer (даже истёкшему) или refresh | |

## 4. Лимиты почты

| Что | Значение | Где |
|---|---|---|
| Код | 6 цифр, 10 мин | `EMAIL_CODE_TTL_MINUTES` |
| Действующих кодов на адрес | 3 последних неиспользованных: новое письмо не гасит прежние (письма приходят с задержкой); вход любым гасит все коды адреса (у link — адреса и аккаунта) | `EMAIL_ACTIVE_CODES` |
| Попыток | 5 неверных на «окно» — набор действующих кодов адреса, не на каждый код; исчерпали — гаснут все | `EMAIL_CODE_MAX_ATTEMPTS` |
| Повтор письма на адрес | не раньше 60 с | `EMAIL_RESEND_SECONDS` |
| Писем на пару (адрес, IP) | 5 в сутки | `EMAIL_PAIR_SENDS_PER_DAY` |
| Писем на адрес всего | 30 в сутки | `EMAIL_SENDS_PER_DAY` |
| Писем с IP | 10 в час, 30 в сутки | `EMAIL_IP_SENDS_PER_*` |
| Быстрый барьер в памяти | start 3/мин (всплеск 6), verify 10/мин (20) на IP | `api/auth.py` |

У `purpose=link` все счётчики (пауза, пара, адрес, IP) — **отдельные** от login.
Лимиты считаются по таблице `auth_codes` в базе — переживают рестарт и общие для
нескольких воркеров. Почему пара (адрес, IP): чужие запросы на ваш адрес с другого IP
не съедают ваш лимит; потолок 30 на адрес держит частоту писем одному человеку.

**Окно попыток.** Счётчик — на самом новом действующем коде; попытка засчитывается ДО
сравнения условным `UPDATE … SET attempts = attempts + 1 WHERE id = … AND consumed_at IS
NULL AND attempts < 5` — параллельные запросы не дадут шестой догадки (`too_many_attempts`).
Новый код открывает новое окно (снова 5 попыток); если в прошлом окне уже были неверные
попытки, прежние коды при этом гаснут. Итог: на каждый выданный код — не больше ~5
проверенных вариантов, а чужие неверные попытки не запирают владельца — новый код
снова пускает. Перебор: ≤ 30 кодов в сутки на адрес × ~5 вариантов из 10⁶.

**Хэши.** В базе HMAC-SHA256 кода (`code:<почта>:<код>`) и IP (`ip:<адрес>`) с ключом,
выведенным из `LISTING_TOKEN_KEY` с меткой `auth-code-v1` (отдельного секрета в env
нет; без секрета перебрать 10⁶ кодов по базе — секунды), и sha256 ссылки (32 случайных
байта). Смена `LISTING_TOKEN_KEY` или метки гасит действующие коды и обнуляет счётчики IP.
Отправка — фоном: время ответа не выдаёт, есть ли аккаунт. Адрес нормализуется: обрезка
пробелов, Unicode NFC, домен в punycode (IDNA), нижний регистр; в локальной части
запрещены пробелы и `,;<>"()[]\`. SMTP получает получателя явно (`to_addrs`).

## 5. Почта: что нужно для включения

SMTP нужен. Любой провайдер со SMTP — меняются только переменные:

```env
MAIL_BACKEND=smtp            # console — письмо в лог (только разработка!)
MAIL_FROM=SKUPKA <no-reply@домен>
SMTP_HOST=email-smtp.eu-central-1.amazonaws.com   # пример: Amazon SES
SMTP_PORT=587
SMTP_USERNAME=...
SMTP_PASSWORD=...
SMTP_STARTTLS=true
```

Обязательно: постоянный домен (задача 76) и записи SPF, DKIM, DMARC — иначе письма
уйдут в спам. Amazon SES: подтвердить домен, выйти из sandbox (заявка). Пустой
`MAIL_BACKEND` — вход по почте выключен (503), остальное работает как раньше.

## 6. Избранное аккаунта (задача 88, ветка `feature/account-favorites` от `feature/email-otp`, на проде нет)

Гость — localStorage браузера (до 50), сервер не участвует (`/public/listings?ids=`).
Вошёл — сервер, общий для сайта и приложения: `services/favorites.py`, `api/me_favorites.py`,
таблица `user_favorites` (+ цена в момент добавления). Лимит — матрица доступа `favorites`:
user 200, subscriber/admin 1000 (`SITE_FAVORITES_*_LIMIT`).

| Ручка (`/api/v1/me/favorites`) | Что |
|---|---|
| `GET` | `{items: [{listing, added_at, price_usd_at_add}], count, limit}` — в продаже сверху, снятые в конце |
| `GET /ids` | `{ids, count, limit}` — для сердечек (лёгкий) |
| `PUT /{id}` | добавить (только токен объявления): 201 `added: true`, повтор 200 `added: false`; 409 `limit_reached`; 404 |
| `DELETE /{id}` | убрать (идемпотентно) |
| `POST /import` `{ids: [...]}` | перенос localStorage при входе: `added`, `already`, `skipped_limit`, `unknown` + итоговые `ids`; повторы в запросе не считаются `unknown` |

Гонки: вставка — `INSERT … ON CONFLICT DO NOTHING` (двойной тап и повтор — не 500),
проверка лимита и вставка — под `pg_advisory_xact_lock(88, user_id)`: параллельные
добавления не превысят лимит.

Сайт: после входа — `import` локального списка, дальше сердечки по `/ids`, localStorage
— кэш; при выходе — очистить локальный список. Слияние аккаунтов переносит избранное.
«Подешевело: было → стало» (поле `last_notified_price_usd` готово) — после решения
владельца, кому слать (вопрос №3 разбора 27).

## 7. Что не сделано (следующие шаги)

- Фронт: экраны входа по почте, `/login/email`, способы входа в профиле (задача 87, фронт).
- Капча (Cloudflare Turnstile) при подозрительной частоте — когда появятся реальные атаки.
- Триал/оплата и уведомления для аккаунта без Telegram (§ 7 разбора 27) — решение владельца.
- Приложение: биометрия поверх refresh (задача 116).
