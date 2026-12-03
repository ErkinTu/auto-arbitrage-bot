from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.logging_setup import setup_logging
from app.db.session import SessionLocal, init_db
from app.models import Brand, Listing, NormalizationIssue, Source, SyncTarget
from app.services.catalog_service import (
    add_generation_alias,
    add_model_alias,
    reprocess_catalog,
    seed_default_catalog,
)
from app.services.lookup import get_or_create_source
from app.services.sources import SOURCE_NAMES, build_parser, source_base_url
from app.services.stats import rebuild_daily_market_stats
from app.services.sync import run_sync


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_seed_data() -> None:
    settings = get_settings()
    with SessionLocal() as session:
        seed_default_catalog(session)
        for source_name in SOURCE_NAMES:
            source = get_or_create_source(session, source_name, source_base_url(source_name))
            for priority, brand in enumerate(settings.allowed_brand_list, start=1):
                target = session.scalar(
                    select(SyncTarget).where(
                        SyncTarget.source_id == source.id,
                        SyncTarget.brand_filter == brand,
                        SyncTarget.model_filter.is_(None),
                        SyncTarget.generation_filter.is_(None),
                    )
                )
                if target is None:
                    session.add(
                        SyncTarget(
                            source_id=source.id,
                            brand_filter=brand,
                            enabled=True,
                            priority=priority,
                            fresh_period="1d",
                            page_size=settings.default_page_size,
                            max_pages=settings.default_max_pages,
                            max_items=settings.default_max_items,
                            sync_interval_minutes=settings.default_sync_interval_minutes,
                        )
                    )
        session.commit()


def find_or_create_target(session, source: Source, args) -> SyncTarget:
    target = session.scalar(
        select(SyncTarget).where(
            SyncTarget.source_id == source.id,
            SyncTarget.brand_filter == args.brand,
            SyncTarget.model_filter == args.model,
            SyncTarget.generation_filter == args.generation,
        )
    )
    if target is None:
        settings = get_settings()
        target = SyncTarget(
            source_id=source.id,
            brand_filter=args.brand,
            model_filter=args.model,
            generation_filter=args.generation,
            enabled=True,
            priority=100,
            fresh_period=args.period or "1d",
            page_size=args.page_size or settings.default_page_size,
            max_pages=args.max_pages or settings.default_max_pages,
            max_items=args.max_items or settings.default_max_items,
            sync_interval_minutes=settings.default_sync_interval_minutes,
        )
        session.add(target)
        session.commit()
        session.refresh(target)
    return target


def command_init_db(_: argparse.Namespace) -> None:
    init_db()
    print("Database tables are ready.")


def command_seed(_: argparse.Namespace) -> None:
    init_db()
    ensure_seed_data()
    print(f"Seeded targets for configured brands: {', '.join(SOURCE_NAMES)}.")


def command_targets(_: argparse.Namespace) -> None:
    with SessionLocal() as session:
        targets = session.scalars(select(SyncTarget).order_by(SyncTarget.priority, SyncTarget.id)).all()
        for target in targets:
            print(
                f"#{target.id} {target.brand_filter} {target.model_filter or '*'} "
                f"enabled={target.enabled} every={target.sync_interval_minutes}m "
                f"max_items={target.max_items}"
            )


def command_add_target(args: argparse.Namespace) -> None:
    with SessionLocal() as session:
        source = session.scalar(select(Source).where(Source.name == "mashina.kg"))
        if source is None:
            raise SystemExit("Run init-db and seed first.")
        target = find_or_create_target(session, source, args)
        target.enabled = True
        target.priority = args.priority
        target.fresh_period = args.period
        target.page_size = args.page_size
        target.max_pages = args.max_pages
        target.max_items = args.max_items
        target.sync_interval_minutes = args.interval
        session.commit()
        print(f"Target #{target.id} saved.")


def command_sync(args: argparse.Namespace) -> None:
    with SessionLocal() as session:
        source = session.scalar(select(Source).where(Source.name == args.source))
        if source is None:
            raise SystemExit("Run init-db and seed first.")
        seed_default_catalog(session)
        session.commit()
        target = find_or_create_target(session, source, args)
        parser = build_parser(args.source, session)
        try:
            summary = run_sync(
                session,
                parser,
                source,
                target,
                mode=args.mode,
                period_override=args.period,
                page_size_override=args.page_size,
                max_pages_override=args.max_pages,
                max_items_override=args.max_items,
                start_page_override=args.start_page,
            )
        finally:
            parser.close()
        print(summary)


def command_sync_all(args: argparse.Namespace) -> None:
    with SessionLocal() as session:
        source = session.scalar(select(Source).where(Source.name == args.source))
        if source is None:
            raise SystemExit("Run init-db and seed first.")
        seed_default_catalog(session)
        session.commit()
        targets = session.scalars(
            select(SyncTarget)
            .where(SyncTarget.enabled.is_(True), SyncTarget.source_id == source.id)
            .order_by(SyncTarget.priority)
        ).all()
        parser = build_parser(args.source, session)
        try:
            for target in targets:
                summary = run_sync(session, parser, source, target, mode=args.mode)
                print(f"{target.brand_filter}: {summary}")
        finally:
            parser.close()


