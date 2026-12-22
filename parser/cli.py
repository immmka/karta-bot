# CLI и общие функции запуска парсера.
import argparse
import itertools
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

import requests

from .dedupe import Deduper
from .filters import filter_venue
from .http import CaptchaBlocked, RobotsDisallowed
from .normalize import Venue, clean_text, truncate
from .sinks.sheets import BATCH_SIZE, SheetsSink

logger = logging.getLogger(__name__)

VALID_SOURCES = ("restoclub", "telegram")
STATE_PATH = Path(__file__).resolve().parent / "state.json"
BACKFILL_SAMPLE_LIMIT = 10
DEFAULT_PROGRESS_EVERY = 10
DEFAULT_PAUSE = 1.5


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


def _deduper_for_sink(sink: SheetsSink, graceful: bool, pause: float = 0.0) -> Deduper:
    try:
        return sink.existing_deduper(pause=pause)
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


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_source_state(src: str) -> dict:
    if src == "restoclub":
        return {
            "next_url_index": 0,
            "next_page": 1,
            "last_page": 0,
            "done": False,
        }
    if src == "telegram":
        return {
            "next_channel_index": 0,
            "before": None,
            "last_id": None,
            "channel": "",
            "done": False,
        }
    return {"done": False}


def _source_state(state: dict, src: str) -> dict:
    sources = state.setdefault("sources", {})
    entry = sources.get(src)
    if not isinstance(entry, dict):
        entry = _default_source_state(src)
        sources[src] = entry
    else:
        for key, value in _default_source_state(src).items():
            entry.setdefault(key, value)
    return entry


def _load_state(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось прочитать чекпоинт %s: %s", path, exc)
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("Чекпоинт %s повреждён: %s", path, exc)
        return None
    if not isinstance(data, dict):
        logger.warning("Чекпоинт %s имеет неверный формат", path)
        return None
    return data


def _save_state(state: dict, path: Path) -> None:
    state["updated_at"] = _now_iso()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось сохранить чекпоинт %s: %s", path, exc)


def _progress_line(stats: dict, batches: int, written: int, pages: int) -> str:
    return (
        f"📈 Backfill: страниц={pages}, пачек={batches}, "
        f"просмотрено={stats.get('scanned', 0)}, прошло={stats.get('accepted', 0)}, "
        f"дублей={stats.get('duplicates', 0)}, отфильтровано={stats.get('filtered', 0)}, "
        f"записано={written}"
    )


def _notify_progress(text: str) -> None:
    chat_value = os.getenv("PARSER_PROGRESS_CHAT", "").strip()
    token = os.getenv("TELEGRAM_TOKEN", "").strip()
    if not chat_value or not token:
        return
    chat_ids = [part.strip() for part in chat_value.split(",") if part.strip()]
    for chat_id in chat_ids:
        try:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text[:4000]},
                timeout=10,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Не удалось отправить прогресс в Telegram: %s", type(exc).__name__
            )


def _advance_checkpoint(src: str, entry: dict, event: dict) -> None:
    if src == "restoclub":
        page = int(event.get("page") or entry.get("next_page") or 1)
        url_index = int(event.get("url_index") or 0)
        entry["last_page"] = page
        entry["last_url"] = event.get("url") or ""
        if event.get("done"):
            entry["done"] = True
            entry["next_url_index"] = url_index + 1
            entry["next_page"] = 1
        elif event.get("has_next"):
            entry["next_url_index"] = url_index
            entry["next_page"] = page + 1
        else:
            entry["next_url_index"] = url_index + 1
            entry["next_page"] = 1
    elif src == "telegram":
        ci = int(event.get("channel_index") or 0)
        last_id = event.get("last_id")
        entry["channel"] = event.get("channel") or entry.get("channel") or ""
        if event.get("channel_done"):
            entry["next_channel_index"] = ci + 1
            entry["before"] = None
            entry["last_id"] = None
        else:
            entry["next_channel_index"] = ci
            entry["before"] = last_id
            entry["last_id"] = last_id
        if event.get("done"):
            entry["done"] = True


