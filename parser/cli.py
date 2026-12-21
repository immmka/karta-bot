# CLI и общие функции запуска парсера.
import argparse
import itertools
import logging
import os
import sys
from typing import Iterable, Iterator

from .dedupe import Deduper
from .filters import filter_venue
from .http import CaptchaBlocked, RobotsDisallowed
from .normalize import Venue, truncate
from .sinks.sheets import BATCH_SIZE, SheetsSink

logger = logging.getLogger(__name__)

VALID_SOURCES = ("restoclub", "telegram")


def parse_sources(source: str | Iterable[str] | None = "all") -> list[str]:
    if source is None:
        return list(VALID_SOURCES)
    if not isinstance(source, str):
        result: list[str] = []
        for part in source:
            result.extend(parse_sources(part))
        return list(dict.fromkeys(result))
    value = source.strip().lower()
    if not value or value == "all":
        return list(VALID_SOURCES)
    parts = [part.strip() for part in value.replace(" ", ",").split(",") if part.strip()]
    result = []
    for part in parts:
        if part == "all":
            for name in VALID_SOURCES:
                if name not in result:
                    result.append(name)
        elif part in VALID_SOURCES and part not in result:
            result.append(part)
        else:
            logger.warning("Неизвестный источник пропущен: %s", part)
    return result or list(VALID_SOURCES)


def new_stats() -> dict:
    return {
        "scanned": 0,
        "accepted": 0,
        "filtered": 0,
        "duplicates": 0,
        "reasons": {},
        "categories": {},
        "sources": {},
    }


def _inc(mapping: dict, key: str, amount: int = 1) -> None:
    mapping[key] = mapping.get(key, 0) + amount


def recount_accepted(stats: dict, venues: Iterable[Venue]) -> dict:
    """Пересчитывает итоги и категории только по прошедшим фильтры/дедуп записям."""
    passed = list(venues)
    categories: dict[str, int] = {}
    for venue in passed:
        _inc(categories, venue.category or "без категории")
    stats["accepted"] = len(passed)
    stats["categories"] = categories
    return stats


def _iter_source(src: str, since_days: int | None) -> Iterator[Venue]:
    if src == "restoclub":
        from .sources import restoclub

        return restoclub.iter_venues(since_days=since_days)
    if src == "telegram":
        from .sources import telegram

        return telegram.iter_venues(since_days=since_days)
    return iter(())