def command_rebuild_stats(_: argparse.Namespace) -> None:
    with SessionLocal() as session:
        count = rebuild_daily_market_stats(session)
        print(f"Daily market statistic rows written: {count}")


def command_catalog_issues(args: argparse.Namespace) -> None:
    with SessionLocal() as session:
        query = (
            select(NormalizationIssue, Brand.name)
            .join(Brand, Brand.id == NormalizationIssue.brand_id)
            .where(NormalizationIssue.status == args.status)
            .order_by(NormalizationIssue.occurrence_count.desc(), NormalizationIssue.id)
        )
        if args.brand:
            query = query.where(Brand.name == args.brand)
        rows = session.execute(query.limit(args.limit)).all()
        if not rows:
            print("No normalization issues found.")
            return
        for issue, brand_name in rows:
            print(
                f"#{issue.id} {brand_name} | {issue.source_model_text!r} | "
                f"count={issue.occurrence_count} status={issue.status}"
            )


def command_add_model_alias(args: argparse.Namespace) -> None:
    with SessionLocal() as session:
        alias = add_model_alias(
            session,
            brand_name=args.brand,
            canonical_model_name=args.model,
            alias=args.alias,
        )
        session.commit()
        print(f"Model alias #{alias.id} saved: {args.brand} {args.alias!r} -> {args.model!r}")


def command_add_generation_alias(args: argparse.Namespace) -> None:
    with SessionLocal() as session:
        alias = add_generation_alias(
            session,
            brand_name=args.brand,
            canonical_model_name=args.model,
            canonical_generation_name=args.generation,
            alias=args.alias,
        )
        session.commit()
        print(
            f"Generation alias #{alias.id} saved: "
            f"{args.brand} {args.model} {args.alias!r} -> {args.generation!r}"
        )


def command_ensure_self_aliases(_: argparse.Namespace) -> None:
    """Каждой канонической модели — алиас на её собственное имя.

    mashina присылает модели «грязными», поэтому исторически алиасы есть только
    на грязные варианты. Источники с чистыми именами (lalafo) без самоалиасов
    не резолвятся. Команда идемпотентна."""
    from app.models import Brand, CarModel, ModelAlias
    from app.services.catalog import normalize_alias_text
    from app.services.catalog_service import _upsert_model_alias

    with SessionLocal() as session:
        created = 0
        conflicts = 0
        pairs = session.execute(
            select(CarModel, Brand).join(Brand, Brand.id == CarModel.brand_id)
        ).all()
        for car_model, brand in pairs:
            existing = session.scalar(
                select(ModelAlias).where(
                    ModelAlias.brand_id == brand.id,
                    ModelAlias.normalized_alias == normalize_alias_text(car_model.name),
                )
            )
            if existing is not None:
                if existing.car_model_id != car_model.id:
                    other = session.get(CarModel, existing.car_model_id)
                    print(
                        f"CONFLICT: {brand.name} {car_model.name!r} — алиас уже указывает на "
                        f"{other.name if other else existing.car_model_id!r}, пропущено"
                    )
                    conflicts += 1
                continue
            _upsert_model_alias(
                session, brand=brand, car_model=car_model, alias=car_model.name, source="canonical"
            )
            created += 1
        session.commit()
        print(f"Models: {len(pairs)}, self-aliases created: {created}, conflicts: {conflicts}.")


def command_refresh_rate(_: argparse.Namespace) -> None:
    from app.services.exchange import refresh_usd_rate

    with SessionLocal() as session:
        row = refresh_usd_rate(session)
        session.commit()
        print(f"USD rate for {row.rate_date}: {row.rate_kgs} KGS (nbkr.kg)")


def command_reprocess_catalog(_: argparse.Namespace) -> None:
    with SessionLocal() as session:
        result = reprocess_catalog(session)
        session.commit()
        print(result)


def command_grant_subscription(args: argparse.Namespace) -> None:
    """Продлевает подписку вручную.

    Зачем: у Finik нет эндпоинта «проверь статус платежа», а webhook приходит
    только на успех. Если webhook не доехал совсем (лежал домен/сертификат), а
    платёж виден в кабинете Finik — продлеваем этой командой. Годится и для
    бонусов (рефералка, компенсация).
    """
    from sqlalchemy import select

    from app.models import BotUser
    from app.services.plans import ORIGIN_MANUAL
    from app.services.subscription import extend_paid_access

    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == args.telegram_id))
        if user is None:
            print(f"Bot user with telegram_id={args.telegram_id} not found.")
            return
        # По умолчанию `full`: ручное продление — это компенсация или потерянный
        # webhook, то есть извинение, и выдавать за него медленный тариф странно.
        # Настоящий план оплаченного платежа сверяется по `payments.plan_code`.
        extend_paid_access(
            session,
            user,
            args.days,
            tier=args.tier,
            origin=ORIGIN_MANUAL,
            now=utcnow(),
        )
        session.commit()
        note = f" ({args.note})" if args.note else ""
        print(
            f"telegram_id={args.telegram_id}: +{args.days} days ({args.tier}), "
            f"subscription until {user.subscription_expires_at:%Y-%m-%d %H:%M} UTC{note}"
        )


