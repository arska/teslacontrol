"""Run: python3 -m unittest discover pi"""
import json
import unittest
from unittest import mock

import twc_guard
from twc_guard import Guard, Link, car_status, parse_request, wanted_amps


class House:
    """Closed loop: the car follows the offer, the house load is on L1."""

    def __init__(self):
        self.guard, self.now, self.car, self.offer = Guard(), 0, 0, 0

    def run(self, seconds, load, wanted=16, meter=True):
        peaks = []
        for _ in range(seconds // 10):
            self.now += 10
            phases = [load + self.car, self.car, self.car] if meter else None
            self.offer = self.guard.step(self.now, phases, self.car, wanted)
            self.car = self.offer
            peaks.append(load + self.car)
        return peaks


class GuardTest(unittest.TestCase):
    def test_full_rate_when_there_is_room(self):
        h = House()
        h.run(120, load=5)
        self.assertEqual(h.offer, 16)

    def test_throttles_within_30_seconds_and_stays_under_the_limit(self):
        h = House()
        h.run(120, load=5)
        peaks = h.run(300, load=27)  # 43 A, as measured on 2026-12-21
        self.assertLessEqual(max(peaks[3:]), 34)
        self.assertEqual(h.offer, 7)

    def test_only_the_fullest_phase_counts(self):
        g = Guard()
        self.assertEqual(g.step(0, [1, 1, 24], 0, 16), 10)

    def test_short_overload_does_not_stop_the_car(self):
        h = House()
        h.run(120, load=5)
        h.run(40, load=30)
        self.assertGreaterEqual(h.offer, 6)

    def test_lasting_overload_stops_and_waits_before_restarting(self):
        h = House()
        h.run(120, load=5)
        h.run(180, load=30)
        self.assertEqual(h.offer, 0)
        h.run(300, load=5)
        self.assertEqual(h.offer, 0)
        h.run(900, load=5)
        self.assertEqual(h.offer, 16)

    def test_does_not_start_without_room_for_the_minimum(self):
        h = House()
        h.run(600, load=29)
        self.assertEqual(h.offer, 0)

    def test_rises_only_after_a_steady_minute(self):
        h = House()
        h.run(120, load=5)
        h.run(120, load=27)
        h.run(30, load=5)
        self.assertEqual(h.offer, 7)
        h.run(60, load=5)
        self.assertEqual(h.offer, 16)

    def test_a_dip_restarts_the_steady_minute(self):
        g = Guard()
        g.step(0, [28, 0, 0], 0, 16)  # 6 A
        g.step(20, [11, 6, 6], 6, 16)  # room for 16 A, the minute starts
        g.step(30, [37, 6, 6], 6, 16)  # and is over again
        self.assertEqual(g.step(80, [11, 6, 6], 6, 16), 6)

    def test_dead_meter_drops_to_minimum_then_stops(self):
        h = House()
        h.run(120, load=5)
        h.run(10, load=5, meter=False)
        self.assertEqual(h.offer, 6)
        h.run(70, load=5, meter=False)
        self.assertEqual(h.offer, 0)

    def test_dead_meter_never_starts_a_charge(self):
        self.assertEqual(Guard().step(0, None, 0, 16), 0)

    def test_evcc_off_stops_at_once_and_on_restarts_without_the_long_wait(self):
        h = House()
        h.run(120, load=5)
        h.run(10, load=5, wanted=0)
        self.assertEqual(h.offer, 0)
        h.run(30, load=5)
        self.assertEqual(h.offer, 16)

    def test_never_above_the_breaker_rating(self):
        self.assertEqual(Guard().step(0, [0, 0, 0], 0, 32), 16)


class LinkTest(unittest.TestCase):
    """0 A does not stop a Gen2, silence does. States as seen on 2026-12-23."""

    def test_keeps_talking_without_a_car_so_a_plug_in_is_seen(self):
        link = Link(0)
        self.assertTrue(link.step(30, 0, 0))
        self.assertFalse(link.plugged)

    def test_goes_silent_when_a_car_is_plugged_in_while_off(self):
        link = Link(0)
        self.assertFalse(link.step(30, 9, 0))
        self.assertTrue(link.plugged)

    def test_stays_silent_and_remembers_the_car(self):
        link = Link(0)
        link.step(30, 9, 0)
        self.assertFalse(link.step(40, None, 0))
        self.assertFalse(link.step(20000, None, 0))
        self.assertTrue(link.plugged)

    def test_talks_again_when_power_is_offered(self):
        link = Link(0)
        link.step(30, 9, 0)
        self.assertTrue(link.step(40, None, 16))

    def test_lowers_the_car_before_going_silent(self):
        """The car keeps its last current for a minute of silence."""
        link = Link(0)
        link.step(30, 9, 16)
        self.assertTrue(link.step(40, 1, 0))
        self.assertFalse(link.step(50, 9, 0))

    def test_ignores_the_state_right_after_a_new_offer(self):
        link = Link(0)
        link.step(30, 0, 0)
        link.step(40, 0, 16)
        link.step(50, 9, 16)
        self.assertFalse(link.plugged)

    def test_idle_car_is_not_reported_as_unplugged(self):
        """The charger answers 0 for an idle car while power is offered, 9 at 0 A."""
        link = Link(0)
        link.step(30, 3, 16)
        link.step(60, 3, 16)
        self.assertTrue(link.step(70, 0, 16))
        self.assertEqual((link.plugged, link.offer), (True, 0))
        self.assertTrue(link.step(80, 9, 16))
        self.assertEqual((link.plugged, link.offer), (True, 0))
        self.assertTrue(link.step(90, 9, 16))
        self.assertEqual((link.plugged, link.offer), (True, 16))
        link.step(120, 0, 16)
        self.assertEqual((link.plugged, link.offer), (True, 16))

    def test_unplugged_car_is_reported_after_the_check(self):
        link = Link(0)
        link.step(30, 3, 16)
        link.step(60, 3, 16)
        link.step(70, 0, 16)
        link.step(80, 0, 16)
        self.assertTrue(link.plugged)
        self.assertTrue(link.step(90, 0, 16))
        self.assertEqual((link.plugged, link.offer), (False, 16))

    def test_checks_an_idle_car_again_later(self):
        link = Link(0)
        link.step(30, 3, 16)
        link.step(60, 3, 16)
        link.step(70, 0, 16)
        link.step(90, 9, 16)
        link.step(960, 0, 16)
        self.assertEqual(link.offer, 16)
        link.step(970, 0, 16)
        self.assertEqual(link.offer, 0)
        link.step(990, 0, 16)
        self.assertFalse(link.plugged)

    def test_charger_lost_during_the_check_keeps_the_car_until_it_answers(self):
        link = Link(0)
        link.step(30, 3, 16)
        link.step(60, 3, 16)
        link.step(70, 0, 16)
        self.assertTrue(link.step(90, None, 16))
        self.assertTrue(link.plugged)
        link.step(100, 9, 16)
        self.assertEqual((link.plugged, link.offer), (True, 16))

    def test_stop_with_the_charger_lost_during_the_check_goes_silent(self):
        link = Link(0)
        link.step(30, 3, 16)
        link.step(60, 3, 16)
        link.step(70, 0, 16)
        link.step(80, None, 16)
        self.assertFalse(link.step(90, None, 0))

    def test_finds_an_idle_car_it_took_for_unplugged(self):
        link = Link(0)
        link.step(30, 0, 0)
        link.step(40, 0, 16)
        link.step(50, 9, 16)
        link.step(60, 0, 16)
        self.assertEqual((link.plugged, link.offer), (False, 0))
        link.step(80, 9, 16)
        self.assertEqual((link.plugged, link.offer), (True, 16))

    def test_evcc_stopping_during_the_check_ends_in_silence(self):
        link = Link(0)
        link.step(30, 3, 16)
        link.step(60, 3, 16)
        link.step(70, 0, 16)
        self.assertTrue(link.step(80, 9, 0))
        self.assertFalse(link.step(90, 9, 0))
        self.assertTrue(link.plugged)


class WantedTest(unittest.TestCase):
    def test_follows_evcc(self):
        self.assertEqual(wanted_amps({"enable": 1, "maxcurrent": 10}, 0, 12), 10)
        self.assertEqual(wanted_amps({"enable": 0, "maxcurrent": 10}, 0, 3), 0)

    def test_enabled_without_a_current_means_full_rate(self):
        self.assertEqual(wanted_amps({"enable": 1}, 0, 12), 16)

    def test_short_loss_keeps_the_last_request(self):
        self.assertIsNone(wanted_amps(None, 600, 3))

    def test_long_loss_charges_only_at_night(self):
        self.assertEqual(wanted_amps(None, 1000, 3), 16)
        self.assertEqual(wanted_amps(None, 1000, 12), 0)


class PhasesTest(unittest.TestCase):
    def read(self, *amps):
        outputs = [{"name": f"l{i}", "value": a} for i, a in enumerate(amps, 1)]
        with mock.patch.object(twc_guard, "http", return_value=json.dumps({"outputs": outputs})):
            return twc_guard.attempt("IoTaWatt", twc_guard.read_phases, "")

    def test_a_reversed_sensor_does_not_hide_load(self):
        self.assertEqual(self.read(1, -30, 5), [1, 30, 5])

    def test_one_invalid_phase_counts_as_no_reading(self):
        for bad in (float("nan"), float("inf"), None):
            self.assertIsNone(self.read(5, bad, 5))


class RequestTest(unittest.TestCase):
    def test_reads_values(self):
        node = {"enable": {"time": 1, "value": 1}, "maxcurrent": {"time": 1, "value": "13"}}
        self.assertEqual(parse_request(node), {"enable": 1, "maxcurrent": 13})

    def test_reachable_but_nothing_asked_means_off(self):
        self.assertEqual(wanted_amps(parse_request("Node does not exist"), 0, 3), 0)
        self.assertEqual(wanted_amps(parse_request({"enable": {"time": None, "value": None}}), 0, 3), 0)


class StatusTest(unittest.TestCase):
    def test_states(self):
        self.assertEqual(car_status(False, 0), "A")
        self.assertEqual(car_status(True, 0), "B")
        self.assertEqual(car_status(True, 12), "C")
        self.assertEqual(car_status(True, 0.2), "B")

    def test_reports_nothing_until_the_state_has_settled(self):
        link = Link(0)
        link.step(10, 9, 0)
        self.assertIsNone(car_status(link.plugged, 0))
        link.step(30, 0, 0)
        self.assertEqual(car_status(link.plugged, 0), "A")


if __name__ == "__main__":
    unittest.main()
