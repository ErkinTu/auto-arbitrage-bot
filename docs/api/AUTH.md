# Вход в аккаунт: Telegram и почта, сайт и приложение (задача 87, 03.12.2026)

Ветка `feature/email-otp` (от `release/2026-12-01`), на проде нет. Код —
`services/site_auth.py` (сессии, токены, роли), `services/accounts.py` (аккаунт и
способы входа), `services/email_login.py` (коды), `services/mailer.py` (письма),
`api/auth.py` (ручки).

## 1. Модель

- **Аккаунт** — строка `bot_users`. **Способы входа**: Telegram (`bot_users.telegram_id`)
  и почта (`user_identities`, kind=`email`). Вход любым способом открывает тот же аккаунт.
- Регистрации нет: первый вход по почте заводит аккаунт без Telegram
  (`telegram_id = NULL`, `is_active = false` — «чата нет», бот и worker такому не
  пишут; доступа нет). Фильтры уведомлений такому — `409 telegram_required`.
- **Привязка** — только из вошедшего аккаунта и с подтверждением (код из письма /
  код в боте). **Слияние** — автоматически только «пустого» аккаунта (без Telegram,
  оплат, триала, фильтров) в полноценный: переносятся способы входа, личные данные
  (`accounts.MERGE_HOOKS`) и журнал. Два полноценных не сливаются никогда → `409`.

## 2. Сессии и токены

Одна таблица `site_sessions`, одна функция `open_site_session` для всех способов входа.
Токены непрозрачные (не JWT), в базе sha256 — отзыв мгновенный.

| | Сайт (`client: "web"`) | Приложение (`client: "app"`) |
|---|---|---|
| Как передаётся | httpOnly-cookie `sk_session` (Secure, SameSite=Lax) | `Authorization: Bearer <access_token>` |
| Срок | 15 дней **с последнего визита** (`SITE_SESSION_TTL_DAYS`) | access 15 мин (`SITE_APP_ACCESS_TTL_MINUTES`), refresh 15 дней без использования (`SITE_APP_REFRESH_TTL_DAYS`) |
| Продление | `/auth/me` переставляет cookie | `POST /auth/refresh` — новая пара, старый refresh гаснет |
| Устройств | `SITE_MAX_SESSIONS` = 2 | `SITE_APP_MAX_SESSIONS` = 2 — отдельно от браузеров |

Почему у сайта нет пары access/refresh: cookie недоступна JavaScript (XSS её не
украдёт), а сервер проверяет сессию на каждом запросе — короткий access нужен только
JWT, которые сервер по базе не проверяет.

**Ротация refresh.** Предъявлен погашенный refresh: в первые 30 с после ротации —
гонка двух запросов приложения (`401 refresh_rotated`, сессия жива: возьмите токены из
параллельного ответа); позже — его сохранил кто-то чужой: сессия закрывается целиком
(`401 refresh_reused`). Приложению: обновлять токен одним запросом за раз.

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
| `POST /email/verify` `{email, code, purpose, client}` | login → сессия; link → почта привязана к текущему аккаунту | 400 `invalid_code` + `attempts_left`; 400 `code_expired`, `too_many_attempts` → запросить новый; 409 `account_conflict` |
| `POST /email/link` `{token, client}` | Вход по ссылке из письма. Страница сайта `/login/email?t=…` зовёт её **по кнопке**, не при открытии (почтовые сканеры открывают ссылки) | 400 `code_expired` |
| `DELETE /email` | Отвязать почту | 409 `last_method` |
| `POST /tg/start` `{client, link}` | Вход кнопкой Telegram; `link: true` — подключить Telegram к вошедшему аккаунту | 401 при link без входа |
| `POST /tg/poll` `{poll_token}` | `confirmed` → сессия (cookie или `tokens`) | 409 `telegram_already_linked`, `account_conflict` |
| `POST /exchange` `{token, client}` | Ссылка `/login` из бота | 401 |
| `POST /refresh` `{refresh_token}` | Новая пара токенов приложения | 401 `refresh_rotated`, `refresh_reused`, `session_expired`, `invalid_token` |
| `GET /me` | Кто я (гость — 200 `role: guest`) | Bearer не принят — **401** `token_expired` (обновить) / иное (вход) |
| `GET /sessions`, `DELETE /sessions/{id}`, `POST /sessions/logout-others` | Устройства (`client`, `method`) | |
| `POST /logout` `{refresh_token?}` | Сайт — по cookie; приложение — по Bearer (даже истёкшему) или refresh | |

## 4. Лимиты почты

| Что | Значение | Где |
|---|---|---|
| Код | 6 цифр, 10 мин, 5 попыток, новое письмо гасит прежний код | `EMAIL_CODE_*` |
| Повтор письма на адрес | не раньше 60 с | `EMAIL_RESEND_SECONDS` |
| Писем на адрес | 5 в час, 10 в сутки | `EMAIL_SENDS_PER_*` |
| Писем с IP | 10 в час, 30 в сутки | `EMAIL_IP_SENDS_PER_*` |
| Быстрый барьер в памяти | start 3/мин (всплеск 6), verify 10/мин (20) на IP | `api/auth.py` |

Лимиты на адрес и IP считаются по таблице `auth_codes` в базе — переживают рестарт и
общие для нескольких воркеров. Перебор кода: ≤ 25 попыток в час на адрес из 10⁶.
В базе только sha256 кода, ссылки и IP. Отправка — фоном: время ответа не выдаёт,
есть ли аккаунт.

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

## 6. Избранное аккаунта (задача 88, ветка `feature/account-favorites`)

Гость — localStorage браузера (до 50), сервер не участвует (`/public/listings?ids=`).
Вошёл — сервер, общий для сайта и приложения: `services/favorites.py`, `api/me_favorites.py`,
таблица `user_favorites` (+ цена в момент добавления). Лимит — матрица доступа `favorites`:
user 200, subscriber/admin 1000 (`SITE_FAVORITES_*_LIMIT`).

| Ручка (`/api/v1/me/favorites`) | Что |
|---|---|
| `GET` | `{items: [{listing, added_at, price_usd_at_add}], count, limit}` — в продаже сверху, снятые в конце |
| `GET /ids` | `{ids, count, limit}` — для сердечек (лёгкий) |
| `PUT /{id}` | добавить: 201 `added: true`, повтор 200 `added: false`; 409 `limit_reached`; 404 |
| `DELETE /{id}` | убрать (идемпотентно) |
| `POST /import` `{ids: [...]}` | перенос localStorage при входе: `added`, `already`, `skipped_limit`, `unknown` + итоговые `ids` |

Сайт: после входа — `import` локального списка, дальше сердечки по `/ids`, localStorage
— кэш; при выходе — очистить локальный список. Слияние аккаунтов переносит избранное.
«Подешевело: было → стало» (поле `last_notified_price_usd` готово) — после решения
владельца, кому слать (вопрос №3 разбора 27).

## 7. Что не сделано (следующие шаги)

- Фронт: экраны входа по почте, `/login/email`, способы входа в профиле (задача 87, фронт).
- Капча (Cloudflare Turnstile) при подозрительной частоте — когда появятся реальные атаки.
- Триал/оплата и уведомления для аккаунта без Telegram (§ 7 разбора 27) — решение владельца.
- Приложение: биометрия поверх refresh (задача 116).