def command_lifetime_status(_: argparse.Namespace) -> None:
    """Продажа мест «Основатель»: продано, в резерве, этап и цена (только чтение)."""
    from app.services.lifetime import sale_state

    with SessionLocal() as session:
        state = sale_state(session)
    print(
        f"status={state.status} sold={state.sold} reserved={state.reserved} "
        f"left={state.left}/{state.total} stage={state.stage.no} "
        f"price=${state.stage.price_usd} = {state.price_kgs} KGS (rate {state.fx_rate})"
    )


def command_lifetime_grant(args: argparse.Namespace) -> None:
    """Выдаёт место вручную: потерянный webhook (--order-id) или продажа мимо Finik.

    С `--order-id` — тот же путь, что у webhook (платёж → paid, номер места по
    очереди). Без него — ручное место с ценой `--price-usd` (0 = подарок).
    """
    from decimal import Decimal

    from sqlalchemy import select

    from app.models import BotUser, Payment
    from app.services.lifetime import LIFETIME_PLAN_CODE, active_seat, grant_manual_seat
    from app.services.subscription import apply_paid_payment

    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == args.telegram_id))
        if user is None:
            print(f"Bot user with telegram_id={args.telegram_id} not found.")
            return
        if args.order_id:
            payment = session.scalar(select(Payment).where(Payment.order_id == args.order_id))
            if payment is None or payment.user_id != user.id:
                print("Payment not found for this user.")
                return
            if payment.plan_code != LIFETIME_PLAN_CODE or payment.status == "paid":
                print(f"Payment is {payment.plan_code}/{payment.status} - nothing to do.")
                return
            apply_paid_payment(
                session, payment, provider_txn_id=None, raw_callback={"manual": args.note or True}
            )
            seat = active_seat(session, user.id)
        else:
            seat = grant_manual_seat(
                session,
                user,
                price_usd=Decimal(str(args.price_usd)),
                note=args.note or None,
                now=utcnow(),
            )
        session.commit()
        print(f"telegram_id={args.telegram_id}: lifetime seat #{seat.seat_no if seat else '?'}")


def command_lifetime_revoke(args: argparse.Namespace) -> None:
    """Снимает место (возврат денег, нарушение правил); номер не освобождается."""
    from sqlalchemy import select

    from app.models import BotUser
    from app.services.lifetime import revoke_seat
    from app.services.telegram import remove_chat_member

    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == args.telegram_id))
        if user is None:
            print(f"Bot user with telegram_id={args.telegram_id} not found.")
            return
        seat = revoke_seat(session, user, reason=args.reason, now=utcnow())
        if seat is None:
            print("No active lifetime seat.")
            return
        session.commit()
        print(
            f"telegram_id={args.telegram_id}: seat #{seat.seat_no} revoked, "
            f"access until {user.subscription_expires_at:%Y-%m-%d %H:%M} UTC"
        )
    group_id = get_settings().lifetime_group_chat_id.strip()
    if group_id:
        ok = remove_chat_member(group_id, args.telegram_id)
        print(f"removed from founders group: {ok}")


def command_dev_login(args: argparse.Namespace) -> None:
    """Ссылки входа на сайт за тестовых пользователей — для локальной проверки ролей.

    Заводит (или переиспользует) трёх пользователей с несуществующими
    telegram_id 9_000_000_001..003 — по одному на роль: без подписки,
    подписчик (подписка на 30 дней), админ — и печатает одноразовые ссылки.
    Гость — просто открыть сайт без входа.

    Только для локального стенда: SITE_URL обязан указывать на localhost.
    На проде такие пользователи (особенно с is_superuser) недопустимы — без
    `--i-know-this-is-not-prod` команда откажет.
    """
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select

    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.models import BotUser
    from app.services.site_auth import issue_login_token

    settings = get_settings()
    local = settings.site_url.startswith(("http://localhost", "http://127.0.0.1"))
    if not settings.site_url:
        raise SystemExit("SITE_URL пуст — задайте SITE_URL=http://localhost:3000 в .env")
    if not local and not args.i_know_this_is_not_prod:
        raise SystemExit(f"SITE_URL={settings.site_url} — не localhost. Это похоже на прод: отказ.")

    now = datetime.now(timezone.utc)
    roles = {
        "user": dict(telegram_id=9_000_000_001, first_name="Тест · без подписки", username="dev_user"),
        "subscriber": dict(telegram_id=9_000_000_002, first_name="Тест · подписчик", username="dev_subscriber"),
        "admin": dict(telegram_id=9_000_000_003, first_name="Тест · админ", username="dev_admin"),
    }
    with SessionLocal() as session:
        print("Гость: просто откройте", settings.site_url)
        for role, fields in roles.items():
            if args.role and args.role != role:
                continue
            user = session.scalar(select(BotUser).where(BotUser.telegram_id == fields["telegram_id"]))
            if user is None:
                user = BotUser(**fields)
                session.add(user)
            # Состояние роли выставляем каждый раз — тестовый юзер мог «протухнуть».
            user.access_status = "subscriber" if role == "subscriber" else "revoked"
            user.subscription_expires_at = now + timedelta(days=30) if role == "subscriber" else None
            user.trial_expires_at = None
            user.is_superuser = role == "admin"
            user.last_access_check_at = now
            # Тестовые юзеры не должны получать рассылки бота.
            user.is_active = False
            session.commit()
            token = issue_login_token(session, user.telegram_id)
            print(f"{role:>10}: {settings.site_login_url(token)}")
    print(f"Ссылки живут {settings.site_login_token_ttl_minutes} мин и открываются один раз.")


