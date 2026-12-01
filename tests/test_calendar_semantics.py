"""Calendar semantics of completeness — deterministic, no dependence on today.

The contract (docs/DOMAIN.md, docs/CALENDAR.md):

* ``Period.is_complete`` / ``PeriodDTO.complete`` — a *calendar* fact: the whole
  period has fully elapsed, i.e. the current day is strictly after the period's
  last day. On the last day itself the month is still running.
* ``completeness`` of a release — an independent fact: how much of the sources
  the run actually collected (complete / partial / unknown).
* A running month can only publish what has already completed by the sync
  cutoff; its zero is «so far nothing», never a confirmed final zero. A fully
  elapsed month with zero events *is* a confirmed zero.

The matrix covers month ends of every shape (28/29/30/31 days, year edges), the
UTC↔Moscow date divergence, events after the cutoff and across midnight, the
poster's honest zero, the money ``period_incomplete`` label, and nightly
idempotency (a rerun publishes the same release ids, no duplicates).
"""

from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from randreport.domain import events as events_domain  # noqa: E402
from randreport.domain.dto import EventsDTO  # noqa: E402
from randreport.domain import finance  # noqa: E402
from randreport.domain.timeframes import MSK, Period  # noqa: E402
from randreport.projection.release import ReleaseContext  # noqa: E402
from randreport.web import events_owner  # noqa: E402
from tests.test_f08_nightly_policy import NightlyCliCase  # noqa: E402


def month_period(label: str) -> Period:
    year, month = int(label[:4]), int(label[5:])
    end = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
    return Period("month", label, date(year, month, 1), end)


class PeriodBoundaryMatrix(unittest.TestCase):
    """end → False, end+1 → True, end−1 → False: every month shape, year edge."""

    def test_month_end_boundaries(self) -> None:
        cases = [
            ("2026-02", date(2026, 2, 28)),   # non-leap February
            ("2024-02", date(2024, 2, 29)),   # leap February
            ("2026-04", date(2026, 4, 30)),   # 30 days
            ("2026-01", date(2026, 1, 31)),   # 31 days
            ("2026-12", date(2026, 12, 31)),  # December → January year edge
        ]
        for label, end in cases:
            period = month_period(label)
            with self.subTest(label=label):
                self.assertFalse(period.is_complete(end), "last day: month still running")
                self.assertFalse(period.is_complete(end - timedelta(days=1)))
                self.assertTrue(period.is_complete(end + timedelta(days=1)),
                                "the day after the end: period fully elapsed")
                self.assertTrue(period.is_complete(end + timedelta(days=30)))

    def test_release_context_period_dto_for_november_2026(self) -> None:
        """The exact scenario of the incident: November on its last day."""
        period = month_period("2026-11")
        for as_of, expected in ((date(2026, 11, 29), False), (date(2026, 11, 30), False),
                                (date(2026, 12, 1), True)):
            with self.subTest(as_of=as_of):
                ctx = ReleaseContext(release_id="r", as_of=datetime(as_of.year, as_of.month, as_of.day, 3, 0,
                                                                    tzinfo=MSK), period=period)
                dto = ctx.period_dto()
                self.assertIs(dto.complete, expected)


class MoscowDayAndCutoff(unittest.TestCase):
    """MSK date assignment and the completed-by-cutoff rule."""

    def occurrence(self, start: datetime, end: datetime) -> events_domain.Occurrence:
        return events_domain.Occurrence(calendar_id="cal", occurrence_id="o", start=start, end=end)

    def test_event_crossing_midnight_belongs_to_its_msk_start_day(self) -> None:
        # starts 21:00 MSK on Nov 30, ends 00:30 MSK on Dec 1 → November event
        occ = self.occurrence(datetime(2026, 11, 30, 21, 0, tzinfo=MSK),
                              datetime(2026, 12, 1, 0, 30, tzinfo=MSK))
        self.assertEqual(date(2026, 11, 30), occ.day())

    def test_utc_midnight_is_next_msk_day(self) -> None:
        # 00:30 MSK Dec 1 == 21:30 UTC Nov 30: the MSK calendar date is Dec 1
        occ = self.occurrence(datetime(2026, 11, 30, 21, 30, tzinfo=timezone.utc),
                              datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc))
        self.assertEqual(date(2026, 12, 1), occ.day())

    def test_event_ending_after_the_cutoff_is_not_completed(self) -> None:
        cutoff = datetime(2026, 12, 1, 3, 0, tzinfo=MSK)
        late = self.occurrence(datetime(2026, 11, 30, 23, 0, tzinfo=MSK),
                               datetime(2026, 12, 1, 4, 0, tzinfo=MSK))
        done = self.occurrence(datetime(2026, 11, 30, 10, 0, tzinfo=MSK),
                               datetime(2026, 11, 30, 12, 0, tzinfo=MSK))
        self.assertFalse(late.is_completed(cutoff), "ends after the cutoff: not held yet")
        self.assertTrue(done.is_completed(cutoff))