def _run_backfill(args, sink: SheetsSink | None = None, emit=None) -> int:
    """Полный обход с пагинацией, чекпоинтами, паузами и записью пачками."""
    if emit is None:
        emit = print
    source_arg = getattr(args, "source", "all")
    sources = parse_sources(source_arg)
    dry_run = bool(getattr(args, "dry_run", True))
    resume = bool(getattr(args, "resume", False))

    try:
        batch_size = int(getattr(args, "batch", BATCH_SIZE) or BATCH_SIZE)
    except (TypeError, ValueError):
        batch_size = BATCH_SIZE
    if batch_size <= 0:
        batch_size = BATCH_SIZE

    raw_pause = getattr(args, "pause", DEFAULT_PAUSE)
    try:
        pause = max(0.0, float(DEFAULT_PAUSE if raw_pause is None else raw_pause))
    except (TypeError, ValueError):
        pause = DEFAULT_PAUSE

    raw_max_pages = getattr(args, "max_pages", None)
    try:
        max_pages = int(raw_max_pages) if raw_max_pages is not None else None
    except (TypeError, ValueError):
        max_pages = None
    if max_pages is not None and max_pages <= 0:
        max_pages = None

    raw_progress = getattr(args, "progress_every", DEFAULT_PROGRESS_EVERY)
    try:
        progress_every = int(DEFAULT_PROGRESS_EVERY if raw_progress is None else raw_progress)
    except (TypeError, ValueError):
        progress_every = DEFAULT_PROGRESS_EVERY
    if progress_every < 0:
        progress_every = 0

    raw_since = getattr(args, "since", None)
    try:
        since_days = int(raw_since) if raw_since is not None else None
    except (TypeError, ValueError):
        since_days = None
    if since_days is not None and since_days <= 0:
        since_days = None

    raw_limit = getattr(args, "limit", None)
    limit = None
    if raw_limit is not None:
        try:
            limit_value = int(raw_limit)
        except (TypeError, ValueError):
            limit_value = 0
        if limit_value > 0:
            limit = limit_value

    state_path = STATE_PATH
    state = _load_state(state_path) if resume else None
    if resume and state is not None:
        if state.get("dry_run") != dry_run:
            logger.warning(
                "Чекпоинт %s относится к другому режиму (dry_run=%s), начинаю заново",
                state_path, state.get("dry_run"),
            )
            state = None
        else:
            saved_source = state.get("requested_source") or state.get("source")
            if parse_sources(saved_source) != sources:
                logger.warning(
                    "Чекпоинт %s для другого источника (%s), начинаю заново",
                    state_path, saved_source,
                )
                state = None

    if state is None:
        state = {
            "source": ",".join(sources),
            "requested_source": source_arg,
            "dry_run": dry_run,
            "sources": {src: _default_source_state(src) for src in sources},
            "stats": new_stats(),
        }
    else:
        state["source"] = ",".join(sources)
        state["requested_source"] = source_arg
        state["dry_run"] = dry_run
        if not isinstance(state.get("stats"), dict):
            state["stats"] = new_stats()
        for key, value in new_stats().items():
            state["stats"].setdefault(key, value)
        for src in sources:
            _source_state(state, src)
    stats = state["stats"]

    try:
        sink = sink or SheetsSink()
        dedupe = _deduper_for_sink(sink, graceful=dry_run, pause=pause)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Backfill: не удалось подготовить дедуп: %s", exc)
        return 1

    pages = 0
    batches = 0
    written = 0
    accepted_run = 0
    failed = False
    limit_hit = False
    batch: list[Venue] = []
    samples: list[Venue] = []

    def flush_batch() -> None:
        nonlocal batch, batches, written
        if not batch:
            return
        records = batch
        batch = []
        if not dry_run:
            added = sink.append(records, batch_size=batch_size, pause=pause)
            written += int(added or 0)
        batches += 1
        if progress_every > 0 and batches % progress_every == 0:
            line = _progress_line(stats, batches, written, pages)
            logger.info("%s", line)
            _notify_progress(line)

    def handle_venue(venue: Venue, src: str) -> None:
        nonlocal batch, accepted_run
        stats["scanned"] += 1
        _inc(stats["sources"], src)
        ok, reason = filter_venue(venue)
        if not ok:
            stats["filtered"] += 1
            _inc(stats["reasons"], reason)
            return
        if not dedupe.add(venue.name, venue.address):
            stats["duplicates"] += 1
            return
        stats["accepted"] += 1
        accepted_run += 1
        _inc(stats["categories"], venue.category)
        if len(samples) < BACKFILL_SAMPLE_LIMIT:
            samples.append(venue)
        batch.append(venue)
        if len(batch) >= batch_size:
            flush_batch()

    for src in sources:
        if limit_hit:
            break
        if max_pages is not None and pages >= max_pages:
            break
        entry = _source_state(state, src)
        if resume and entry.get("done"):
            logger.info("Backfill %s: источник уже завершён в чекпоинте, пропускаю", src)
            continue
        remaining = max_pages - pages if max_pages is not None else None
        if remaining is not None and remaining <= 0:
            break
        try:
            if src == "restoclub":
                from .sources import restoclub

                events = restoclub.iter_backfill_pages(
                    start_url_index=int(entry.get("next_url_index", 0) or 0),
                    start_page=int(entry.get("next_page", 1) or 1),
                    max_pages=remaining,
                    pause=pause,
                )
            elif src == "telegram":
                from .sources import telegram

                events = telegram.iter_backfill_pages(
                    start_channel_index=int(entry.get("next_channel_index", 0) or 0),
                    before=entry.get("before"),
                    max_pages=remaining,
                    pause=pause,
                    since_days=since_days,
                )
            else:
                continue

            for event in events:
                pages += 1
                for venue in event.get("venues") or ():
                    handle_venue(venue, src)
                    if limit is not None and accepted_run >= limit:
                        limit_hit = True
                        break
                flush_batch()
                if limit_hit:
                    logger.info(
                        "Backfill: достигнут лимит записей (%s); чекпоинт страницы не сдвинут",
                        limit,
                    )
                    state["stats"] = stats
                    _save_state(state, state_path)
                    break
                _advance_checkpoint(src, entry, event)
                if event.get("done"):
                    entry["done"] = True
                state["stats"] = stats
                _save_state(state, state_path)
                if max_pages is not None and pages >= max_pages:
                    break
        except (CaptchaBlocked, RobotsDisallowed) as exc:
            logger.warning("Backfill %s остановлен: %s", src, exc)
            failed = True
        except Exception as exc:  # noqa: BLE001
            logger.exception("Backfill %s: ошибка: %s", src, exc)
            failed = True
        if limit_hit:
            break

    if not failed:
        state["stats"] = stats
        _save_state(state, state_path)

    emit("")
    emit(format_stats(stats))
    mode = (
        "dry-run (запись не выполнялась)"
        if dry_run
        else f"записано строк: {written}"
    )
    emit(
        f"Backfill {','.join(sources)}: страниц={pages}, пачек={batches}, "
        f"{mode}, чекпоинт={state_path}"
    )
    if samples:
        emit("Примеры:")
        for line in format_venue_lines(samples):
            emit(line)
    else:
        emit("Нет новых заведений после фильтров и дедупа.")
    _notify_progress(
        "\n".join(
            [
                format_stats(stats),
                f"Backfill {','.join(sources)}: страниц={pages}, пачек={batches}, {mode}",
            ]
        )
    )
    return 1 if failed else 0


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
        default=None,
        help=(
            "Максимум записей (0 — без ограничения; по умолчанию "
            "PARSER_LIMIT/50, в --backfill без лимита)"
        ),
    )
    parser.add_argument(
        "--since",
        type=int,
        default=None,
        metavar="DAYS",
        help="Брать сообщения Telegram не старше DAYS дней",
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Полный обход с пагинацией, чекпоинтами и записью пачками",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Продолжить backfill из parser/state.json",
    )
    parser.add_argument(
        "--batch",
        type=int,
        default=BATCH_SIZE,
        metavar="N",
        help=f"Размер пачки (по умолчанию {BATCH_SIZE})",
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=DEFAULT_PAUSE,
        metavar="SEC",
        help=f"Пауза между запросами и пачками (по умолчанию {DEFAULT_PAUSE})",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        metavar="N",
        help="Максимум страниц за запуск backfill",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=DEFAULT_PROGRESS_EVERY,
        metavar="N",
        help=(
            f"Лог прогресса каждые N пачек (по умолчанию {DEFAULT_PROGRESS_EVERY}, "
            "0 — выкл.)"
        ),
    )
    args = parser.parse_args(argv)

    if args.backfill or args.resume:
        return _run_backfill(args, sink=SheetsSink())

    if args.limit is None:
        try:
            args.limit = int(os.getenv("PARSER_LIMIT", "50") or "50")
        except ValueError:
            args.limit = 50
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
