# Матрица доступа (задача 94, 27.11.2026)

Одна таблица «возможность × роль → разрешено / лимит» — `app/services/access_matrix.py`.
Из неё берут правила и гейты бэка (`api/roles.py::require_capability`, `access_matrix.can/limit_of`),
и сайт/приложение (поле `capabilities` в `GET /api/v1/auth/me`).

## Таблица

| Ключ | Что | guest | user | subscriber | admin |
|---|---|---|---|---|---|
| `feed` | Лента, «Лучшее», каталог | ✅ | ✅ | ✅ | ✅ |
| `listing.market` | Оценка рынка в карточке и на странице авто | ✅ | ✅ | ✅ | ✅ |
| `estimate` | «Оценить авто»: цена и диапазон | ✅ | ✅ | ✅ | ✅ |
| `favorites` | Избранное в аккаунте (`/me/favorites`, задача 88) | браузер, 50 | ✅ 200 | ✅ 1000 | ✅ 1000 |
| `push_filters.view` | Мои фильтры: просмотр и удаление | — | ✅ | ✅ | ✅ |
| `push_filters.preview` | Превью фильтра «за 7 дней» | — | ✅ 30/день¹ | ✅ | ✅ |
| `push_filters.edit` | Создание и правка фильтров | — | — | ✅ 5 всего² | ✅ 5² |
| `push_filters.preview_samples` | Машины в превью фильтра | — | — | ✅ | ✅ |
| `listing.price_history` | График истории цены | — | — | ✅ | ✅ |
| `estimate.levels` | Уровни точности оценки 1–2 | — | — | ✅ | ✅ |
| `deal_calculator` | Калькулятор сделки | — | — | ✅ | ✅ |
| `analytics` | `market/*`, `dashboard/*`, `estimate`, `price-trend` | — | — | ✅ | ✅ |
| `estimate.levels_removed` | Уровень оценки 3 (со снятыми) | — | — | — | ✅ |
| `admin` | Раздел администратора | — | — | — | ✅ |

¹ `SITE_FILTER_PREVIEW_FREE_PER_DAY`. ² `BOT_MAX_FILTERS_PER_USER` (общий с ботом; применяется только на создание).

`admin/*` API по-прежнему гейтит `api/admin/deps.py::current_admin` (там ещё старая кука панели);
строка `admin` в матрице — для фронта.

## Контракт `/auth/me`

```json
"capabilities": {
  "analytics":            {"allowed": false, "need": "subscriber", "limit": null, "period": null},
  "push_filters.preview": {"allowed": true,  "need": null,         "limit": 30,   "period": "day"}
}
```

- `need` — какая роль откроет: `user` → «Войти», `subscriber` → «Оформить подписку», `admin` → скрыть.
- `limit: null` — без ограничения. `period`: `day` — в сутки, `total` — всего.
- Ключи только добавляются; удаление/переименование — с переходным периодом (приложение в сторах обновляется не сразу).
  Незнакомый ключ клиент считает закрытым.

## Как добавить возможность

1. Строка в `_CAPABILITIES` (`minimum`, при лимите — функция из настроек и `period`).
2. Гейт ручки: `Depends(require_capability("<ключ>"))` на роутере или ручке; внутри — `can()` / `limit_of()`.
3. Строка в таблицу выше; на фронте — `useCapability('<ключ>')`.
4. Тест `tests/test_access_matrix.py::test_ranks_are_monotonic` сам проверит, что старшая роль не получила меньше младшей.

Впереди: лимиты избранного (88), лимиты просмотров (93) — новыми строками сюда.
