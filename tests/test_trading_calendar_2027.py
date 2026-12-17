"""Offline calendar/session checks against documented 2026/2027 holidays.

Run directly: python tests/test_trading_calendar_2027.py
Sources and the pending 2027 exchange-notice review are recorded in
docs/trading-calendar-2027.md. No account, Redis or database is connected.
"""
import contextlib
import hashlib
import io
import os
import sys
import unittest
from collections import Counter
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctpbee.date import get_day_from, has_night_session, is_trade_date, trade_date_index, trade_dates
from ctpbee.func import Hickey, get_current_trade_day
from ctpbee.helpers import auth_time, run_forever
from ctpbee.looper.interface import trade_day_of


HOLIDAYS = {
    2026: ((1, 1, 1, 3), (2, 15, 2, 23), (4, 4, 4, 6), (5, 1, 5, 5),
           (6, 19, 6, 21), (9, 25, 9, 27), (10, 1, 10, 7)),
    2027: ((1, 1, 1, 3), (2, 5, 2, 13), (4, 3, 4, 5), (5, 1, 5, 5),
           (6, 9, 6, 9), (9, 15, 9, 15), (10, 1, 10, 7)),
}
MAKEUP_2027 = ("2027-01-31", "2027-02-14", "2027-05-08", "2027-09-26", "2027-10-09")
BOUNDARIES_2027 = (
    ("2026-12-31", "2027-01-04"), ("2027-02-04", "2027-02-15"),
    ("2027-04-02", "2027-04-06"), ("2027-04-30", "2027-05-06"),
    ("2027-06-08", "2027-06-10"), ("2027-09-14", "2027-09-16"),
    ("2027-09-30", "2027-10-08"),
)


def parsed(value):
    return date(*map(int, value.split("-")))


def year_days(year):
    day = date(year, 1, 1)
    while day.year == year:
        yield day
        day += timedelta(days=1)


def closed(day):
    return any(date(day.year, m1, d1) <= day <= date(day.year, m2, d2)
               for m1, d1, m2, d2 in HOLIDAYS[day.year])


def moment(day, hour=10, minute=0):
    return datetime.combine(parsed(day), datetime.min.time()).replace(hour=hour, minute=minute)


