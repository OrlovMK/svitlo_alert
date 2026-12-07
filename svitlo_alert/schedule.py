"""Отримання графіка з off.energy.mk.ua та розрахунок зон (зелена/жовта/червона).

Загальна схема роботи модуля:

1. `fetch_raw` робить три запити до API сайту (список черг, 48 півгодинних
   слотів доби, активні графіки) і повертає «сирий» словник.
2. `Snapshot.from_raw` перетворює сирі дані на зручну структуру: для кожної
   дати — тип відключення для кожної пари (черга, слот).
3. `Snapshot.timeline` будує для конкретної черги список слотів `Slot`
   з реальними датами/часом і кольором зони.
4. `next_change` знаходить у цьому списку найближчу зміну кольору —
   саме про неї бот і попереджає користувача.
5. `ScheduleService` тримає останній знімок у пам'яті, оновлює його з сайту
   та зберігає у файл-кеш, щоб після перезапуску бот одразу мав дані.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from pathlib import Path

import aiohttp

from .config import KYIV

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Адреси API сайту (додаються до SITE_URL з .env).
# ---------------------------------------------------------------------------
QUEUES_PATH = "/api/outage-queue/by-type/3"  # черги ГПВ (1.1, 1.2, ... 5.2)
TIME_SERIES_PATH = "/api/schedule/time-series"  # 48 півгодинних слотів доби
SCHEDULES_PATH = "/api/v2/schedule/active"  # активні графіки на сьогодні/завтра


class Zone(str, Enum):
    """Колір зони в графіку.

    Успадковано від str, щоб значення ("green", ...) можна було напряму
    зберігати в базу (таблиця sent) і порівнювати з рядками.
    """

    GREEN = "green"  # є світло
    YELLOW = "yellow"  # електропостачання можливе
    RED = "red"  # відключення (заплановане або актуальне)


# Відповідність типів з API кольорам на сайті (див. легенду під таблицею).
# Невідомі типи у day_slots трактуються як зелена зона.
ZONE_BY_TYPE = {
    "ENABLE": Zone.GREEN,  # «Є світло»
    "PROBABLY_OFF": Zone.YELLOW,  # «Електропостачання можливе»
    "OFF": Zone.RED,  # «Заплановане відключення»
    "SURE_OFF": Zone.RED,  # «Актуальне відключення»
}


@dataclass(frozen=True)
class Slot:
    """Один півгодинний проміжок графіка з конкретними датою та часом.

    start/end — aware datetime у часовому поясі Києва; end не входить у слот
    (проміжок [start, end)).
    """

    start: datetime
    end: datetime
    zone: Zone


@dataclass(frozen=True)
class Change:
    """Зміна кольору зони: о `at` зона `old` змінюється на `new`."""

    at: datetime
    old: Zone
    new: Zone


def _parse_time(value: str) -> time:
    """Розбирає час слоту з API, наприклад "07:30:00" -> time(7, 30)."""
    return time.fromisoformat(value)


def _parse_iso(value: str) -> datetime:
    """Розбирає дату-час з API у aware datetime.

    API повертає час в UTC із суфіксом "Z", який старі версії
    datetime.fromisoformat не розуміють, тому замінюємо його на "+00:00".
    """
    # "2026-11-24T22:00:00.000000Z" -> aware datetime
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass
class Snapshot:
    """Знімок даних із сайту на певний момент часу."""

    queues: dict[int, str]  # id черги -> назва ("4.1")
    time_series: list[tuple[int, time, time]]  # (id слоту, початок, кінець)
    days: dict[date, dict[tuple[int, int], str]]  # дата -> (черга, слот) -> тип
    fetched_at: datetime  # коли дані було отримано з сайту
    digest: str  # хеш графіків — щоб швидко зрозуміти, чи щось змінилося

    @classmethod
    def from_raw(cls, raw: dict) -> Snapshot:
        """Будує знімок із сирого словника (результат fetch_raw або вміст кешу)."""
        # Черги: беремо лише ті, що не позначені як видалені.
        queues = {
            q["id"]: q["name"]
            for q in raw["queues"]
            if not q.get("deleted")
        }
        # Слоти доби: сортуємо за часом початку, бо порядок id у API
        # не гарантує хронологічного порядку.
        time_series = sorted(
            (
                (t["id"], _parse_time(t["start"]), _parse_time(t["end"]))
                for t in raw["time_series"]
            ),
            key=lambda item: item[1],
        )
        # Графіки: для кожного визначаємо дату, на яку він діє, і заповнюємо
        # таблицю (черга, слот) -> тип відключення.
        days: dict[date, dict[tuple[int, int], str]] = {}
        for schedule in raw["schedules"]:
            # "from" приходить в UTC (напр. 22:00 попереднього дня), тому
            # переводимо в київський час, щоб отримати правильну дату.
            day = _parse_iso(schedule["from"]).astimezone(KYIV).date()
            cells = days.setdefault(day, {})
            # На одну дату може бути кілька графіків; вони накладаються.
            for item in schedule.get("series") or []:
                key = (item["outage_queue_id"], item["time_series_id"])
                # Як на сайті: SURE_OFF не перезаписується, інакше діє останній запис.
                if cells.get(key) != "SURE_OFF":
                    cells[key] = item["type"]
        # Хеш рахуємо лише по графіках (без fetched_at), щоб однакові дані
        # давали однаковий digest незалежно від часу запиту.
        digest = hashlib.sha256(
            json.dumps(raw["schedules"], sort_keys=True).encode()
        ).hexdigest()
        return cls(
            queues=queues,
            time_series=time_series,
            days=days,
            fetched_at=_parse_iso(raw["fetched_at"]),
            digest=digest,
        )

    def queue_name(self, queue_id: int) -> str:
        """Назва черги для показу користувачу ("4.1"); якщо невідома — "#id"."""
        return self.queues.get(queue_id, f"#{queue_id}")

    def day_slots(self, queue_id: int, day: date, *, missing_is_green: bool) -> list[Slot] | None:
        """Усі 48 слотів однієї доби для черги з кольором кожного.

        missing_is_green — що робити, якщо графіка на цю дату немає:
          True  — вважати всю добу зеленою (так поводиться сайт для сьогодні);
          False — повернути None (для завтра: графік ще не опубліковано).
        """
        cells = self.days.get(day)
        if cells is None:
            if not missing_is_green:
                return None
            cells = {}
        slots = []
        for ts_id, start, end in self.time_series:
            # Останній слот доби закінчується о 00:00 — це вже наступний день.
            end_day = day + timedelta(days=1) if end == time(0) else day
            # Слот без запису в графіку означає «є світло».
            type_ = cells.get((queue_id, ts_id), "ENABLE")
            slots.append(
                Slot(
                    start=datetime.combine(day, start, KYIV),
                    end=datetime.combine(end_day, end, KYIV),
                    zone=ZONE_BY_TYPE.get(type_, Zone.GREEN),
                )
            )
        return slots

    def timeline(self, queue_id: int, now: datetime) -> list[Slot]:
        """Слоти на сьогодні та (якщо вже опубліковано) на завтра.

        Завтрашні слоти потрібні, щоб увечері попередити про зміну зони
        одразу після півночі.
        """
        today = now.astimezone(KYIV).date()
        # Якщо графіка на сьогодні немає, сайт показує всю добу зеленою.
        slots = self.day_slots(queue_id, today, missing_is_green=True) or []
        # Завтрашній день враховуємо лише якщо графік на нього вже є.
        slots += self.day_slots(queue_id, today + timedelta(days=1), missing_is_green=False) or []
        return slots


def current_slot(slots: list[Slot], now: datetime) -> Slot | None:
    """Слот, у який потрапляє момент `now`, або None, якщо такого немає."""
    return next((s for s in slots if s.start <= now < s.end), None)


def next_change(slots: list[Slot], now: datetime) -> Change | None:
    """Найближча зміна кольору зони після поточного моменту.

    Від поточного слоту йдемо вперед і шукаємо перший слот іншого кольору.
    Якщо до кінця відомого графіка колір не змінюється, повертаємо None.
    """
    current = current_slot(slots, now)
    if current is None:
        return None
    for slot in slots[slots.index(current) + 1:]:
        if slot.zone != current.zone:
            return Change(at=slot.start, old=current.zone, new=slot.zone)
    return None


def merge_slots(slots: list[Slot]) -> list[Slot]:
    """Зливає сусідні слоти однакового кольору в інтервали.

    Наприклад, шість червоних півгодинок 18:00–21:00 стають одним
    інтервалом 18:00–21:00. Використовується для показу графіка в /status.
    """
    merged: list[Slot] = []
    for slot in slots:
        # Той самий колір і слот іде впритул до попереднього — подовжуємо його.
        if merged and merged[-1].zone == slot.zone and merged[-1].end == slot.start:
            merged[-1] = Slot(merged[-1].start, slot.end, slot.zone)
        else:
            merged.append(slot)
    return merged


async def fetch_raw(session: aiohttp.ClientSession, base_url: str) -> dict:
    """Завантажує з сайту все потрібне для Snapshot.

    Три запити виконуються паралельно. Результат — саме той словник, що
    зберігається у файл-кеш, тож його можна знову передати в Snapshot.from_raw.
    """

    async def get(path: str):
        async with session.get(base_url + path) as resp:
            # Помилка HTTP (4xx/5xx) — виняток; його обробляє refresh().
            resp.raise_for_status()
            # content_type=None: не перевіряти заголовок Content-Type,
            # бо сервер може віддавати JSON з іншим типом.
            return await resp.json(content_type=None)

    queues, time_series, schedules = await asyncio.gather(
        get(QUEUES_PATH), get(TIME_SERIES_PATH), get(SCHEDULES_PATH)
    )
    return {
        "fetched_at": datetime.now(KYIV).isoformat(),
        "queues": queues,
        "time_series": time_series,
        "schedules": schedules,
    }


class ScheduleService:
    """Зберігає останній знімок у пам'яті та у файлі-кеші.

    Інші частини бота читають актуальні дані через атрибут `snapshot`
    (None, доки графік не завантажено ні з кешу, ні з сайту).
    """

    def __init__(self, session: aiohttp.ClientSession, base_url: str, cache_path: Path):
        self._session = session
        self._base_url = base_url
        self._cache_path = cache_path
        # Замок не дає двом оновленням іти одночасно (наприклад, за розкладом
        # і після нового посту в каналі).
        self._lock = asyncio.Lock()
        self.snapshot: Snapshot | None = None

    def load_cache(self) -> None:
        """Завантажує знімок із файлу-кешу (викликається під час запуску).

        Дозволяє боту працювати з останніми відомими даними, навіть якщо
        сайт тимчасово недоступний.
        """
        if not self._cache_path.exists():
            return
        try:
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
            self.snapshot = Snapshot.from_raw(raw)
            log.info("Графік завантажено з кешу (%s)", self.snapshot.fetched_at)
        except Exception:
            # Пошкоджений кеш не критичний: дані підтягнуться з сайту.
            log.exception("Не вдалося прочитати кеш графіка")

    async def refresh(self, reason: str = "") -> bool:
        """Повертає True, якщо графік змінився.

        reason — причина оновлення, лише для журналу ("запуск", "за розкладом",
        "новий пост у каналі" тощо). У разі помилки старий знімок лишається.
        """
        async with self._lock:
            try:
                raw = await fetch_raw(self._session, self._base_url)
                snapshot = Snapshot.from_raw(raw)
            except Exception:
                log.exception("Не вдалося оновити графік з сайту")
                return False
            # Порівнюємо хеші, щоб у журналі було видно, чи графік змінився.
            changed = self.snapshot is None or self.snapshot.digest != snapshot.digest
            self.snapshot = snapshot
            # Зберігаємо сирі дані в кеш для наступного запуску.
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
            log.info(
                "Графік оновлено%s: %s",
                f" ({reason})" if reason else "",
                "є зміни" if changed else "без змін",
            )
            return changed