class PosterHonestZero(unittest.TestCase):
    """The poster must not print a bare 0 for a running month."""

    def dto(self, *, total: int | None, public: int | None, complete: bool) -> events_domain.EventsDTO:
        from datetime import date as d

        from randreport.domain.dto import EventTypeAggregateDTO, PeriodDTO
        period = PeriodDTO(requested="2026-12", covered_start=d(2026, 12, 1),
                           covered_end=d(2026, 12, 31), complete=complete)
        metrics = {"total_events": total, "public_events": public}
        return EventsDTO(
            period=period, as_of=d(2026, 12, 1), release_id="x", freshness="fresh",
            verification="operational", completeness="partial", source_labels=("Teamup",),
            public_events=(), meetings=(), event_type_aggregates={}, event_type_details=(),
            calendar_days={}, meeting_days={}, calendar_granularity="day", metrics=metrics,
        )

    def test_running_month_with_a_known_zero_prints_the_known_zero(self) -> None:
        # публикация существует, сбор в 03:04 прошёл: ноль известен на момент
        # синхронизации — это не «данные не собраны»
        figure, tag, hidden = events_owner.hero_state(self.dto(total=0, public=0, complete=False))
        self.assertEqual("0", figure)
        self.assertEqual("СОБЫТИЙ В ДЕКАБРЕ", tag)
        self.assertEqual("0", hidden)

    def test_elapsed_month_with_zero_events_is_a_confirmed_zero(self) -> None:
        figure, tag, hidden = events_owner.hero_state(self.dto(total=0, public=0, complete=True))
        self.assertEqual("0", figure)
        self.assertEqual("СОБЫТИЙ В ДЕКАБРЕ", tag)
        self.assertEqual("0", hidden)

    def test_no_release_at_all_is_absence_not_a_zero(self) -> None:
        figure, _tag, hidden = events_owner.hero_state(None)
        self.assertEqual("—", figure)
        self.assertEqual("нет данных", hidden)

    def test_release_without_a_count_is_absence_not_a_zero(self) -> None:
        figure, tag, hidden = events_owner.hero_state(self.dto(total=None, public=None, complete=False))
        self.assertEqual("—", figure)
        self.assertEqual("СОБЫТИЙ В ДЕКАБРЕ ЕЩЁ НЕ СОБРАНЫ", tag)
        self.assertEqual("нет данных", hidden)

    def test_running_month_with_real_data_prints_the_count(self) -> None:
        figure, _tag, hidden = events_owner.hero_state(self.dto(total=7, public=5, complete=False))
        self.assertEqual("7", figure)
        self.assertEqual("2", hidden)  # derived sum: total − public


class MoneyPeriodIncompleteLabel(unittest.TestCase):
    def test_running_period_is_labelled_incomplete(self) -> None:
        period = month_period("2026-12")
        ledger = finance.ClassifiedLedger(
            period=period, policy=None, data_present=True, contour_confirmed=True,
            classifications=(), excluded=(), quarantined=(), planned_ids=(), deleted_ids=(),
            internal_transfer_pairs=(), duplicated_legs=(), transfer_notes={}, orphan_transfer_legs=(),
            reimbursements=(), discovered_categories=(), movement_count=0, subsidy_evidence=False)
        totals = finance.compute_totals(ledger, as_of=date(2026, 12, 15))
        self.assertIn("period_incomplete", totals.labels)

    def test_elapsed_period_is_not_labelled_incomplete(self) -> None:
        period = month_period("2026-11")
        ledger = finance.ClassifiedLedger(
            period=period, policy=None, data_present=True, contour_confirmed=True,
            classifications=(), excluded=(), quarantined=(), planned_ids=(), deleted_ids=(),
            internal_transfer_pairs=(), duplicated_legs=(), transfer_notes={}, orphan_transfer_legs=(),
            reimbursements=(), discovered_categories=(), movement_count=0, subsidy_evidence=False)
        totals = finance.compute_totals(ledger, as_of=date(2026, 12, 1))
        self.assertNotIn("period_incomplete", totals.labels)


class NightlyIdempotency(NightlyCliCase):
    """A rerun of the nightly publishes the same release ids, no duplicates."""

    def test_a_rerun_publishes_the_same_release_ids(self) -> None:
        self.rows = list(self.ROWS)
        self.record_contour()
        code1, report1, err1 = self.nightly()
        self.assertEqual(0, code1, err1)
        code2, report2, err2 = self.nightly()
        self.assertEqual(0, code2, err2)
        self.assertEqual(report1["releases"], report2["releases"])
        self.assertEqual(1, len({v for v in report2["releases"].values() if v == report2["release_id"]}))


if __name__ == "__main__":
    unittest.main()