def command_funnel(args: argparse.Namespace) -> None:
    """Воронка: старты → триалы → пейвол → платежи → оплаты.

    Считается по `user_events` (журнал переходов), а не по `bot_users`: там
    только текущее состояние, и «отвал по дням» по нему не построить. Даты — в
    UTC, как хранятся; расхождение с бишкекским днём (+6) для суточных
    когорт несущественно, а зависимость от таймзоны запуска — вредна.
    """
    from sqlalchemy import func

    from app.models import BotUser, UserEvent
    from app.services.events import (
        EVENT_PAID,
        EVENT_START,
        EVENT_TRIAL_EXPIRED,
        EVENT_TRIAL_STARTED,
        FUNNEL_EVENTS,
    )
    from app.services.funnel import funnel_steps
    from app.services.subscription import is_subscription_active
    from app.services.trial import is_trial_active

    since = utcnow() - timedelta(days=args.days)

    with SessionLocal() as session:
        # Считает services/funnel.py — тем же кодом, что и админ-панель.
        steps = funnel_steps(session, days=args.days)

        print(f"Воронка за последние {args.days} дн. (с {since:%Y-%m-%d %H:%M} UTC)")
        print("-" * 52)
        for step in steps:
            of_start = (
                f"{step['of_start_percent']:5.1f}% от стартов"
                if step["of_start_percent"] is not None
                else "     —"
            )
            of_prev = (
                f", {step['of_previous_percent']:5.1f}% от пред."
                if step["of_previous_percent"] is not None
                else ""
            )
            print(f"{step['title']:<22} {step['users']:>6}   {of_start}{of_prev}")

        by_day = session.execute(
            select(
                func.date(UserEvent.created_at).label("day"),
                UserEvent.event,
                func.count(func.distinct(UserEvent.user_id)),
            )
            .where(UserEvent.event.in_(FUNNEL_EVENTS), UserEvent.created_at >= since)
            .group_by("day", UserEvent.event)
        ).all()
        if by_day:
            per_day: dict[str, dict[str, int]] = {}
            for day, event, value in by_day:
                per_day.setdefault(str(day), {})[event] = value
            print("\nПо дням (старты / триалы / пейвол / оплаты)")
            print("-" * 52)
            for day in sorted(per_day):
                row = per_day[day]
                print(
                    f"{day}  {row.get(EVENT_START, 0):>4} / {row.get(EVENT_TRIAL_STARTED, 0):>4}"
                    f" / {row.get(EVENT_TRIAL_EXPIRED, 0):>4} / {row.get(EVENT_PAID, 0):>4}"
                )

        # Срез «прямо сейчас» — по состоянию, а не по журналу.
        users = session.scalars(select(BotUser)).all()
        subscribers = sum(1 for u in users if is_subscription_active(u))
        trials = sum(1 for u in users if is_trial_active(u))
        members = sum(1 for u in users if u.access_status == "member")
        print("\nСейчас")
        print("-" * 52)
        print(f"Всего пользователей   {len(users):>6}")
        print(f"Члены группы          {members:>6}")
        print(f"Активная подписка     {subscribers:>6}")
        print(f"Активный триал        {trials:>6}")


def command_lalafo_maintenance(_: argparse.Namespace) -> None:
    """Ручной прогон обслуживания lalafo (валидатор карточек + фолбэк) —
    то же, что worker делает раз в сутки. Нужен после простоя прокси или при
    смене LALAFO_VALIDATE_MAX_PER_RUN, чтобы не ждать полуночи."""
    from app.worker import run_lalafo_maintenance

    run_lalafo_maintenance()


def command_phone_hash_backfill(args: argparse.Namespace) -> None:
    """Признак номера (`seller_phone_hash`) объявлениям, у которых номер уже есть
    (план 18.11.2026, № 7) — один раз после выката и после задания ключа.
    Новые получают признак сами при записи номера. Только чтение номера и
    запись признака; номера не печатаются."""
    from app.services.phones import phone_hash

    if not get_settings().seller_phone_hash_key:
        raise SystemExit("SELLER_PHONE_HASH_KEY пуст — признак не считается")
    done = 0
    with SessionLocal() as session:
        while True:
            rows = session.execute(
                select(Listing.id, Listing.seller_phone)
                .where(Listing.seller_phone.is_not(None), Listing.seller_phone_hash.is_(None))
                .order_by(Listing.id)
                .limit(args.batch)
            ).all()
            if not rows:
                break
            for listing_id, phone in rows:
                session.execute(
                    update(Listing).where(Listing.id == listing_id).values(seller_phone_hash=phone_hash(phone))
                )
            session.commit()
            done += len(rows)
    print(f"признак номера проставлен: {done}")


