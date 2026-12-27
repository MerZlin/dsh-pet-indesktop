"""Calendar excerpts from already-authorized user text; no storage or model access."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from hashlib import sha256

SCALES = ("day", "week", "month")


@dataclass(frozen=True, slots=True)
class Source:
    key: str
    at: datetime
    text: str


@dataclass(frozen=True, slots=True)
class Excerpt:
    key: str
    text: str


@dataclass(frozen=True, slots=True)
class Bucket:
    period: str
    bucket: str
    entries: tuple[Excerpt, ...]


def _period_start(day: date, scale: str) -> date:
    if scale == "day":
        return day
    if scale == "week":
        return day - timedelta(days=day.weekday())
    if scale == "month":
        return day.replace(day=1)
    raise ValueError(f"unknown calendar scale: {scale}")


def _local(moment: datetime, local_tz: tzinfo | None) -> datetime:
    if moment.utcoffset() is not None:
        return moment.astimezone(local_tz)
    return moment.replace(tzinfo=local_tz or datetime.now().astimezone().tzinfo)


def period_of(moment: datetime, scale: str, *, local_tz: tzinfo | None = None) -> tuple[datetime, datetime]:
    """Return the half-open local calendar interval; explicit zones are useful for replay."""
    local = _local(moment, local_tz)
    day = _period_start(local.date(), scale)
    if scale == "day":
        end = day + timedelta(days=1)
    elif scale == "week":
        end = day + timedelta(days=7)
    else:
        end = (day + timedelta(days=32)).replace(day=1)
    return datetime.combine(day, time.min, local.tzinfo), datetime.combine(end, time.min, local.tzinfo)


def _calendar(day: date) -> tuple[tuple[str, str], ...]:
    def label(scale: str) -> str:
        start = _period_start(day, scale)
        if scale == "week":
            iso = start.isocalendar()
            return f"{iso.year:04d}-W{iso.week:02d}"
        return start.isoformat()[:7] if scale == "month" else start.isoformat()
    return tuple((scale, label(scale)) for scale in SCALES)


def calendar_periods(moment: datetime, *, local_tz: tzinfo | None = None) -> tuple[tuple[str, str], ...]:
    return _calendar(_local(moment, local_tz).date())


def build_digest(
    sources: Iterable[Source], *, max_items: int = 36, max_bytes: int = 6144,
    excerpt_bytes: int = 384, bucket_date: Callable[[datetime], date] = datetime.date,
) -> tuple[Bucket, ...]:
    """Newest sources first, with a common budget for emitted UTF-8 text and entries."""
    if any(type(limit) is not int or limit < 0 for limit in (max_items, max_bytes, excerpt_bytes)):
        raise ValueError("digest budget must use non-negative integers")
    if not (max_items and max_bytes and excerpt_bytes):
        return ()

    ordered = []
    keys = set()
    for source in sources:
        if not source.key or source.key in keys:
            raise ValueError("duplicate or empty digest source key")
        keys.add(source.key)
        if source.at.utcoffset() is None:
            raise ValueError("digest source requires a timezone")
        if source.text.strip():
            ordered.append((source.at.astimezone(timezone.utc), source.key, source.text))
    ordered.sort(reverse=True)

    buckets: dict[tuple[str, str], list[Excerpt]] = {}
    for at, key, text in ordered:
        prefix = text[:excerpt_bytes].encode("utf-8")[:excerpt_bytes]
        for bucket in _calendar(bucket_date(at)):
            excerpt = prefix[:max_bytes].decode("utf-8", errors="ignore")
            if not excerpt.strip():
                break
            buckets.setdefault(bucket, []).append(Excerpt(key, excerpt))
            max_items -= 1
            max_bytes -= len(excerpt.encode("utf-8"))
            if not max_items or not max_bytes:
                break
        if not max_items or not max_bytes:
            break
    return tuple(Bucket(period, bucket, tuple(entries))
                 for (period, bucket), entries in buckets.items())


@dataclass(frozen=True, slots=True)
class Candidate:
    key: str
    at: datetime
    text: str
    periods: tuple[tuple[str, str], ...]
    digest: str | None = None


@dataclass(frozen=True, slots=True)
class SelectedExcerpt:
    key: str
    text: str
    periods: tuple[tuple[str, str], ...]
    truncated: bool = False


def _group_candidates(candidates: Iterable[Candidate]) -> list[tuple[SelectedExcerpt, dict[str, datetime]]]:
    keys: dict[str, tuple[str, str]] = {}
    digests: dict[str, str] = {}
    conflict_keys: set[str] = set()
    conflict_digests: set[str] = set()
    valid = []
    for row in candidates:
        if (not isinstance(row, Candidate) or not isinstance(row.key, str) or not row.key.strip()
                or not isinstance(row.text, str) or not row.text.strip()
                or not isinstance(row.at, datetime) or row.at.utcoffset() is None
                or (row.digest is not None and (not isinstance(row.digest, str) or not row.digest))
                or not isinstance(row.periods, tuple) or not row.periods):
            continue
        if any(not isinstance(pair, tuple) or len(pair) != 2 or pair[0] not in SCALES
               or not isinstance(pair[1], str) or not pair[1].strip() for pair in row.periods):
            continue
        try:
            content_hash = sha256(row.text.encode('utf-8')).hexdigest()
        except UnicodeEncodeError:
            continue
        declared = row.digest or content_hash
        if keys.setdefault(row.key, (content_hash, declared)) != (content_hash, declared):
            conflict_keys.add(row.key)
        if digests.setdefault(declared, content_hash) != content_hash:
            conflict_digests.add(declared)
        valid.append((row, declared, content_hash))
    valid.sort(key=lambda item: (item[0].at.astimezone(timezone.utc), item[0].key), reverse=True)
    groups: dict[str, tuple[Candidate, set[tuple[str, str]], dict[str, datetime]]] = {}
    for row, declared, content_hash in valid:
        if row.key not in conflict_keys and declared not in conflict_digests:
            _, labels, latest = groups.setdefault(content_hash, (row, set(), {}))
            labels.update(row.periods)
            for scale, _ in row.periods:
                latest.setdefault(scale, row.at)
    return [(SelectedExcerpt(row.key, row.text,
                             tuple(sorted(labels, key=lambda label: (SCALES.index(label[0]), label[1])))), latest)
            for row, labels, latest in groups.values()]


def _select_order(rows: list[tuple[SelectedExcerpt, dict[str, datetime]]], max_items: int,
                  quotas: dict[str, int]) -> list[SelectedExcerpt]:
    chosen: dict[str, SelectedExcerpt] = {}
    charged = dict.fromkeys(SCALES, 0)
    for scale in SCALES:
        if not quotas[scale]:
            continue
        best = max(((row, latest[scale]) for row, latest in rows if scale in latest),
                   key=lambda item: (item[1].astimezone(timezone.utc), item[0].key), default=None)
        first = best[0] if best is not None else None
        if first is not None and first.key not in chosen:
            chosen[first.key] = first
            charged[scale] += 1
            if len(chosen) == max_items:
                return list(chosen.values())
    for row, _ in rows:
        if row.key in chosen:
            continue
        for scale, _ in row.periods:
            if charged[scale] < quotas[scale]:
                chosen[row.key] = row
                charged[scale] += 1
                break
        if len(chosen) == max_items:
            break
    return list(chosen.values())


def _text_bytes(row: SelectedExcerpt) -> int:
    return len(row.text.encode('utf-8'))


def _fit_excerpt(row: SelectedExcerpt, budget: int, measure: Callable[[SelectedExcerpt], int],
                 truncate: bool) -> SelectedExcerpt | None:
    if measure(row) <= budget:
        return row
    if not truncate:
        return None
    lo, hi, best = 0, len(row.text) - 1, None
    while lo <= hi:
        middle = (lo + hi) // 2
        clipped = SelectedExcerpt(row.key, row.text[:middle] + '…', row.periods, True)
        if measure(clipped) <= budget:
            best = clipped
            lo = middle + 1
        else:
            hi = middle - 1
    return best


def select_scales(
    candidates: Iterable[Candidate], *, max_items: int, max_bytes: int,
    quotas: dict[str, int] | None = None, measure: Callable[[SelectedExcerpt], int] = _text_bytes,
    truncate: bool = True,
) -> tuple[SelectedExcerpt, ...]:
    """Reserve the latest nonempty day, week and month in order, then fill by recency.

    One body can satisfy several reservations; its pointer and tags are not synthesized.
    The default budget is UTF-8 body bytes. Callers can supply an additive cost including
    their framing/escaping (monotonic in excerpt length), or character cost for legacy chat.
    ``truncate=False`` selects only rows that fit whole and skips the others in that same
    priority order; a caller whose text is signed over its exact bytes must use it, because
    a clipped body can never verify.
    """
    if type(max_bytes) is not int or type(max_items) is not int or min(max_items, max_bytes) < 1:
        return ()
    if quotas is not None and not isinstance(quotas, dict):
        return ()
    limits = dict.fromkeys(SCALES, max_items) if quotas is None else {
        scale: quotas.get(scale, 0) for scale in SCALES}
    if any(type(value) is not int or value < 0 for value in limits.values()):
        return ()
    ordered = _select_order(_group_candidates(candidates or ()), max_items, limits)
    if not ordered:
        return ()
    remaining = max_bytes
    selected = []
    minimums = [min(measure(row), measure(SelectedExcerpt(row.key, '…', row.periods, True)))
                for row in ordered] if truncate else [0] * len(ordered)
    reserve = sum(minimums)
    for row, minimum in zip(ordered, minimums, strict=True):
        reserve -= minimum
        budget = remaining - reserve if minimum + reserve <= remaining else remaining
        entry = _fit_excerpt(row, budget, measure, truncate)
        if entry is not None:
            selected.append(entry)
            remaining -= measure(entry)
    return tuple(selected)