class CalendarDataTests(unittest.TestCase):
    def test_original_8800_dates_are_unchanged(self):
        digest = hashlib.sha256("\n".join(trade_dates[:8800]).encode()).hexdigest()
        self.assertEqual(digest, "b6d820989b169501cc88fea07e16e8ffaed535ea7be15999bf9a72c0c6354e9e")
        self.assertTrue(all(value.startswith("2027-") for value in trade_dates[8800:]))

    def test_2026_matches_exchange_notice_for_every_calendar_day(self):
        for day in year_days(2026):
            with self.subTest(day=str(day)):
                self.assertEqual(is_trade_date(str(day)), day.weekday() < 5 and not closed(day))
        self.assertEqual(sum(value.startswith("2026-") for value in trade_dates), 242)

    def test_2027_matches_published_holidays_for_every_calendar_day(self):
        for day in year_days(2027):
            with self.subTest(day=str(day)):
                self.assertEqual(is_trade_date(str(day)), day.weekday() < 5 and not closed(day))

    def test_2027_count_and_monthly_counts(self):
        values = [value for value in trade_dates if value.startswith("2027-")]
        self.assertEqual((len(values), values[0], values[-1]), (243, "2027-01-04", "2027-12-31"))
        monthly = Counter(int(value[5:7]) for value in values)
        self.assertEqual([monthly[n] for n in range(1, 13)],
                         [20, 14, 23, 21, 18, 21, 22, 22, 21, 16, 22, 23])

    def test_weekends_including_makeup_workdays_are_closed(self):
        weekends = [str(day) for day in year_days(2027) if day.weekday() >= 5]
        self.assertEqual(len(weekends), 104)
        for value in weekends + list(MAKEUP_2027):
            with self.subTest(date=value):
                self.assertFalse(is_trade_date(value))

    def test_all_18_weekday_holidays_are_absent(self):
        expected = {"01-01", "02-05", "02-08", "02-09", "02-10", "02-11", "02-12",
                    "04-05", "05-03", "05-04", "05-05", "06-09", "09-15",
                    "10-01", "10-04", "10-05", "10-06", "10-07"}
        missing = {str(day)[5:] for day in year_days(2027)
                   if day.weekday() < 5 and not is_trade_date(str(day))}
        self.assertEqual(missing, expected)

    def test_full_calendar_format_order_uniqueness_and_indices(self):
        self.assertEqual(len(trade_dates), 9043)
        self.assertEqual(trade_dates, sorted(set(trade_dates)))
        for index, value in enumerate(trade_dates):
            self.assertEqual(str(parsed(value)), value)
            self.assertEqual(trade_date_index(value), index)

    def test_all_holiday_edges_and_year_transition(self):
        for previous, following in BOUNDARIES_2027:
            with self.subTest(previous=previous):
                self.assertEqual(get_day_from(previous), following)
                self.assertEqual(get_day_from(following, -1), previous)
                self.assertEqual(get_current_trade_day(moment(previous, 15, 30)), following)
        self.assertEqual(get_day_from("2027-01-04", 0), "2027-01-04")
        self.assertEqual(get_day_from("2026-12-30", 2), "2027-01-04")

    def test_offsets_outside_coverage_fail_instead_of_wrapping(self):
        for value, offset in ((trade_dates[0], -1), (trade_dates[0], -100000),
                              (trade_dates[-1], 1), (trade_dates[-1], 100000)):
            with self.subTest(date=value, offset=offset):
                with self.assertRaisesRegex(IndexError, "参数date不为交易日"):
                    get_day_from(value, offset)
        self.assertFalse(is_trade_date("2028-01-03"))
        with self.assertRaises(ValueError):
            get_day_from("2027-01-01")


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.hickey = Hickey()

    def assert_both(self, value, expected):
        self.assertEqual(self.hickey.auth_time(value), expected, str(value))
        self.assertEqual(auth_time(value), expected, str(value))

    def test_all_2026_announced_preholiday_nights_are_closed(self):
        for value in ("2025-12-31", "2026-02-13", "2026-04-03", "2026-04-30",
                      "2026-06-18", "2026-09-24", "2026-09-30"):
            with self.subTest(date=value):
                self.assertFalse(has_night_session(value))
                self.assert_both(moment(value, 21, 30), False)
                self.assert_both(moment(value, 1) + timedelta(days=1), False)

    def test_all_2027_preholiday_nights_and_early_mornings_are_closed(self):
        for previous, _ in BOUNDARIES_2027:
            with self.subTest(date=previous):
                self.assert_both(moment(previous), True)
                self.assertFalse(has_night_session(previous))
                self.assert_both(moment(previous, 21, 30), False)
                self.assert_both(moment(previous, 1) + timedelta(days=1), False)

    def test_first_day_after_each_holiday_has_no_early_morning_session(self):
        for _, following in BOUNDARIES_2027:
            with self.subTest(date=following):
                self.assert_both(moment(following, 1), False)
                self.assert_both(moment(following), True)
                self.assert_both(moment(following, 21, 30), True)

    def test_normal_friday_night_and_saturday_early_morning(self):
        self.assertTrue(has_night_session("2027-01-08"))
        self.assert_both(moment("2027-01-08", 21, 30), True)
        self.assert_both(moment("2027-01-09", 1), True)
        self.assert_both(moment("2027-01-09"), False)
        self.assertEqual(trade_day_of(moment("2027-01-08", 21, 30)), date(2027, 1, 11))
        self.assertEqual(trade_day_of(moment("2027-01-09", 1)), date(2027, 1, 11))

    def test_sunday_night_and_monday_early_morning_stay_closed(self):
        for value in (moment("2027-01-10", 1), moment("2027-01-10"),
                      moment("2027-01-10", 21, 30), moment("2027-01-11", 1)):
            self.assert_both(value, False)

    def test_wednesday_only_holidays_close_the_previous_evening(self):
        for value in ("2027-06-09", "2027-09-15"):
            day = moment(value)
            self.assert_both(day, False)
            self.assert_both(day.replace(hour=1), False)
            self.assert_both(day - timedelta(days=1) + timedelta(hours=11, minutes=30), False)
            self.assert_both(day + timedelta(days=1), True)
            self.assert_both(day.replace(hour=1) + timedelta(days=1), False)
            self.assert_both(day.replace(hour=21) + timedelta(days=1), True)

    def test_all_valid_2027_nights_keep_the_existing_trade_day_assignment(self):
        for value in trade_dates:
            if value.startswith("2027-") and has_night_session(value):
                expected = parsed(get_day_from(value))
                with self.subTest(evening=value):
                    self.assertEqual(trade_day_of(moment(value, 21)), expected)
                    self.assertEqual(trade_day_of(moment(value, 1) + timedelta(days=1)), expected)

    def test_no_session_is_invented_beyond_the_calendar_horizon(self):
        self.assert_both(moment("2027-12-31"), True)
        self.assert_both(moment("2027-12-31", 21, 30), False)
        self.assert_both(moment("2028-01-01", 1), False)
        self.assert_both(moment("2028-01-03"), False)
        with self.assertRaises(IndexError):
            trade_day_of(moment("2027-12-31", 21))

    def test_existing_process_start_margins_remain_distinct(self):
        self.assertFalse(self.hickey.auth_time(moment("2027-01-04", 8, 45)))
        self.assertTrue(auth_time(moment("2027-01-04", 8, 45)))
        self.assertFalse(self.hickey.auth_time(moment("2027-01-04", 20, 45)))
        self.assertTrue(auth_time(moment("2027-01-04", 20, 45)))
        self.assert_both(moment("2027-02-04", 20, 30), False)
        self.assertFalse(auth_time(moment("2027-02-04", 20, 45)))

    def test_custom_hickey_windows_still_apply(self):
        self.hickey.DAY_START = datetime.min.time().replace(hour=8, minute=55)
        self.hickey.NIGHT_START = datetime.min.time().replace(hour=20, minute=55)
        self.assertTrue(self.hickey.auth_time(moment("2027-01-04", 8, 55)))
        self.assertTrue(self.hickey.auth_time(moment("2027-01-04", 20, 55)))
        self.assertFalse(self.hickey.auth_time(moment("2027-02-04", 20, 55)))

    def test_run_forever_does_not_suspend_a_valid_saturday_early_morning(self):
        self.run_loop_at(moment("2027-01-09", 1), suspend=False)

    def test_run_forever_suspends_before_a_holiday_night(self):
        self.run_loop_at(moment("2027-02-04", 21, 30), suspend=True)

    def run_loop_at(self, timestamp, suspend):
        app = SimpleNamespace(p_flag=True, _extensions={"strategy": Mock()},
                              suspend_extension=Mock(), enable_extension=Mock())
        clock = Mock()
        clock.now.return_value = timestamp
        with patch("ctpbee.helpers.datetime", clock), patch("ctpbee.helpers.sleep",
                side_effect=lambda seconds: setattr(app, "p_flag", False)), contextlib.redirect_stdout(io.StringIO()):
            run_forever(app)
        self.assertEqual(app.suspend_extension.called, suspend)


if __name__ == "__main__":
    unittest.main(verbosity=2)