def command_photo_hash(args: argparse.Namespace) -> None:
    """Хэши фото сейчас, не дожидаясь потока worker-а (проверка, догон после простоя)."""
    from app.services.photo_hashes import hash_pass, make_client

    with SessionLocal() as session, make_client() as client:
        print(hash_pass(session, client, limit=args.limit))


def command_same_car_rebuild(args: argparse.Namespace) -> None:
    """Пересчитать пары «вероятно, та же машина» сейчас."""
    from app.services.same_car import rebuild

    with SessionLocal() as session:
        print(rebuild(session))


def command_price_history_cleanup(args: argparse.Namespace) -> None:
    """Ложные «смены цены» (курс, а не продавец) из истории цен — разбор 16.11.2026.
    Без `--apply` — только счёт. Запускать синхронно с `</dev/null`."""
    from app.services.price_history_cleanup import delete_rows, find_false_changes

    with SessionLocal() as session:
        ids, report = find_false_changes(session)
        print(
            f"объявлений {report.listings}, строк истории {report.rows}, "
            f"ложных «смен цены» {report.false_changes}"
        )
        if args.apply and ids:
            print(f"удалено {delete_rows(session, ids)}")
        elif ids:
            print("сухой прогон: ничего не удалено (добавьте --apply)")


def _rejected_note(report) -> str:
    """Предохранитель разметки (`services/list_labeling.py`) отверг проход."""
    if not getattr(report, "rejected", False):
        return ""
    return "\nОТКАЗ: API, похоже, игнорирует фильтр (total ≈ весь парк) — ничего не записано, см. лог"


def command_drive_backfill(args: argparse.Namespace) -> None:
    """Привод старым объявлениям mashina (10.11.2026) — один раз после выката:
    полная разметка через API (~550 запросов; то же делает worker еженощно).
    Запускать синхронно с `</dev/null`, не фоном поверх ssh."""
    from app.worker import run_mashina_drive_labeling

    report = run_mashina_drive_labeling()
    print(
        f"mashina: запросов {report.requests}, увидено {report.seen}, "
        f"размечено {report.updated}, сбои: {report.failed or 'нет'}"
        + _rejected_note(report)
    )


def command_customs_backfill(args: argparse.Namespace) -> None:
    """Растаможка старым объявлениям mashina (задача 86) — один раз после выката:
    полная разметка через API (~370 запросов; то же делает worker еженощно).
    Запускать синхронно с `</dev/null`, не фоном поверх ssh."""
    from app.worker import run_mashina_customs_labeling

    report = run_mashina_customs_labeling()
    print(
        f"mashina: запросов {report.requests}, увидено {report.seen}, "
        f"размечено {report.updated}, сбои: {report.failed or 'нет'}"
        + _rejected_note(report)
    )


def command_fuel_backfill(args: argparse.Namespace) -> None:
    """Группа топлива для старых объявлений (план 01.11.2026, п. Е) — один раз
    после выката. lalafo — из `fuel_type` (секунды), mashina — полная разметка
    через API (~550 запросов, ~20 мин; то же делает worker еженощно).
    Запускать синхронно с `</dev/null`, не фоном поверх ssh."""
    from app.services.fuel_labeling import backfill_lalafo_fuel_groups
    from app.services.sources import LALAFO, MASHINA
    from app.worker import run_mashina_fuel_labeling

    if args.source in (None, LALAFO):
        with SessionLocal() as session:
            source = get_or_create_source(session, LALAFO, source_base_url(LALAFO))
            session.commit()
            counts = backfill_lalafo_fuel_groups(session, source.id)
        print(f"lalafo: обновлено по группам {counts}")
    if args.source in (None, MASHINA):
        report = run_mashina_fuel_labeling()
        print(
            f"mashina: запросов {report.requests}, увидено {report.seen}, "
            f"размечено {report.updated}, сбои по типам: {report.failed or 'нет'}"
            + _rejected_note(report)
        )


def command_source_updated_backfill(args: argparse.Namespace) -> None:
    """`listings.source_updated_at` (дата обновления у продавца, задача 99) —
    один раз после выката. Из `source_created_at`/`source_upped_at` (те же
    даты, что в raw_payloads, только последние), пачками по id, без запросов
    к источникам; секунды–минуты. Повтор безопасен."""
    from app.services.source_dates import backfill_source_updated_at

    with SessionLocal() as session:
        updated = backfill_source_updated_at(
            session, batch_size=args.batch_size, only_missing=not args.all
        )
    print(f"source_updated_at: обновлено {updated} строк")


def command_preset_volume(args: argparse.Namespace) -> None:
    """Объём «ниже рынка» в сутки по КР при разных порогах и по пресетам.

    Прогон перед сменой BOT_BASE_FILTER_PERCENT / порогов пресетов: только
    чтение, на проде безопасен (несколько тысяч запросов к статистике).
    """
    from app.bot.campaigns import preset_volume

    with SessionLocal() as session:
        total, rows = preset_volume(session, days=args.days)
    print(f"Опубликовано за {args.days} дн.: {total} ({total / args.days:.0f}/сутки)\n")
    for row in rows:
        print(f"{row.per_day:>8.1f}/сутки  {row.label}")


