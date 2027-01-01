"""A timeline is a set of events on a calendar.

This timeline is used to iterate over program runtime events, managing
the logic for interpreting recurring events for the Rain Bird controller.
"""

from __future__ import annotations

import calendar
import datetime
import functools
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from ical.iter import (
    LazySortableItem,
    MergedIterable,
    RecurIterable,
    RulesetIterable,
    SortableItem,
    SortableItemTimeline,
)
from ical.timespan import Timespan
from ical.types.recur import Frequency, Recur, Weekday, WeekdayValue

from .const import DayOfWeek, ProgramFrequency

__all__ = [
    "ProgramEvent",
    "ProgramId",
    "ProgramTimeline",
    "RecurringSeries",
    "recurring_timeline",
]

_LOGGER = logging.getLogger(__name__)

RRULE_WEEKDAY = {
    DayOfWeek.MONDAY: Weekday.MONDAY,
    DayOfWeek.TUESDAY: Weekday.TUESDAY,
    DayOfWeek.WEDNESDAY: Weekday.WEDNESDAY,
    DayOfWeek.THURSDAY: Weekday.THURSDAY,
    DayOfWeek.FRIDAY: Weekday.FRIDAY,
    DayOfWeek.SATURDAY: Weekday.SATURDAY,
    DayOfWeek.SUNDAY: Weekday.SUNDAY,
}


MAX_LETTER_PROGRAMS = 4


def format_program_name(program: int, *, numbered: bool = False) -> str:
    """Format a 0-based program index as 'PGM A'-'PGM D' or 1-based 'PGM N'."""
    if not numbered and 0 <= program < MAX_LETTER_PROGRAMS:
        return f"PGM {chr(ord('A') + program)}"
    return f"PGM {program + 1}"


@dataclass
class ProgramId:
    """An instance of a program event or zone."""

    program: int | None = None
    zone: int | None = None
    numbered: bool = False

    @property
    def name(self) -> str:
        """Name of the program or zone."""
        if self.program is None:
            return f"Zone {self.zone}" if self.zone is not None else "Unknown"
        name = format_program_name(self.program, numbered=self.numbered)
        if self.zone:
            return f"{name}: Zone {self.zone}"
        return name


@dataclass
class ProgramEvent:
    """An instance of a program event."""

    program_id: ProgramId
    start: datetime.datetime
    end: datetime.datetime
    rrule_str: str | None = None


class ProgramTimeline(SortableItemTimeline[ProgramEvent]):
    """A timeline of events in an irrigation program."""


@dataclass(frozen=True)
class RecurringSeries[T]:
    """A recurring series of items for timeline construction."""

    dtstart: datetime.datetime
    duration: datetime.timedelta
    recur: Recur
    factory: Callable[[datetime.datetime, datetime.datetime], T]
    exdates: Sequence[datetime.datetime] = ()


def _expand_series[T](
    series: RecurringSeries[T],
    tzinfo: datetime.tzinfo | None = None,
) -> Iterable[SortableItem[Timespan, T]]:
    """Expand a RecurringSeries into a seekable iterable of sortable items."""
    rule_iter: Iterable[datetime.datetime | datetime.date] = series.recur.as_rrule(
        series.dtstart
    )
    if series.exdates:
        rule_iter = RulesetIterable(
            series.dtstart, [rule_iter], rdate=(), exdate=series.exdates
        )

    def adapter(
        occ_start: datetime.datetime | datetime.date,
    ) -> SortableItem[Timespan, T]:
        if not isinstance(occ_start, datetime.datetime):
            raise TypeError("Expected datetime, got date")
        occ_end = occ_start + series.duration

        def build() -> T:
            return series.factory(occ_start, occ_end)

        return LazySortableItem(Timespan.of(occ_start, occ_end, tzinfo), build)

    return RecurIterable(adapter, rule_iter, duration=series.duration)


