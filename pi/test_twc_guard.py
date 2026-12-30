"""Run: python3 -m unittest discover pi"""
import json
import unittest
from unittest import mock

import twc_guard
from twc_guard import Guard, Link, Preheat, Relief, car_status, parse_request, wanted_amps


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


class FinishedTest(unittest.TestCase):
    """A car that stopped by itself takes no power, so there is no need to go silent."""

    def finished(self):
        link = Link(0)
        link.step(30, 1, 16, car=16)
        link.step(1000, 3, 16, car=0)
        link.step(1300, 3, 16, car=0)
        return link

    def test_keeps_6_a_on_offer_when_evcc_stops(self):
        link = self.finished()
        self.assertTrue(link.step(1310, 3, 0, car=0, room=True))
        self.assertEqual((link.plugged, link.offer), (True, 6))
        self.assertTrue(link.step(9000, 3, 0, car=0, room=True))
        self.assertEqual((link.plugged, link.offer), (True, 6))

    def test_goes_silent_when_the_car_wants_power_again(self):
        link = self.finished()
        link.step(1310, 3, 0, car=0, room=True)
        link.step(2000, 1, 0, car=5, room=True)
        self.assertEqual(link.offer, 0)
        self.assertFalse(link.step(2010, 1, 0, car=5, room=True))
        self.assertFalse(link.step(3000, None, 0, room=True))

    def test_a_car_that_evcc_stops_goes_silent(self):
        link = Link(0)
        link.step(30, 1, 16, car=16)
        link.step(2000, 1, 0, car=16, room=True)
        self.assertEqual(link.offer, 0)
        self.assertFalse(link.step(2010, 9, 0, car=0, room=True))

    def stopping(self):
        """evcc switches off 290 s after the car stopped by itself."""
        link = Link(0)
        link.step(30, 1, 16, car=16)
        link.step(1000, 3, 16, car=0)
        link.step(1290, 3, 0, car=0, room=True)
        return link

    def test_waits_for_the_rest_of_the_5_minutes_when_evcc_stops(self):
        link = self.stopping()
        self.assertEqual((link.offer, link.finished), (6, False))
        link.step(1300, 3, 0, car=0, room=True)
        self.assertEqual((link.offer, link.finished), (6, True))

    def test_a_short_pause_is_not_finished(self):
        link = self.stopping()
        link.step(1295, 1, 0, car=5, room=True)
        self.assertEqual((link.offer, link.finished), (0, False))
        self.assertFalse(link.step(1305, 1, 0, car=5, room=True))

    def test_a_car_that_has_not_charged_yet_is_not_waited_for(self):
        link = Link(0)
        link.step(30, 9, 16, car=0)
        link.step(60, 9, 0, car=0, room=True)
        self.assertEqual(link.offer, 0)

    def test_goes_silent_and_stays_so_without_room_under_the_fuse(self):
        link = self.finished()
        link.step(1310, 3, 0, car=0, room=True)
        link.step(1320, 3, 0, car=0, room=False)
        self.assertFalse(link.step(1330, 3, 0, car=0, room=False))
        self.assertFalse(link.step(1340, None, 0, room=True))

    def test_reports_the_unplug_after_a_look_and_offers_nothing_then(self):
        link = self.finished()
        link.step(1310, 3, 0, car=0, room=True)
        link.step(2000, 0, 0, car=0, room=True)
        self.assertEqual((link.plugged, link.offer), (True, 0))
        self.assertTrue(link.step(2020, 0, 0, car=0, room=True))
        self.assertEqual((link.plugged, link.offer), (False, 0))

    def test_a_look_that_finds_the_car_offers_power_again(self):
        link = self.finished()
        link.step(1310, 3, 0, car=0, room=True)
        link.step(2000, 0, 0, car=0, room=True)
        link.step(2020, 9, 0, car=0, room=True)
        self.assertEqual((link.plugged, link.offer), (True, 6))

    def test_time_without_an_answer_does_not_count_as_finished(self):
        link = Link(0)
        link.step(30, 1, 16, car=16)
        link.step(1000, 3, 16, car=0)
        link.step(1010, None, 16)
        link.step(1400, None, 16)
        link.step(1410, 3, 0, car=0, room=True)
        self.assertEqual(link.offer, 0)

    def test_a_charger_without_answer_changes_nothing(self):
        link = self.finished()
        link.step(1310, 3, 0, car=0, room=True)
        self.assertTrue(link.step(1320, None, 0, room=True))
        self.assertEqual(link.offer, 6)