def command_market_basis(args: argparse.Namespace) -> None:
    """Средняя против медианы как база «ниже рынка» (п. 1.5 плана 22.10.2026).

    Только чтение, на проде безопасен. Решение о смене базы — владельца по
    этим цифрам; сама рассылка остаётся на средней.
    """
    from app.bot.campaigns import market_basis_volume

    with SessionLocal() as session:
        total, rows = market_basis_volume(session, days=args.days)
    print(f"Местных за {args.days} дн.: {total} ({total / args.days:.0f}/сутки)\n")
    print(f"{'средняя':>10} {'медиана':>10}  в сутки")
    for row in rows:
        print(f"{row.avg_per_day:>10.1f} {row.median_per_day:>10.1f}  {row.label}")


def command_price_drop_volume(args: argparse.Namespace) -> None:
    """Замер повторов «цена снижена» при разных порогах (задача 51). Только чтение."""
    from app.bot.campaigns import price_drop_volume

    variants = [(100.0, 3.0), (200.0, 3.0), (200.0, 5.0), (500.0, 5.0)]
    with SessionLocal() as session:
        sent_rows, rows = price_drop_volume(session, days=args.days, variants=variants)
    print(
        f"Отправок по подешевевшим за {args.days} дн. (без «все авто»): {sent_rows}\n"
        "Верхняя граница: ночная пауза, доступ и фильтр не проверяются.\n"
    )
    print(f"{'всего':>7} {'в сутки':>8} {'людей':>6} {'на чел./сут':>12} {'макс. чел./сут':>15}  пороги")
    for row in rows:
        print(
            f"{row.total:>7} {row.per_day:>8.1f} {row.users:>6} {row.per_user_day:>12.2f}"
            f" {row.max_user_day:>15}  {row.label}"
        )


def command_broadcast(args: argparse.Namespace) -> None:
    """Разовая рассылка сегменту. Без --send — сухой прогон: размер и примеры."""
    from app.bot.campaigns import recipients_for, send_campaign
    from app.services.schedule import local_now

    settings = get_settings()
    with SessionLocal() as session:
        recipients = recipients_for(session, args.segment)
        if args.limit:
            recipients = recipients[: args.limit]
        print(f"Сегмент {args.segment}: {len(recipients)} получателей (уже получившие исключены)")
        for recipient in recipients[:3]:
            print(f"\n--- telegram_id={recipient.user.telegram_id}\n{recipient.text}")
        if not args.send:
            print("\nСухой прогон. Отправить: добавьте --send")
            return
        hour = local_now(settings.scheduler_timezone).hour
        if not settings.bot_active_start_hour <= hour < settings.bot_active_end_hour:
            raise SystemExit("Сейчас ночная пауза бота — рассылку делаем днём.")
        outcomes = send_campaign(session, args.segment, recipients)
    print(f"\nИтог: {dict(outcomes)}")


def command_preview_cards(args: argparse.Namespace) -> None:
    """Карточки нового вида на реальных свежих объявлениях — в чат, без запуска бота.

    Берёт верх витрины (то же, что /best и /start) и отправляет тем же
    `send_notifications`, что и рассылка: фото, подпись, кнопки, откат на текст
    при битом фото, protect_content. Без --send — сухой прогон: что и куда уйдёт.
    getUpdates не вызывается, поэтому работающему боту с тем же токеном это не
    мешает (TelegramConflictError бывает только у двух поллеров). Кнопки под
    карточками обрабатывает тот бот, что сейчас работает с этим токеном.
    """
    import asyncio
    from dataclasses import replace

    from app.bot.notifier import build_outgoing
    from app.bot.showcase import compute_showcase

    settings = get_settings()
    with SessionLocal() as session:
        items = compute_showcase(
            session,
            min_samples=settings.bot_below_avg_min_samples,
            max_below_percent=settings.bot_max_below_market_percent,
            size=args.count,
        )
    notes = [replace(item, chat_id=args.chat_id) for item in items]
    if not notes:
        raise SystemExit("Витрина пуста: нет свежих объявлений ниже рынка за сутки.")

    for message in build_outgoing(notes, rich_cards=args.count):
        kind = f"фото {message.photo_url}" if message.photo_url else "текст (фото нет)"
        buttons = [
            button.text for row in message.reply_markup.inline_keyboard for button in row
        ]
        print(f"\n--- {kind}\nкнопки: {buttons}\n{message.text}")
    if not args.send:
        print(f"\nСухой прогон, {len(notes)} карточк(и). Отправить в чат {args.chat_id}: --send")
        return
    from app.services import shown_listings

    # Кнопки под карточками работают только для показанного (handlers._button_listing).
    with SessionLocal() as session:
        shown_listings.mark_shown(session, args.chat_id, [note.listing_id for note in notes])
        session.commit()
    sent = asyncio.run(_send_preview_cards(notes, rich_cards=args.count))
    print(f"\nОтправлено сообщений: {sent}")


