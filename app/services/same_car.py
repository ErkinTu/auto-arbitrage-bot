"""Метка «Вероятно, та же машина» (план 18.11 № 20, DU-1 на хэшах фото).

Решение владельца 19.11.2026: на сайте только «вероятно» (точность ≥ 95 %),
ничего не скрываем. Замер (`docs/data/DUPLICATES_MEASURE_2026-11-19.md`) показал,
что такую точность даёт только совпадение снимка; телефон, описание и пробег
без фото — 13–64 %, поэтому в метку не идут (очередь «возможно» — админка, DU-7).

Правило пары:
- та же марка, модель и год; топливо не противоречит (NULL — не конфликт);
- какой-то из первых кадров совпал: расстояние dHash ≤ `SAME_CAR_MAX_DISTANCE`;
- пробег не противоречит: оба известны → разница ≤ max(5000 км, 10 %);
- кадр не «общий»: точный хэш, встреченный у > `GENERIC_FRAME_LISTINGS`
  объявлений (баннер салона, фото из каталога), не считается;
- у объявления не больше `MAX_MATCHES` совпадений: больше — это склад/шаблон
  дилера, а не перевыставленная машина; такие пары отбрасываются целиком.

Берём активные и снятые за последние `WINDOW_DAYS` дней: «выставлялась раньше
за $X» — главное, что метка даёт. Новые (< 1000 км) не хэшируются вовсе.
Пересчёт целиком (несколько тысяч пар) — раз в `SAME_CAR_REBUILD_MINUTES`.

**Группы (задача 98, решение владельца 23.11/25.11 — копии скрывать; доработка по ревью
03.12):** связные пары (в т. ч. через снятую копию) — одна машина: `listings.car_group_id`
(= наименьший id группы, ключ) и `car_group_rank` (0 — лучшая копия: в продаже, с
правдоподобной ценой, годная для аналитики, не выброс, уже видна в ленте; затем больше
данных — `data_score`, свежее, id). Скрытие — «лучшая среди подходящих» (`one_per_car`):
копия видна, если в её группе нет копии с меньшим рангом, ПРОХОДЯЩЕЙ ТЕ ЖЕ УСЛОВИЯ
(лента + фильтр запроса, выборка статистики…). Так машина не пропадает ни под фильтром,
под который подошла только копия (source=lalafo, цена, город), ни когда лучшую копию сняли
или её цену пометили выбросом. Копии открываются по ссылке, на странице авто — блок
«та же машина» со всей группой. Ничего не удаляем.

Склейка осторожная: группа больше `MAX_GROUP_SIZE` — не скрываем никого (цепочка
A~B~C~D~E скорее склад/шаблон, чем одна машина; пары для «та же машина» остаются); два
АКТИВНЫХ объявления одного источника с разными телефонами (оба хэша известны) — не пара:
один продавец не держит одну машину дважды с разных номеров на одном сайте.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import combinations

from sqlalchemy import delete, exists, func, insert, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.core.config import get_settings
from app.models.entities import Listing, ListingPhotoHash, ListingSameCar
from app.services.normalizer import MAX_PLAUSIBLE_PRICE_USD, MIN_PLAUSIBLE_PRICE_USD
from app.services.photo_hashes import distance, is_informative

logger = logging.getLogger(__name__)

WINDOW_DAYS = 90
GENERIC_FRAME_LISTINGS = 5
MAX_MATCHES = 5
# Группа больше — не скрываем (car_group_id NULL у всех её членов), см. docstring.
MAX_GROUP_SIZE = 4
MILEAGE_ABS_KM = 5000
MILEAGE_REL = 0.10


@dataclass(frozen=True)
class Item:
    id: int
    block: tuple[int, int, int]
    fuel: str | None
    km: int | None
    hashes: tuple[int, ...]
    # Для правила «разные телефоны одного источника» (необязательные — старые вызовы).
    source_id: int | None = None
    active: bool = False
    phone: str | None = None


def _fuel_ok(a: str | None, b: str | None) -> bool:
    return a is None or b is None or a == b


def _km_ok(a: int | None, b: int | None) -> bool:
    if a is None or b is None:
        return True
    return abs(a - b) <= max(MILEAGE_ABS_KM, MILEAGE_REL * max(a, b))


def _phones_conflict(a: Item, b: Item) -> bool:
    """Два активных объявления одного источника с разными известными номерами — разные
    продавцы, не одна машина (один снимок из каталога/салона у двух частников)."""
    return (
        a.active and b.active and a.source_id is not None and a.source_id == b.source_id
        and a.phone is not None and b.phone is not None and a.phone != b.phone
    )


def match_pairs(items: list[Item], max_distance: int) -> dict[tuple[int, int], int]:
    """Пары (меньший id, больший id) → наименьшее расстояние кадров. Чистая функция."""
    owners: dict[int, set[int]] = defaultdict(set)
    for item in items:
        for h in item.hashes:
            owners[h].add(item.id)
    generic = {h for h, ids in owners.items() if len(ids) > GENERIC_FRAME_LISTINGS}

    blocks: dict[tuple[int, int, int], list[Item]] = defaultdict(list)
    for item in items:
        frames = tuple(h for h in item.hashes if is_informative(h) and h not in generic)
        if frames:
            blocks[item.block].append(replace(item, hashes=frames))

    pairs: dict[tuple[int, int], int] = {}
    for members in blocks.values():
        for a, b in combinations(members, 2):
            if not (_fuel_ok(a.fuel, b.fuel) and _km_ok(a.km, b.km)) or _phones_conflict(a, b):
                continue
            best = min(distance(x, y) for x in a.hashes for y in b.hashes)
            if best <= max_distance:
                pairs[(min(a.id, b.id), max(a.id, b.id))] = best

    degree = Counter(i for pair in pairs for i in pair)
    crowded = {i for i, n in degree.items() if n > MAX_MATCHES}
    return {p: d for p, d in pairs.items() if p[0] not in crowded and p[1] not in crowded}


def load_items(session: Session, now: datetime) -> list[Item]:
    since = now - timedelta(days=WINDOW_DAYS)
    rows = session.execute(
        select(
            Listing.id, Listing.brand_id, Listing.car_model_id, Listing.year,
            Listing.fuel_group, Listing.mileage_km, ListingPhotoHash.hashes,
            Listing.source_id, Listing.is_active, Listing.seller_phone_hash,
        )
        .join(ListingPhotoHash, ListingPhotoHash.listing_id == Listing.id)
        .where(
            ListingPhotoHash.frames > 0,
            Listing.brand_id.is_not(None),
            Listing.car_model_id.is_not(None),
            Listing.year.is_not(None),
            Listing.price_suspect.is_not(True),
            or_(Listing.is_active.is_(True), Listing.deactivated_at >= since),
        )
    ).all()
    return [
        Item(lid, (brand, model, year), fuel, km, tuple(int(h) for h in hashes or ()), source_id, bool(active), phone)
        for lid, brand, model, year, fuel, km, hashes, source_id, active, phone in rows
    ]


def one_per_car(conditions_for, outer=Listing):
    """«Одна машина — одна карточка/один голос», лучшая копия среди подходящих (задача 98).

    `conditions_for(alias)` — условия выборки (лента + фильтр запроса, выборка статистики…),
    построенные для таблицы-алиаса: они же применяются к соседям по группе. Объявление
    видно, если в его группе нет копии с меньшим `car_group_rank`, которая тоже проходит
    эти условия. Без группы (`car_group_id IS NULL`) — равенство в подзапросе не выполнится,
    объявление видно всегда. Индекс — частичный `ix_listings_car_group`."""
    other = aliased(Listing)
    return ~exists().where(
        other.car_group_id == outer.car_group_id,
        other.car_group_rank < outer.car_group_rank,
        *conditions_for(other),
    )


def clusters(pairs) -> list[set[int]]:
    """Связные компоненты пар (union-find): A~B и B~C — одна машина."""
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pairs:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    groups: dict[int, set[int]] = defaultdict(set)
    for x in list(parent):
        groups[find(x)].add(x)
    return [g for g in groups.values() if len(g) > 1]


def data_score(listing: Listing) -> int:
    """Сколько полезных данных у копии — представитель группы тот, у кого больше."""
    filled = [
        listing.mileage_km, listing.engine_volume, listing.gearbox, listing.drive_type,
        listing.body_type, listing.steering_wheel, listing.description, listing.seller_phone_hash,
    ]
    score = sum(1 for value in filled if value not in (None, "", "unknown"))
    score += 1 if listing.customs_status not in (None, "", "unknown") else 0
    photos = len(listing.image_urls or []) or (1 if listing.image_url else 0)
    return score + min(photos, 10)


def _fresh_key(listing: Listing) -> datetime:
    value = listing.source_updated_at or listing.first_seen_at or datetime.min.replace(tzinfo=timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _good_copy(listing: Listing, now: datetime) -> bool:
    """Копия, которую можно показывать в ленте и считать в средней: в продаже, цена
    правдоподобная, годна для аналитики, не выброс когорты, уже раскрыта в ленте."""
    price = listing.current_price_usd
    feed_at = listing.feed_at
    if feed_at is not None and feed_at.tzinfo is None:
        feed_at = feed_at.replace(tzinfo=timezone.utc)
    return bool(
        listing.is_active
        and price is not None
        and MIN_PLAUSIBLE_PRICE_USD <= price <= MAX_PLAUSIBLE_PRICE_USD
        and listing.analytics_eligible
        and not listing.price_suspect
        and (feed_at is None or feed_at <= now)
    )


def rank_members(members: list[Listing], now: datetime | None = None) -> list[Listing]:
    """Копии группы от лучшей к худшей: годная (`_good_copy`), больше данных, свежее, id."""
    now = now or datetime.now(timezone.utc)
    return sorted(members, key=lambda m: (_good_copy(m, now), data_score(m), _fresh_key(m), m.id), reverse=True)


def pick_representative(members: list[Listing], now: datetime | None = None) -> Listing | None:
    """Лучшая копия группы (ранг 0); None — группа целиком снята."""
    ranked = [m for m in rank_members(members, now) if m.is_active]
    return ranked[0] if ranked else None


def regroup(session: Session, pairs, *, now: datetime | None = None) -> dict[str, int]:
    """Записать `car_group_id`/`car_group_rank` по парам. Меняет только строки, где что-то
    изменилось; `updated_at` объявления не трогает (служебная метка, а не правка).

    Группа больше `MAX_GROUP_SIZE` не скрывается: её члены остаются без группы."""
    now = now or datetime.now(timezone.utc)
    all_groups = clusters(pairs)
    groups = [g for g in all_groups if len(g) <= MAX_GROUP_SIZE]
    ids = [x for g in groups for x in g]
    by_id: dict[int, Listing] = {}
    for chunk in range(0, len(ids), 1000):
        for row in session.scalars(select(Listing).where(Listing.id.in_(ids[chunk : chunk + 1000]))):
            by_id[row.id] = row
    wanted: dict[int, tuple[int, int]] = {}
    hidden = 0
    for group in groups:
        members = [by_id[x] for x in group if x in by_id]
        if len(members) < 2:
            continue
        group_id = min(m.id for m in members)
        for rank, member in enumerate(rank_members(members, now)):
            wanted[member.id] = (group_id, rank)
        hidden += max(0, sum(1 for m in members if m.is_active) - 1)
    current = {
        lid: (gid, rank)
        for lid, gid, rank in session.execute(
            select(Listing.id, Listing.car_group_id, Listing.car_group_rank).where(Listing.car_group_id.is_not(None))
        ).all()
    }
    changes: dict[tuple[int | None, int | None], list[int]] = defaultdict(list)
    for x, value in wanted.items():
        if current.get(x) != value:
            changes[value].append(x)
    for x in current:
        if x not in wanted:
            changes[(None, None)].append(x)
    for (group_id, rank), members in changes.items():
        for chunk in range(0, len(members), 1000):
            session.execute(
                update(Listing)
                .where(Listing.id.in_(members[chunk : chunk + 1000]))
                .values(car_group_id=group_id, car_group_rank=rank, updated_at=Listing.updated_at)
                .execution_options(synchronize_session=False)
            )
    sizes = Counter(len(g) for g in all_groups)
    return {
        "groups": len({g for g, _ in wanted.values()}),
        "hidden": hidden,
        "changed": sum(len(m) for m in changes.values()),
        "too_big": sum(1 for g in all_groups if len(g) > MAX_GROUP_SIZE),
        "sizes": dict(sorted(sizes.items())),
    }


def rebuild(session: Session, *, now: datetime | None = None) -> dict[str, int]:
    """Пересчитать все пары и группы и заменить их одной транзакцией."""
    now = now or datetime.now(timezone.utc)
    items = load_items(session, now)
    pairs = match_pairs(items, get_settings().same_car_max_distance)
    rows = []
    for (a, b), dist in pairs.items():
        rows.append({"listing_id": a, "other_id": b, "distance": dist, "computed_at": now})
        rows.append({"listing_id": b, "other_id": a, "distance": dist, "computed_at": now})
    session.execute(delete(ListingSameCar))
    if rows:
        session.execute(insert(ListingSameCar), rows)
    grouped = regroup(session, pairs.keys(), now=now)
    session.commit()
    stats = {"listings": len(items), "pairs": len(pairs), "marked": len({r["listing_id"] for r in rows}), **grouped}
    logger.info("same car rebuilt: %s", stats)
    return stats


def rebuild_if_due(last_at: datetime | None, *, now: datetime | None = None) -> datetime | None:
    """Для цикла worker-а: пересчитать, если прошло `SAME_CAR_REBUILD_MINUTES`."""
    from app.db.session import SessionLocal

    now = now or datetime.now(timezone.utc)
    minutes = get_settings().same_car_rebuild_minutes
    if minutes <= 0 or (last_at is not None and now - last_at < timedelta(minutes=minutes)):
        return None
    with SessionLocal() as session:
        rebuild(session, now=now)
    return now


def other_ids(session: Session, listing_id: int) -> list[int]:
    """Объявления той же машины: вся группа (в продаже — первыми, потом свежие), иначе —
    прямые пары, ближе по снимку первыми."""
    group_id = session.scalar(select(Listing.car_group_id).where(Listing.id == listing_id))
    if group_id is not None:
        return list(
            session.scalars(
                select(Listing.id)
                .where(Listing.car_group_id == group_id, Listing.id != listing_id)
                .order_by(Listing.is_active.desc(), Listing.id.desc())
            )
        )
    return list(
        session.scalars(
            select(ListingSameCar.other_id)
            .where(ListingSameCar.listing_id == listing_id)
            .order_by(ListingSameCar.distance, ListingSameCar.other_id.desc())
        )
    )


def counts(session: Session, listing_ids: list[int]) -> dict[int, int]:
    """Для карточек ленты: сколько ещё объявлений той же машины (группа — все её копии,
    в т. ч. скрытые из ленты; без группы — прямые пары)."""
    if not listing_ids:
        return {}
    out = dict(
        session.execute(
            select(ListingSameCar.listing_id, func.count())
            .where(ListingSameCar.listing_id.in_(listing_ids))
            .group_by(ListingSameCar.listing_id)
        ).all()
    )
    groups = dict(
        session.execute(
            select(Listing.id, Listing.car_group_id).where(Listing.id.in_(listing_ids), Listing.car_group_id.is_not(None))
        ).all()
    )
    if groups:
        sizes = dict(
            session.execute(
                select(Listing.car_group_id, func.count())
                .where(Listing.car_group_id.in_(set(groups.values())))
                .group_by(Listing.car_group_id)
            ).all()
        )
        for listing_id, group_id in groups.items():
            out[listing_id] = max(0, sizes.get(group_id, 1) - 1)
    return out