def collect(
    source: str | Iterable[str] = "all",
    limit: int | None = None,
    since_days: int | None = None,
    dedupe: Deduper | None = None,
    stats: dict | None = None,
) -> Iterator[Venue]:
    """Потоково отдаёт отфильтрованные и уникальные заведения."""
    stats = stats if stats is not None else new_stats()
    dedupe = dedupe if dedupe is not None else Deduper()
    max_count = limit if limit and limit > 0 else None
    accepted = 0

    for src in parse_sources(source):
        try:
            iterator = _iter_source(src, since_days)
            for venue in iterator:
                stats["scanned"] += 1
                _inc(stats["sources"], src)
                ok, reason = filter_venue(venue)
                if not ok:
                    stats["filtered"] += 1
                    _inc(stats["reasons"], reason)
                    continue
                if not dedupe.add(venue.name, venue.address):
                    stats["duplicates"] += 1
                    continue
                stats["accepted"] += 1
                _inc(stats["categories"], venue.category)
                yield venue
                accepted += 1
                if max_count is not None and accepted >= max_count:
                    return
        except (CaptchaBlocked, RobotsDisallowed) as exc:
            logger.warning("Источник %s остановлен: %s", src, exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Источник %s: ошибка: %s", src, exc)


def _deduper_for_sink(sink: SheetsSink, graceful: bool) -> Deduper:
    try:
        return sink.existing_deduper()
    except Exception as exc:  # noqa: BLE001
        if not graceful:
            raise
        logger.warning(
            "Не удалось свериться с таблицей (%s); дедуп только внутри партии", exc
        )
        return Deduper()


def collect_for_preview(
    source: str | Iterable[str] = "all",
    limit: int | None = None,
    since_days: int | None = None,
    stats: dict | None = None,
) -> tuple[list[Venue], dict]:
    """Собирает партию для превью в боте/планировщике (по умолчанию до 50 записей)."""
    stats = stats if stats is not None else new_stats()
    sink = SheetsSink()
    dedupe = _deduper_for_sink(sink, graceful=True)
    venues = list(
        itertools.islice(
            collect(source=source, limit=limit, since_days=since_days, dedupe=dedupe, stats=stats),
            limit if limit and limit > 0 else None,
        )
    )
    recount_accepted(stats, venues)
    return venues, stats


def append_venues(venues: Iterable[Venue], sink: SheetsSink | None = None) -> int:
    sink = sink or SheetsSink()
    return sink.append(venues)


def format_venue_lines(venues: Iterable[Venue], start: int = 1) -> list[str]:
    lines: list[str] = []
    for index, venue in enumerate(venues, start=start):
        lines.append(f"{index}. {venue.name} — {venue.category}")
        lines.append(f"   {venue.address}")
        extra: list[str] = []
        if venue.phone:
            extra.append(f"тел: {venue.phone}")
        if venue.notes:
            extra.append(truncate(venue.notes, 120))
        if extra:
            lines.append(f"   {' | '.join(extra)}")
    return lines


def format_stats(stats: dict) -> str:
    categories = ", ".join(
        f"{name}: {count}" for name, count in sorted(stats.get("categories", {}).items())
    ) or "—"
    reasons = ", ".join(
        f"{name}: {count}" for name, count in sorted(stats.get("reasons", {}).items())
    ) or "—"
    return (
        f"📊 Просмотрено: {stats.get('scanned', 0)}, прошло: {stats.get('accepted', 0)}, "
        f"дублей: {stats.get('duplicates', 0)}, отфильтровано: {stats.get('filtered', 0)}\n"
        f"Категории: {categories}\n"
        f"Причины фильтра: {reasons}"
    )


def chunk_text(lines: Iterable[str], max_len: int = 3900) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in lines:
        line = str(line)
        if len(line) > max_len:
            if current:
                chunks.append(current)
                current = ""
            for pos in range(0, len(line), max_len):
                chunks.append(line[pos : pos + max_len])
            continue
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > max_len and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [""]


def format_preview(
    venues: Iterable[Venue],
    stats: dict | None = None,
    title: str | None = None,
) -> list[str]:
    venues = list(venues)
    lines: list[str] = []
    if title:
        lines.append(title)
    if stats is not None:
        preview_stats = recount_accepted(dict(stats), venues)
        lines.extend(format_stats(preview_stats).splitlines())
    lines.append("")
    if venues:
        lines.extend(format_venue_lines(venues))
    else:
        lines.append("Нет новых заведений после фильтров и дедупа.")
    return chunk_text(lines)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=logging.INFO,
        stream=sys.stderr,
    )
    parser = argparse.ArgumentParser(description="Парсер заведений karta-bot")
    parser.add_argument(
        "--source",
        choices=("restoclub", "telegram", "all"),
        default="all",
        help="Источник данных",
    )
    dry_group = parser.add_mutually_exclusive_group()
    dry_group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Только показать превью (по умолчанию)",
    )
    dry_group.add_argument(
        "--no-dry-run",
        dest="dry_run",
        action="store_false",
        help="Записать найденное в Google Таблицу",
    )
    parser.set_defaults(dry_run=True)
    parser.add_argument(
        "--limit",
        type=int,
        default=int(os.getenv("PARSER_LIMIT", "50") or "50"),
        help="Максимум записей (0 — без ограничения)",
    )
    parser.add_argument(
        "--since",
        type=int,
        default=None,
        metavar="DAYS",
        help="Брать сообщения Telegram не старше DAYS дней",
    )
    args = parser.parse_args(argv)

    limit = args.limit if args.limit and args.limit > 0 else None
    since_days = args.since if args.since and args.since > 0 else None
    stats = new_stats()
    sink = SheetsSink()
    dedupe = _deduper_for_sink(sink, graceful=args.dry_run)

    total_shown = 0
    total_written = 0
    batch: list[Venue] = []
    printed_any = False

    def flush(records: list[Venue]) -> None:
        nonlocal total_shown, total_written, printed_any
        if not records:
            return
        if args.dry_run:
            if printed_any:
                print()
            lines = [f"--- Партия (записей: {len(records)}) ---"]
            lines.extend(format_venue_lines(records, start=total_shown + 1))
            for chunk in chunk_text(lines):
                print(chunk)
            printed_any = True
            total_shown += len(records)
        else:
            added = sink.append(records)
            total_written += added
            logger.info("Записано в таблицу: %s", added)

    try:
        for venue in collect(
            source=args.source,
            limit=limit,
            since_days=since_days,
            dedupe=dedupe,
            stats=stats,
        ):
            batch.append(venue)
            if len(batch) >= BATCH_SIZE:
                flush(batch)
                batch = []
        flush(batch)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Ошибка парсера: %s", exc)
        return 1

    if args.dry_run and not printed_any:
        print("Нет новых заведений после фильтров и дедупа.")
    print()
    print(format_stats(stats))
    if not args.dry_run:
        print(f"Записано строк: {total_written}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