async def _send_preview_cards(notes, *, rich_cards: int) -> int:
    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode

    from app.bot.notifier import send_notifications
    from app.bot.protection import ContentProtectionMiddleware

    settings = get_settings()
    if not settings.telegram_bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN не задан.")
    bot = Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware(ContentProtectionMiddleware())
    try:
        return await send_notifications(bot, notes, rich_cards=rich_cards)
    finally:
        await bot.session.close()


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(description="Car Analytics MVP CLI")
    sub = main.add_subparsers(dest="command", required=True)

    for name, func in (("init-db", command_init_db), ("seed", command_seed), ("targets", command_targets), ("rebuild-stats", command_rebuild_stats)):
        child = sub.add_parser(name)
        child.set_defaults(func=func)

    add = sub.add_parser("add-target", help="Create or update a persistent sync target")
    add.add_argument("--brand", required=True)
    add.add_argument("--model")
    add.add_argument("--generation")
    add.add_argument("--period", default="1d")
    add.add_argument("--page-size", type=int, default=100)
    add.add_argument("--max-pages", type=int, default=5)
    add.add_argument("--max-items", type=int, default=500)
    add.add_argument("--interval", type=int, default=60)
    add.add_argument("--priority", type=int, default=100)
    add.set_defaults(func=command_add_target)

    sync = sub.add_parser("sync", help="Run one selected brand/model sync")
    sync.add_argument("--source", choices=list(SOURCE_NAMES), default="mashina.kg")
    sync.add_argument("--brand", required=True)
    sync.add_argument("--model")
    sync.add_argument("--generation")
    sync.add_argument("--mode", choices=["fresh", "full"], default="fresh")
    sync.add_argument("--period")
    sync.add_argument("--page-size", type=int)
    sync.add_argument("--max-pages", type=int)
    sync.add_argument("--max-items", type=int)
    sync.add_argument("--start-page", type=int, default=1)
    sync.set_defaults(func=command_sync)

    sync_all = sub.add_parser("sync-all", help="Run all enabled persistent targets of one source")
    sync_all.add_argument("--source", choices=list(SOURCE_NAMES), default="mashina.kg")
    sync_all.add_argument("--mode", choices=["fresh", "full"], default="fresh")
    sync_all.set_defaults(func=command_sync_all)

    issues = sub.add_parser("catalog-issues", help="List unknown source models waiting for an alias")
    issues.add_argument("--brand")
    issues.add_argument("--status", default="open", choices=["open", "resolved", "ignored"])
    issues.add_argument("--limit", type=int, default=100)
    issues.set_defaults(func=command_catalog_issues)

    model_alias = sub.add_parser("add-model-alias", help="Map a source model spelling to a canonical model")
    model_alias.add_argument("--brand", required=True)
    model_alias.add_argument("--model", required=True, help="Canonical model name")
    model_alias.add_argument("--alias", required=True, help="Source spelling from a title")
    model_alias.set_defaults(func=command_add_model_alias)

    generation_alias = sub.add_parser(
        "add-generation-alias", help="Map a source generation spelling to a canonical generation"
    )
    generation_alias.add_argument("--brand", required=True)
    generation_alias.add_argument("--model", required=True, help="Canonical model name")
    generation_alias.add_argument("--generation", required=True, help="Canonical generation name")
    generation_alias.add_argument("--alias", required=True, help="Source spelling from a title")
    generation_alias.set_defaults(func=command_add_generation_alias)

    reprocess = sub.add_parser(
        "reprocess-catalog", help="Apply current aliases to already saved listings without downloading again"
    )
    reprocess.set_defaults(func=command_reprocess_catalog)

    self_aliases = sub.add_parser(
        "ensure-self-aliases",
        help="Create an alias equal to each canonical model name (clean-name sources need them)",
    )
    self_aliases.set_defaults(func=command_ensure_self_aliases)

    refresh_rate = sub.add_parser("refresh-rate", help="Fetch today's official USD/KGS rate from nbkr.kg")
    refresh_rate.set_defaults(func=command_refresh_rate)

    grant = sub.add_parser(
        "grant-subscription",
        help="Extend a user's subscription manually (lost webhook, referral bonus, goodwill)",
    )
    grant.add_argument("--telegram-id", type=int, required=True)
    grant.add_argument("--days", type=int, required=True)
    grant.add_argument(
        "--tier",
        choices=("full", "delayed"),
        default="full",
        help="Notification speed for the granted days (default: full)",
    )
    grant.add_argument("--note", default="", help="Free-text reason, printed to the log only")
    grant.set_defaults(func=command_grant_subscription)

    lt_status = sub.add_parser("lifetime-status", help="Founder seats: sold/reserved/stage/price")
    lt_status.set_defaults(func=command_lifetime_status)
    lt_grant = sub.add_parser(
        "lifetime-grant", help="Grant a founder seat (lost webhook via --order-id, or manual sale)"
    )
    lt_grant.add_argument("--telegram-id", type=int, required=True)
    lt_grant.add_argument("--order-id", default="", help="Pending lifetime payment to confirm")
    lt_grant.add_argument("--price-usd", type=float, default=0, help="Manual sale price, 0 = gift")
    lt_grant.add_argument("--note", default="")
    lt_grant.set_defaults(func=command_lifetime_grant)
    lt_revoke = sub.add_parser("lifetime-revoke", help="Revoke a founder seat (refund, abuse)")
    lt_revoke.add_argument("--telegram-id", type=int, required=True)
    lt_revoke.add_argument("--reason", required=True)
    lt_revoke.set_defaults(func=command_lifetime_revoke)

    maintenance = sub.add_parser(
        "lalafo-maintenance",
        help="Run lalafo card validator + stale fallback now (what worker does daily)",
    )
    maintenance.set_defaults(func=command_lalafo_maintenance)

    phone_hash = sub.add_parser(
        "phone-hash-backfill",
        help="Fill listings.seller_phone_hash for listings that already have a phone (needs SELLER_PHONE_HASH_KEY)",
    )
    phone_hash.add_argument("--batch", type=int, default=2000)
    phone_hash.set_defaults(func=command_phone_hash_backfill)

    photo_hash = sub.add_parser("photo-hash", help="Hash first photos of active listings now (same-car detection)")
    photo_hash.add_argument("--limit", type=int, default=200)
    photo_hash.set_defaults(func=command_photo_hash)

    same_car_cmd = sub.add_parser("same-car-rebuild", help="Recompute 'probably the same car' pairs from photo hashes")
    same_car_cmd.set_defaults(func=command_same_car_rebuild)

    cleanup = sub.add_parser(
        "price-history-cleanup",
        help="Delete false price_changed rows (exchange-rate noise) from listing_price_history; dry run without --apply",
    )
    cleanup.add_argument("--apply", action="store_true")
    cleanup.set_defaults(func=command_price_history_cleanup)

    fuel = sub.add_parser(
        "fuel-backfill",
        help="Fill listings.fuel_group: lalafo from fuel_type, mashina via API fuel lists",
    )
    fuel.add_argument("--source", choices=list(SOURCE_NAMES), default=None)
    fuel.set_defaults(func=command_fuel_backfill)

    updated_backfill = sub.add_parser(
        "source-updated-backfill",
        help="Fill listings.source_updated_at = max(source_created_at, source_upped_at), batched; idempotent",
    )
    updated_backfill.add_argument("--batch-size", type=int, default=5000)
    updated_backfill.add_argument(
        "--all", action="store_true", help="also move forward already filled rows (not only NULL)"
    )
    updated_backfill.set_defaults(func=command_source_updated_backfill)
    drive = sub.add_parser(
        "drive-backfill",
        help="Fill listings.drive_type for mashina via API drive_type lists",
    )
    drive.set_defaults(func=command_drive_backfill)

    customs = sub.add_parser(
        "customs-backfill",
        help="Fill listings.customs_status for mashina via API is_customs_cleared lists",
    )
    customs.set_defaults(func=command_customs_backfill)

    volume = sub.add_parser(
        "preset-volume",
        help="Below-market listings/day across KG at 5..25%% and per filter preset (read-only)",
    )
    volume.add_argument("--days", type=int, default=7)
    volume.set_defaults(func=command_preset_volume)

    from app.bot.campaigns import SEGMENTS

    basis = sub.add_parser(
        "market-basis", help="Below-market volume per day: mean vs median as market price (read only)"
    )
    basis.add_argument("--days", type=int, default=7)
    basis.set_defaults(func=command_market_basis)

    drops = sub.add_parser(
        "price-drop-volume",
        help="Price-drop repeat pushes per day at several thresholds (read only)",
    )
    drops.add_argument("--days", type=int, default=7)
    drops.set_defaults(func=command_price_drop_volume)

    broadcast = sub.add_parser(
        "broadcast", help="One-off message to a user segment (dry run unless --send)"
    )
    broadcast.add_argument("--segment", choices=SEGMENTS, required=True)
    broadcast.add_argument("--limit", type=int, default=0, help="Send to the first N only")
    broadcast.add_argument("--send", action="store_true", help="Actually send (default: dry run)")
    broadcast.set_defaults(func=command_broadcast)

    preview = sub.add_parser(
        "preview-cards",
        help="Send new-style listing cards (photo + caption) to one chat (dry run unless --send)",
    )
    preview.add_argument("--chat-id", type=int, required=True, help="Telegram chat id to send to")
    preview.add_argument("--count", type=int, default=3, help="How many cards (all with photo)")
    preview.add_argument("--send", action="store_true", help="Actually send (default: dry run)")
    preview.set_defaults(func=command_preview_cards)

    funnel = sub.add_parser("funnel", help="Bot funnel: starts -> trials -> payments -> paid")
    funnel.add_argument("--days", type=int, default=30)
    funnel.set_defaults(func=command_funnel)

    dev_login = sub.add_parser(
        "dev-login", help="Local only: login links for test users of each site role"
    )
    dev_login.add_argument("--role", choices=["user", "subscriber", "admin"])
    dev_login.add_argument("--i-know-this-is-not-prod", action="store_true")
    dev_login.set_defaults(func=command_dev_login)
    return main


def main() -> None:
    setup_logging("%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
