"""Публичный id объявления в ссылках сайта: `/car/Q041bg` вместо `/car/345153`
(решение владельца 18.11.2026, план № 11; разбор — `docks/analysis/22_*.md`, ID-2A).

Число из базы в адресе выдаёт объём базы и позволяет перебирать объявления
подряд. Sqids — обратимая кодировка числа с перемешанным алфавитом: хранить
ничего не нужно, ссылка однозначно ведёт на объявление.

Правила:
* алфавит — `PUBLIC_ID_ALPHABET` в `.env` (перемешанные 62 символа). **Не менять
  после запуска**: все выданные ссылки перестанут открываться. Пусто — публичный
  id выключен (`public_id` = null, сайт ходит по числу, как раньше);
* принимаем только каноническую запись: `decode` Sqids понимает и «чужие»
  строки (любую строку из алфавита превращает в какое-то число), поэтому
  проверяем, что `encode(decode(s)) == s` — иначе одно объявление открывалось бы
  по бесконечному числу адресов;
* публичный id бывает из одних цифр: такую строку ручки API сначала пробуют как
  публичный id (`resolve`), и только если объявления нет — как число;
* числовой id в ручках API пока тоже принимается: старые ссылки и внешний
  мобильный разработчик (сайт делает 301 на новую ссылку; отключить через
  60 дней — план ID-4).
* позже — токен+слаг на группу машины (план ID-2C), Sqids тогда уйдут в 301.
"""

from __future__ import annotations

from functools import lru_cache
from typing import NamedTuple, Sequence

from sqids import Sqids
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Listing

MIN_LENGTH = 6
# Больше миллиарда объявлений не будет; защита от переполнения INTEGER в запросе.
MAX_ID = 2**31 - 1


@lru_cache(maxsize=4)
def _coder(alphabet: str) -> Sqids:
    return Sqids(alphabet=alphabet, min_length=MIN_LENGTH)


def _alphabet() -> str:
    return get_settings().public_id_alphabet


def encode(listing_id: int) -> str | None:
    """Публичный id объявления; None — выключено (пустой алфавит)."""
    alphabet = _alphabet()
    return _coder(alphabet).encode([listing_id]) if alphabet else None


def _canonical(text: str) -> int | None:
    """id по каноничной записи Sqids; None — не она (или публичный id выключен)."""
    alphabet = _alphabet()
    if not alphabet or not text:
        return None
    coder = _coder(alphabet)
    try:
        numbers = coder.decode(text)
    except ValueError:
        return None
    if len(numbers) != 1 or not 0 < numbers[0] <= MAX_ID:
        return None
    return numbers[0] if coder.encode(numbers) == text else None


def _number(text: str) -> int | None:
    if not text.isdigit():
        return None
    value = int(text)
    return value if 0 < value <= MAX_ID else None


def decode(ref: str | int) -> int | None:
    """id объявления по ссылке без базы: строка из цифр — число, иначе публичный id.
    Для адресов и `?ids=` — `resolve`/`resolve_many`: публичный id тоже бывает из одних
    цифр (в алфавите Sqids есть цифры), различить их можно только по базе."""
    text = str(ref).strip()
    if text.isdigit():
        return _number(text)
    return _canonical(text)


class Ref(NamedTuple):
    """Разобранная ссылка: id объявления и «пришло числом из базы» (не публичным id)."""

    id: int
    numeric: bool


def resolve_many(session: Session, refs: Sequence[str | int]) -> list[Ref | None]:
    """Ссылки на объявления: публичный id или число. None — не наше.

    Строка из цифр, которая к тому же каноничный Sqids (`731606`), — публичный id,
    если такое объявление есть; иначе — номер из базы (задача 97, ревью 01.12.2026).
    Иначе объявление с таким публичным id открывалось бы как чужое по номеру."""
    texts = [str(ref).strip() for ref in refs]
    sqid = {t: _canonical(t) for t in texts if t.isdigit() and len(t) >= MIN_LENGTH}
    wanted = {v for v in sqid.values() if v is not None}
    existing = set(session.scalars(select(Listing.id).where(Listing.id.in_(wanted)))) if wanted else set()
    out: list[Ref | None] = []
    for text in texts:
        if not text.isdigit():
            value = _canonical(text)
            out.append(Ref(value, False) if value is not None else None)
            continue
        as_sqid, as_number = sqid.get(text), _number(text)
        if as_sqid is not None and as_sqid in existing:
            out.append(Ref(as_sqid, False))
        elif as_number is not None:
            out.append(Ref(as_number, True))
        else:
            out.append(Ref(as_sqid, False) if as_sqid is not None else None)
    return out


def resolve(session: Session, ref: str | int) -> Ref | None:
    return resolve_many(session, [ref])[0]
