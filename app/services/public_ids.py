"""Токен объявления: единственный id объявления, который видит мир (03.12.2026).

Сайт, публичное API, мобильное приложение и кнопки бота знают объявление только по
токену — `/car/k7Xq2pLm9Za`, `"id": "k7Xq2pLm9Za"`. Число из базы наружу не уходит.

Как устроен: id (целое) шифруется ключом `LISTING_TOKEN_KEY` — 64-битная сеть
Фейстеля, 8 раундов, функция раунда — HMAC-SHA256 от ключа. Это перестановка
2⁶⁴ значений: у каждого id один токен, обратно — только с ключом. Результат —
11 символов base62 (каноничная запись: ровно 11, без вариантов написания).

Почему не Sqids (было с 18.11): Sqids — перемешанный алфавит, не шифрование; лента
каждый день показывает тысячи пар «число ↔ код», по ним алфавит восстанавливается,
и базу снова можно перебирать подряд. С токеном без ключа ни соседний токен, ни
число не вывести; угадать существующий — шанс ~1 к 10¹⁴ на попытку.

Хранить ничего не нужно (токен вычисляется), колонки и миграции нет. **Ключ — секрет,
менять нельзя**: все выданные ссылки перестанут открываться. Боевое окружение без
ключа (или с ключом короче 16 символов) не стартует — `Settings.is_production` и валидатор
настроек; локально и в тестах пустой ключ — ключ разработки с предупреждением в логе.

Старые ссылки (`kind` = sqid | number): Sqids с 18.11 и числа — принимаются только
до `LEGACY_REFS_UNTIL` и с лимитом на IP (`services/numeric_links.py`), чтобы
пережили закладки, разосланные ссылки и избранное в браузерах; потом — 404.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from functools import lru_cache
from typing import NamedTuple, Sequence

from sqids import Sqids
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Listing

logger = logging.getLogger(__name__)

TOKEN_LENGTH = 11
_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_B62_INDEX = {ch: i for i, ch in enumerate(_B62)}
_ROUNDS = 8
_HALF = 0xFFFFFFFF
DEV_KEY = "dev-insecure-listing-token-key"
# Больше миллиарда объявлений не будет; защита от переполнения INTEGER в запросе.
MAX_ID = 2**31 - 1
# Sqids (старые ссылки 18.11–03.12): минимальная длина кода.
SQIDS_MIN_LENGTH = 6
# Только ASCII-цифры: `str.isdigit()` пропускает «²», «①», «٣», и `int()` на них падает
# (или, хуже, `int("٣") == 3` — второе написание того же числа).
_ASCII_DIGITS = re.compile(r"[0-9]+")


def is_ascii_digits(text: str) -> bool:
    """Строка из одних ASCII-цифр 0-9 (не `str.isdigit()`)."""
    return bool(_ASCII_DIGITS.fullmatch(text))


# --- токен -----------------------------------------------------------------------


@lru_cache(maxsize=4)
def _key_bytes(key: str) -> bytes:
    if not key:
        logger.warning("LISTING_TOKEN_KEY не задан — токены объявлений на ключе разработки (на проде задать!)")
        key = DEV_KEY
    return hashlib.sha256(f"listing-token:{key}".encode()).digest()


def _key() -> bytes:
    return _key_bytes(get_settings().listing_token_key)


def _round(key: bytes, index: int, half: int) -> int:
    digest = hmac.new(key, bytes([index]) + half.to_bytes(4, "big"), hashlib.sha256).digest()
    return int.from_bytes(digest[:4], "big")


def _encrypt(value: int, key: bytes) -> int:
    left, right = value >> 32, value & _HALF
    for index in range(_ROUNDS):
        left, right = right, left ^ _round(key, index, right)
    return (left << 32) | right


def _decrypt(value: int, key: bytes) -> int:
    left, right = value >> 32, value & _HALF
    for index in reversed(range(_ROUNDS)):
        left, right = right ^ _round(key, index, left), left
    return (left << 32) | right


def _to_b62(value: int) -> str:
    chars = []
    for _ in range(TOKEN_LENGTH):
        value, rest = divmod(value, 62)
        chars.append(_B62[rest])
    return "".join(reversed(chars))


def _from_b62(text: str) -> int | None:
    value = 0
    for ch in text:
        digit = _B62_INDEX.get(ch)
        if digit is None:
            return None
        value = value * 62 + digit
    return value if value < 2**64 else None


@lru_cache(maxsize=65536)
def _encode_cached(listing_id: int, key: bytes) -> str:
    return _to_b62(_encrypt(listing_id, key))


def encode(listing_id: int) -> str:
    """Токен объявления (11 символов)."""
    return _encode_cached(int(listing_id), _key())


def decode_token(text: str) -> int | None:
    """id по токену; None — не токен (чужая строка, неверный ключ, мусор)."""
    if len(text) != TOKEN_LENGTH:
        return None
    value = _from_b62(text)
    if value is None:
        return None
    listing_id = _decrypt(value, _key())
    return listing_id if 0 < listing_id <= MAX_ID else None


# --- старые ссылки: Sqids (18.11–03.12) и числа -------------------------------------


@lru_cache(maxsize=4)
def _sqids(alphabet: str) -> Sqids:
    return Sqids(alphabet=alphabet, min_length=SQIDS_MIN_LENGTH)


def _canonical_sqid(text: str) -> int | None:
    """id по каноничной записи Sqids; None — не она (или алфавит не задан). `decode`
    Sqids понимает и «чужие» строки — проверяем `encode(decode(s)) == s`."""
    alphabet = get_settings().public_id_alphabet
    if not alphabet or not text:
        return None
    coder = _sqids(alphabet)
    try:
        numbers = coder.decode(text)
    except ValueError:
        return None
    if len(numbers) != 1 or not 0 < numbers[0] <= MAX_ID:
        return None
    return numbers[0] if coder.encode(numbers) == text else None


def parse_number(text: str) -> int | None:
    """Старое число-id: ASCII-цифры в пределах INTEGER; иначе None."""
    if not is_ascii_digits(text):
        return None
    value = int(text)
    return value if 0 < value <= MAX_ID else None


class Ref(NamedTuple):
    """Разобранная ссылка: id объявления и вид — token | sqid | number."""

    id: int
    kind: str

    @property
    def legacy(self) -> bool:
        return self.kind != "token"


def resolve_many(session: Session, refs: Sequence[str | int]) -> list[Ref | None]:
    """Ссылки на объявления. None — не наше. Токен узнаётся без базы; старые виды —
    Sqids и число (решать, пускать ли их, — `numeric_links`).

    Sqids бывает из одних цифр (`731606`): такая строка — Sqids, если объявление есть,
    иначе — число (иначе объявление открывалось бы как чужое по номеру)."""
    texts = [str(ref).strip() for ref in refs]
    digit_sqid = {t: _canonical_sqid(t) for t in texts if is_ascii_digits(t) and len(t) >= SQIDS_MIN_LENGTH}
    wanted = {v for v in digit_sqid.values() if v is not None}
    existing = set(session.scalars(select(Listing.id).where(Listing.id.in_(wanted)))) if wanted else set()
    out: list[Ref | None] = []
    for text in texts:
        token = decode_token(text)
        if token is not None:
            out.append(Ref(token, "token"))
            continue
        if not is_ascii_digits(text):
            value = _canonical_sqid(text)
            out.append(Ref(value, "sqid") if value is not None else None)
            continue
        as_sqid, as_number = digit_sqid.get(text), parse_number(text)
        if as_sqid is not None and as_sqid in existing:
            out.append(Ref(as_sqid, "sqid"))
        elif as_number is not None:
            out.append(Ref(as_number, "number"))
        else:
            out.append(Ref(as_sqid, "sqid") if as_sqid is not None else None)
    return out


def resolve(session: Session, ref: str | int) -> Ref | None:
    return resolve_many(session, [ref])[0]