def _merge_series[T](
    series: Iterable[RecurringSeries[T]],
    tzinfo: datetime.tzinfo | None = None,
) -> MergedIterable[SortableItem[Timespan, T]]:
    """Merge non-empty recurring series into a single sorted iterable."""
    return MergedIterable(
        [
            _expand_series(item, tzinfo)
            for item in series
            if item.duration > datetime.timedelta(0)
        ]
    )


def recurring_timeline[T](
    series: Iterable[RecurringSeries[T]],
    *,
    tzinfo: datetime.tzinfo | None = None,
) -> SortableItemTimeline[T]:
    """Build a SortableItemTimeline from an iterable of recurring series."""
    return SortableItemTimeline(_merge_series(series, tzinfo), tzinfo)


@dataclass(frozen=True)
class ScheduleSpec:
    """Specification for a single recurring irrigation schedule entry."""

    program_id: ProgramId
    frequency: ProgramFrequency
    dtstart: datetime.datetime
    duration: datetime.timedelta
    synchro: int = 0
    days_of_week: frozenset[DayOfWeek] = frozenset()
    interval: int = 0
    delay_days: int = 0


def _build_recur(spec: ScheduleSpec) -> Recur | None:
    """Convert a Rain Bird schedule spec into an ical Recur rule."""
    if spec.frequency == ProgramFrequency.OFF or spec.duration <= datetime.timedelta(0):
        return None
    if spec.frequency == ProgramFrequency.CYCLIC:
        if spec.interval <= 0:
            return None
        return Recur(freq=Frequency.DAILY, interval=spec.interval)
    if spec.frequency == ProgramFrequency.CUSTOM:
        if not spec.days_of_week:
            return None
        by_weekday = [
            WeekdayValue(RRULE_WEEKDAY[day]) for day in sorted(spec.days_of_week)
        ]
        return Recur(freq=Frequency.WEEKLY, by_weekday=by_weekday)
    # Rain Bird ODD schedules skip the 31st (and Feb 29 via exdates below)
    # to avoid watering on two consecutive days.
    odd_days = spec.frequency == ProgramFrequency.ODD
    by_month_day = [i for i in range(1, 31) if ((i % 2) == 1) == odd_days]
    return Recur(freq=Frequency.MONTHLY, by_month_day=by_month_day)


def _spec_to_series(spec: ScheduleSpec) -> RecurringSeries[ProgramEvent] | None:
    """Convert a ScheduleSpec into a RecurringSeries, or None if inactive."""
    recur = _build_recur(spec)
    if recur is None:
        return None

    # Rain delay excludes upcoming days from the schedule
    exdates = [
        spec.dtstart + datetime.timedelta(days=i) for i in range(spec.delay_days)
    ]
    if spec.frequency == ProgramFrequency.ODD:
        for year in (spec.dtstart.year, spec.dtstart.year + 1):
            if calendar.isleap(year):
                exdates.append(spec.dtstart.replace(year=year, month=2, day=29))

    # Start the schedule from the previous week/cycle
    if spec.frequency == ProgramFrequency.CYCLIC:
        dtstart = spec.dtstart + datetime.timedelta(days=spec.synchro - spec.interval)
    else:
        dtstart = spec.dtstart + datetime.timedelta(days=-7)

    return RecurringSeries(
        dtstart=dtstart,
        duration=spec.duration,
        recur=recur,
        factory=functools.partial(
            ProgramEvent, spec.program_id, rrule_str=recur.as_rrule_str()
        ),
        exdates=tuple(exdates),
    )


def build_program_timeline(
    specs: Iterable[ScheduleSpec],
    *,
    tzinfo: datetime.tzinfo | None = None,
) -> ProgramTimeline:
    """Build a ProgramTimeline from one or more schedule specifications."""
    series = (s for spec in specs if (s := _spec_to_series(spec)) is not None)
    return ProgramTimeline(_merge_series(series, tzinfo), tzinfo)