class PreheatTest(unittest.TestCase):
    """main()'s chain with a car that has finished and then draws power again."""

    def setUp(self):
        self.guard, self.link, self.preheat = Guard(), Link(0), Preheat()
        self.now, self.car, self.demand, self.load = 0, 0, 16, 5
        self.run_for(600, 16)
        self.demand = 0
        self.run_for(600, 16)
        self.run_for(600, 0)
        self.assertEqual((self.link.offer, self.link.finished), (6, True))

    def run_for(self, seconds, evcc):
        """evcc: amps, or a function of the time. Returns the offers."""
        offers = []
        for _ in range(seconds // 10):
            self.now += 10
            wanted = evcc(self.now) if callable(evcc) else evcc
            phases = [self.load + self.car, self.car, self.car]
            state = (1 if self.car else 3) if self.link.talk else None
            asked = self.preheat.step(self.now, wanted, self.car, self.link)
            offer = self.guard.step(self.now, phases, self.car, asked)
            self.link.step(self.now, state, offer, self.car, max(phases) + 6 <= 34)
            self.car = min(self.link.offer, self.demand) if self.link.talk else 0
            offers.append(self.link.offer)
        return offers

    def test_6_a_for_20_minutes_without_evcc_then_silence(self):
        self.demand = 16
        self.assertEqual(set(self.run_for(1200, 0)), {6})
        self.run_for(30, 0)
        self.assertFalse(self.link.talk)
        self.run_for(3600, 0)
        self.assertFalse(self.link.talk)

    def test_evcc_going_back_and_forth_changes_nothing(self):
        """It switches on when the car charges while off, and off again without preheating."""
        def flapping(now):
            return 16 if now // 30 % 3 == 0 else 0
        self.demand = 16
        self.run_for(10, 0)
        self.assertEqual(set(self.run_for(1190, flapping)), {6})
        self.run_for(30, flapping)
        self.assertFalse(self.link.talk)

    def test_evcc_switching_on_briefly_after_the_20_minutes_does_not_restart_the_car(self):
        """The car still charges for a minute after the guard went silent, and evcc sees that."""
        self.demand = 16
        self.run_for(1230, 0)
        self.assertFalse(self.link.talk)
        self.run_for(30, 16)
        self.assertFalse(self.link.talk)
        self.run_for(600, 0)
        self.run_for(30, 16)
        self.assertFalse(self.link.talk)
        self.run_for(300, 16)
        self.assertEqual(self.link.offer, 16)

    def test_evcc_that_sees_the_preheating_keeps_it_going(self):
        self.demand, start = 16, self.now
        offers = self.run_for(3600, lambda now: 6 if now > start + 900 else 0)
        self.assertEqual(set(offers), {6})
        self.demand = 0
        self.run_for(400, 6)
        self.run_for(600, 0)
        self.assertEqual((self.link.offer, self.link.finished), (6, True))

    def test_a_lasting_request_gets_its_amps(self):
        self.demand = 16
        self.run_for(60, 0)
        offers = self.run_for(400, 16)
        self.assertEqual((offers[0], offers[-1]), (6, 16))
        self.assertEqual(self.run_for(300, 0)[-1], 6)

    def test_preheating_that_began_before_evcc_switched_off(self):
        self.run_for(300, 16)
        self.demand = 16
        self.run_for(300, 16)
        self.assertEqual(set(self.run_for(600, 0)), {6})

    def test_ends_soon_enough_for_a_second_time(self):
        self.demand = 16
        self.run_for(600, 0)
        self.demand = 0
        self.run_for(1800, 0)
        self.demand = 16
        self.assertEqual(set(self.run_for(1200, 0)), {6})

    def test_the_fuse_comes_first_and_only_evcc_starts_it_again(self):
        self.demand = 16
        self.run_for(60, 0)
        self.load = 32
        self.run_for(120, 0)
        self.assertFalse(self.link.talk)
        self.load = 5
        self.run_for(1200, 0)
        self.assertFalse(self.link.talk)
        self.run_for(300, 16)
        self.assertEqual(self.link.offer, 16)

    def test_an_unplug_ends_it(self):
        self.demand = 16
        self.run_for(60, 0)
        self.link.plugged = False
        self.assertEqual(self.preheat.step(self.now + 10, 0, 0, self.link), 0)
        self.assertEqual(self.preheat.step(self.now + 20, 16, 0, self.link), 16)


class PlugTest(unittest.TestCase):
    """The question while silent, only recorded: 2 means "error", with or without a car."""

    def test_asks_only_when_the_car_has_surely_stopped(self):
        """A question must never count as the master that keeps a car charging."""
        link = Link(0)
        self.assertFalse(link.may_ask(500))
        link.step(30, 9, 0)
        self.assertFalse(link.may_ask(140))
        self.assertTrue(link.may_ask(150))

    def test_messages_as_seen_on_the_wire(self):
        self.assertEqual(twc_guard.plug_question("1305").hex(),
                         "c0fbb477771305000000000000000000bac0fe")
        presence = bytes.fromhex("c0fde213054d0c800000000000000000d3c0f8")
        answer = bytes.fromhex("c0fdb413050200000000000000000000cec0fc")
        self.assertEqual(twc_guard.parse_plug(presence + answer, "1305"), 2)
        self.assertIsNone(twc_guard.parse_plug(presence, "1305"))
        escaped = bytes.fromhex("c0fdb401090200000000000000000000dbdcc0fc")
        self.assertEqual(twc_guard.parse_plug(escaped, "0109"), 2)
        self.assertIsNone(twc_guard.parse_plug(answer.replace(b"\x02", b"\x03"), "1305"))


class LoopTest(unittest.TestCase):
    def first_question(self, stop_works_from=0, answers=(None,)):
        """Seconds until main() first asks, with an idle car and evcc off."""
        clock, asked, self.posted = [0], [], []

        def read_plug(*_):
            asked.append(clock[0])
            return answers[len(asked) - 1]

        def set_link(talk):
            if not talk and clock[0] < stop_works_from:
                raise OSError("still running")

        def sleep(_):
            clock[0] += 10
            if len(asked) == len(answers) or clock[0] > 1000:
                raise KeyboardInterrupt

        env = dict.fromkeys(("IOTAWATT_URL", "EMONCMS_URL", "EMONCMS_KEY"), "x") | {"TWC_ID": "1305"}
        with mock.patch.dict("os.environ", env), mock.patch.multiple(
                twc_guard, set_link=set_link, read_charger=lambda _: (9, 0.0, ""),
                read_phases=lambda _: [1, 1, 1], read_request=lambda *_: {"enable": 0},
                offer_charger=mock.DEFAULT, post_status=lambda *args: self.posted.append(args[-1].get("plug")),
                read_plug=read_plug), \
                mock.patch("time.monotonic", lambda: clock[0]), mock.patch("time.sleep", sleep), \
                self.assertRaises(KeyboardInterrupt):
            twc_guard.main()
        return asked[0]

    def test_asks_two_minutes_after_the_stop(self):
        self.assertEqual(self.first_question(), 140)

    def test_counts_from_when_twcmanager_has_really_stopped(self):
        self.assertGreaterEqual(self.first_question(stop_works_from=300), 300 + 110)

    def test_an_answer_never_makes_it_talk(self):
        """It would start the car for a moment."""
        with self.assertLogs("twc-guard") as logs:
            self.first_question(answers=(3, 2, 2, 0, 2))
        self.assertEqual([m for m in logs.output if "offer" in m][-1].count("silent"), 1)
        self.assertEqual(self.posted[-1], 2)
        self.assertEqual(self.posted.count(None), len(self.posted) - 5)

    def test_logs_the_plug_state_only_when_it_changes(self):
        """It asks every 10 s: a line each time would fill the log."""
        with self.assertLogs("twc-guard") as logs:
            self.first_question(answers=(3, 3, None, 3, 2))
        self.assertEqual([m for m in logs.output if "plug" in m],
                         ["INFO:twc-guard:plug state 3", "INFO:twc-guard:plug state 2"])


class LostChargerTest(unittest.TestCase):
    def restarts(self, charger, enable=1, restart=lambda: None, takes=0, seconds=700):
        """The times at which main() restarts TWCManager. charger: its answer at a given time."""
        clock, restarts, self.posted = [0], [], []

        def sleep(_):
            clock[0] += 10
            if clock[0] > seconds:
                raise KeyboardInterrupt

        def restart_twcmanager():
            restarts.append(clock[0])
            clock[0] += takes
            restart()

        env = dict.fromkeys(("IOTAWATT_URL", "EMONCMS_URL", "EMONCMS_KEY"), "x") | {"TWC_ID": "1305"}
        with mock.patch.dict("os.environ", env), mock.patch.multiple(
                twc_guard, set_link=mock.DEFAULT, restart_twcmanager=restart_twcmanager,
                read_charger=lambda _: charger(clock[0]), read_plug=lambda *_: None,
                read_phases=lambda _: [1, 1, 1], read_request=lambda *_: {"enable": enable},
                offer_charger=mock.DEFAULT, post_status=lambda *_: self.posted.append(clock[0])), \
                mock.patch("time.monotonic", lambda: clock[0]), mock.patch("time.sleep", sleep), \
                self.assertRaises(KeyboardInterrupt):
            twc_guard.main()
        return restarts

    def test_restarts_twcmanager_every_5_minutes_while_the_charger_is_lost(self):
        self.assertEqual(self.restarts(lambda now: None), [300, 600])

    def test_a_failed_restart_is_tried_again_later(self):
        self.assertEqual(self.restarts(lambda now: None, restart=mock.Mock(side_effect=OSError)), [300, 600])

    def test_an_answer_starts_the_5_minutes_over(self):
        self.assertEqual(self.restarts(lambda now: (9, 0.0, "") if now == 200 else None), [500])

    def test_trusts_the_state_only_a_while_after_a_slow_restart(self):
        self.restarts(lambda now: (0, 0.0, "") if now > 300 else None, enable=0, takes=25)
        self.assertGreaterEqual(self.posted[0], 325 + twc_guard.LINK)

    def test_never_while_silent_on_purpose(self):
        """It would start the car for a moment."""
        self.assertEqual(self.restarts(lambda now: (9, 0.0, ""), enable=0), [])


class VehicleTest(unittest.TestCase):
    OWN, OTHER = "5YJSA7E27FF000001", "5YJSA7E27FF000002"

    def flags(self, vins, **env):
        """The "vehicle" main() reports for each VIN the charger gives."""
        clock, flags = [0], []

        def sleep(_):
            clock[0] += 10
            if clock[0] == 10 * len(vins):
                raise KeyboardInterrupt

        env |= dict.fromkeys(("IOTAWATT_URL", "EMONCMS_URL", "EMONCMS_KEY"), "x") | {"TWC_ID": "1305"}
        with mock.patch.dict("os.environ", env), mock.patch.multiple(
                twc_guard, set_link=mock.DEFAULT, read_charger=lambda _: (1, 6.0, vins[clock[0] // 10]),
                read_phases=lambda _: [1, 1, 1], read_request=lambda *_: {"enable": 1},
                offer_charger=mock.DEFAULT, post_status=lambda *args: flags.append(args[-1].get("vehicle"))), \
                mock.patch("time.monotonic", lambda: clock[0]), mock.patch("time.sleep", sleep), \
                self.assertRaises(KeyboardInterrupt):
            twc_guard.main()
        return flags

    def test_tells_the_own_car_from_others(self):
        self.assertEqual(self.flags(["", self.OWN, "", self.OTHER], CAR_VIN=self.OWN.lower() + " "), [0, 1, 0, 2])

    def test_reports_nothing_without_the_own_vin(self):
        self.assertEqual(self.flags(["", self.OWN]), [None, None])

    def test_logs_each_charge_once(self):
        with self.assertLogs("twc-guard") as logs:
            self.flags(["", self.OWN, self.OWN, "", self.OWN])
        self.assertEqual([m for m in logs.output if "charging" in m],
                         [f"INFO:twc-guard:charging car {self.OWN}"] * 2)

    def test_a_charger_without_a_vin_still_counts(self):
        twc = {"lastHeartbeat": 1, "state": 1, "reportedAmpsActual": 6.0}
        for extra, vin in (({}, ""), ({"currentVIN": self.OWN}, self.OWN)):
            with mock.patch.object(twc_guard, "http", return_value=json.dumps({"1305": twc | extra})):
                self.assertEqual(twc_guard.read_charger("x"), (1, 6.0, vin))


class HeatingTest(unittest.TestCase):
    """The floor heating alone can overload phase 1, the car cannot make up for that."""

    def test_pauses_only_after_a_minute_of_load(self):
        relief = Relief()
        self.assertFalse(relief.step(0, 29))
        self.assertFalse(relief.step(50, 29))
        self.assertTrue(relief.step(60, 29))

    def test_a_short_peak_or_a_missing_reading_starts_over(self):
        for gap in (28, None):
            relief = Relief()
            relief.step(0, 29)
            relief.step(30, gap)
            self.assertFalse(relief.step(60, 29))

    def test_asks_at_most_once_a_minute(self):
        relief = Relief()
        relief.step(0, 40)
        relief.step(60, 40)
        self.assertFalse(relief.step(70, 40))
        self.assertTrue(relief.step(120, 40))

    def pause(self, output, was_on=True):
        calls = []

        def http(url):
            calls.append(url)
            return json.dumps({"was_on": was_on} if "Set" in url else {"output": output})

        with mock.patch.object(twc_guard, "http", http):
            twc_guard.pause_heating("http://shelly")
        return calls

    def test_the_shelly_switches_itself_on_again(self):
        self.assertEqual(self.pause(True)[1:],
                         ["http://shelly/rpc/Switch.Set?id=0&on=false&toggle_after=900"])

    def test_leaves_heating_that_is_off_alone(self):
        """Otherwise the timer would switch it on in an expensive hour."""
        self.assertEqual(len(self.pause(False)), 1)

    def test_takes_the_timer_back_when_the_price_script_was_faster(self):
        self.assertEqual(self.pause(True, was_on=False)[2:],
                         ["http://shelly/rpc/Switch.Set?id=0&on=false"])

    def paused(self, phases, car, **shelly):
        clock, paused = [0], []

        def sleep(_):
            clock[0] += 10
            if clock[0] > 100:
                raise KeyboardInterrupt

        env = dict.fromkeys(("IOTAWATT_URL", "EMONCMS_URL", "EMONCMS_KEY"), "x") | {"TWC_ID": "1305"}
        with mock.patch.dict("os.environ", env | shelly), mock.patch.multiple(
                twc_guard, set_link=mock.DEFAULT, read_charger=lambda _: None if car is None else (1, car, ""),
                read_phases=lambda _: phases, read_request=lambda *_: {"enable": 1},
                offer_charger=mock.DEFAULT, post_status=mock.DEFAULT, pause_heating=paused.append), \
                mock.patch("time.monotonic", lambda: clock[0]), mock.patch("time.sleep", sleep), \
                self.assertRaises(KeyboardInterrupt):
            twc_guard.main()
        return paused

    def test_counts_phase_1_without_the_car(self):
        self.assertEqual(self.paused([34, 1, 1], 0.0, SHELLY_URL="y"), ["y"])
        self.assertEqual(self.paused([34, 1, 1], 10.0, SHELLY_URL="y"), [])
        self.assertEqual(self.paused([1, 34, 34], 0.0, SHELLY_URL="y"), [])

    def test_without_the_charger_only_a_real_overload_counts(self):
        self.assertEqual(self.paused([33, 1, 1], None, SHELLY_URL="y"), [])
        self.assertEqual(self.paused([35, 1, 1], None, SHELLY_URL="y"), ["y"])

    def reported(self, seconds, http, **shelly):
        """The times at which main() reports that the Shelly answered."""
        clock, reported = [0], []

        def sleep(_):
            clock[0] += 10
            if clock[0] > seconds:
                raise KeyboardInterrupt

        def post_status(_url, _headers, values):
            if values.get("shelly"):
                reported.append(clock[0])

        env = dict.fromkeys(("IOTAWATT_URL", "EMONCMS_URL", "EMONCMS_KEY"), "x") | {"TWC_ID": "1305"}
        with mock.patch.dict("os.environ", env | shelly), mock.patch.multiple(
                twc_guard, set_link=mock.DEFAULT, read_charger=lambda _: (1, 6.0, ""),
                read_phases=lambda _: [1, 1, 1], read_request=lambda *_: {"enable": 1},
                offer_charger=mock.DEFAULT, post_status=post_status, http=http), \
                mock.patch("time.monotonic", lambda: clock[0]), mock.patch("time.sleep", sleep), \
                self.assertRaises(KeyboardInterrupt):
            twc_guard.main()
        return reported

    def test_reports_every_5_minutes_that_the_shelly_answers(self):
        times = self.reported(700, lambda url: b'{"output": false}', SHELLY_URL="http://shelly")
        self.assertEqual(times[1:], [times[0] + 300, times[0] + 600])

    def test_does_not_report_a_shelly_that_is_gone_or_not_set(self):
        gone = mock.Mock(side_effect=OSError("timed out"))
        self.assertEqual(self.reported(700, gone, SHELLY_URL="http://shelly"), [])
        self.assertEqual(gone.call_count, 3)
        self.assertEqual(self.reported(700, gone), [])
        self.assertEqual(gone.call_count, 3)

    def test_works_without_a_shelly(self):
        self.assertEqual(self.paused([34, 1, 1], 0.0), [])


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
