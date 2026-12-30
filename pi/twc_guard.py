#!/usr/bin/env python3
"""Keep the house under its main fuse by limiting the Tesla Wall Connector.

Every 10 seconds: read the current per phase from IoTaWatt, take what evcc wants
from emoncms, and give TWCManager the lower of that and what the fullest phase
has left. Needs neither Tesla nor the internet: see docs/twc-guard.md.

A Gen2 Wall Connector takes 0 A as 6 A, only silence on RS485 stops the car. So
"off" with a car plugged in means stopping TWCManager. Only a car that has stopped by
itself keeps 6 A on offer: while the guard talks, it sees when the car is unplugged,
and the car can preheat.
"""
import json
import logging
import math
import os
import select
import subprocess
import termios
import time
import urllib.parse
import urllib.request

FUSE = 34  # A per phase, 1 A under the main fuse
MIN, MAX = 6, 16  # A the Wall Connector can offer at least (the car alone could do 5), A the charger's breaker allows
SETTLE = 20  # s until meter and car agree again after a change
STEADY = 60  # s a change must last before the offer rises or charging stops
HOLD = 900  # s before restarting: the car refuses after a few stops in a session
PAUSE = 900  # s the floor heating stays off when the house alone fills phase 1
SHELLY_CHECK = 300  # s between looks whether the floor heating's Shelly answers, for the alert
LEASE = 90  # s until TWCManager falls back to 0 A unless this script renews
LINK = 20  # s after linking or a new offer until the state tells whether a car is there
RECHECK = 900  # s between checks at 0 A whether an idle car is still there
DONE = 300  # s a car takes nothing of the power on offer before it counts as finished
PREHEAT = 1200  # s a finished car may draw 6 A again without evcc: longer than evcc's 15 minutes old Tesla data
SURE = 120  # s evcc's on or off must last after that: it switches back and forth while it looks
QUIET = 120  # s of silence before asking for the plug: the car stops after 60
LOST = 300  # s without an answer from the charger before restarting TWCManager
EVCC_LOST = 900  # s without evcc before charging at night on our own
NIGHT = range(0, 7)  # local hours for that

log = logging.getLogger("twc-guard")


class Guard:
    def __init__(self):
        self.offer = 0
        self.changed = self.hold_until = float("-inf")
        self.low_since = self.high_since = None

    def _set(self, now, amps):
        if amps != self.offer:
            self.offer, self.changed = amps, now
            self.high_since = None
        return self.offer

    def step(self, now, phases, car, wanted):
        """Amps to offer. phases is None when the meter gives no fresh reading."""
        wanted = min(int(wanted), MAX)
        if wanted < MIN:
            self.low_since = None
            return self._set(now, 0)
        if phases is not None and now - self.changed < SETTLE:
            return self._set(now, min(self.offer, wanted))

        room = int(FUSE - max(phases) + car) if phases is not None else 0
        if room < MIN:
            self.high_since = None
            if not self.offer:
                return 0
            if self.low_since is None:
                self.low_since = now
            if now - self.low_since >= STEADY:
                self.low_since, self.hold_until = None, now + HOLD
                return self._set(now, 0)
            return self._set(now, MIN)

        self.low_since = None
        target = min(room, wanted)
        if not self.offer:
            return self._set(now, target) if now >= self.hold_until else 0
        if target <= self.offer:
            self.high_since = None
            return self._set(now, target)
        if self.high_since is None:
            self.high_since = now
        return self._set(now, target) if now - self.high_since >= STEADY else self.offer


class Link:
    """Whether to talk to the Wall Connector, and whether a car is plugged in."""

    def __init__(self, now):
        self.talk, self.since, self.plugged = True, now, None  # not known yet
        self.offer = 0
        self.checking, self.recheck = False, float("-inf")
        self.idle_since, self.finished = None, False  # the car takes nothing although it could
        self.charged = False  # the car took power since the last silence

    def may_ask(self, now):
        return not self.talk and now - self.since >= QUIET

    def step(self, now, state, offer, car=0.0, room=False):
        """state is None while the charger is silent. room: 6 A more fit under the fuse.

        self.offer is what to send: 0 A while checking, 6 A to a car that has finished.
        State 0 means "no car" only at 0 A, with power on offer an idle car gives it too.
        """
        if state is not None and now - self.since >= LINK:
            if state or not self.offer:
                self.plugged, self.checking = state != 0, False
            elif now >= self.recheck:
                self.checking, self.recheck = True, now + RECHECK
        if self.checking and state is None and not offer and now - self.since >= LINK:
            self.checking = False  # no answer to wait for, and only silence stops the car
        if not self.talk or self.plugged is False:
            self.charged = False
        elif car > 1:
            self.charged = True
        if not self.talk or self.plugged is False or car > 1:
            self.idle_since, self.finished = None, False
        elif state is None:
            self.idle_since = None  # not known what the car takes
        elif self.idle_since is None:
            self.idle_since = now if self.offer else None
        elif now - self.idle_since >= DONE:
            self.finished = True
        # it stopped by itself just before evcc switched off: wait and see if it has finished
        stopping = self.charged and self.idle_since not in (None, now)
        if self.checking:
            offer = 0
        elif not offer and room and (self.finished or stopping):
            offer = MIN
        # the car holds its last current for a minute of silence: lower it to 6 A first
        talk = self.checking or bool(offer or self.offer) or not self.plugged
        if offer != self.offer or talk != self.talk:
            self.since = now
        self.offer, self.talk = offer, talk
        return talk


class Preheat:
    """What to ask of the guard when a finished car draws power again.

    That is preheating, or charging after its limit was raised. Only evcc can tell, from
    Tesla data up to 15 minutes old: so 6 A for PREHEAT, then what evcc wants.
    """

    def __init__(self):
        self.on, self.since = False, float("-inf")  # evcc's request and its last change
        self.until = None

    def step(self, now, wanted, car, link):
        """link: as the last step left it."""
        if (wanted >= MIN) != self.on:
            self.on, self.since = not self.on, now
        sure = now - self.since >= SURE
        if link.finished and car > 1:
            self.until = now + PREHEAT
        if link.plugged is False:
            self.until = None
        if self.until is None:
            return wanted
        if not link.talk:  # stopped for lack of room: only evcc starts it again
            self.until = min(self.until, now)
        if self.on and sure:
            return wanted
        # stays set when over: evcc may still switch on briefly, that must not start the car
        return 0 if now >= self.until else MIN


class Relief:
    """Whether to pause the floor heating: most of the big loads share phase 1."""

    def __init__(self):
        self.since = None

    def step(self, now, load):
        """load: A on phase 1 without the car, None when unknown."""
        if load is None or load <= FUSE - MIN:
            self.since = None
            return False
        if self.since is None:
            self.since = now
        if now - self.since < STEADY:
            return False
        self.since = now  # no use in asking more often
        return True


def wanted_amps(request, lost_for, hour):
    """Amps evcc asks for, or None to keep the last request."""
    if request is not None:
        return request.get("maxcurrent", MAX) if request["enable"] else 0
    if lost_for < EVCC_LOST:
        return None
    return MAX if hour in NIGHT else 0


def car_status(plugged, amps):
    """evcc's status letter, None while it is not known yet whether a car is there."""
    if amps > 1:
        return "C"
    return None if plugged is None else "B" if plugged else "A"


def which_car(vin, own):
    """0 unknown, 1 our own car, 2 another one."""
    return 0 if not vin else 1 if vin == own else 2


def http(url, data=None, headers={}):
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.read()


def read_phases(url):
    outputs = {o["name"]: o["value"] for o in json.loads(http(url + "/status?outputs="))["outputs"]}
    # abs: a sensor mounted the wrong way round must not hide load
    phases = [abs(float(outputs[phase])) for phase in ("l1", "l2", "l3")]
    if not all(map(math.isfinite, phases)):  # max() would skip a NaN
        raise ValueError(f"invalid reading {phases}")
    return phases


def read_charger(url):
    """State, amps and the charging car's VIN ("" if unknown), None while the charger is silent."""
    for name, twc in json.loads(http(url + "/api/getSlaveTWCs")).items():
        if name != "total" and twc["lastHeartbeat"] < 30:
            return int(twc["state"]), float(twc["reportedAmpsActual"]), twc.get("currentVIN", "")
    return None


def plug_question(twc):
    """The charger's "plug state" question: github.com/ukoda/TWCProtocolMonitor."""
    message = bytes.fromhex("fbb47777" + twc) + bytes(9)
    message += bytes([sum(message[1:]) & 255])
    message = message.replace(b"\xdb", b"\xdb\xdd").replace(b"\xc0", b"\xdb\xdc")
    return b"\xc0" + message + b"\xc0\xfe"


def parse_plug(data, twc):
    for message in data.split(b"\xc0"):
        message = message.replace(b"\xdb\xdc", b"\xc0").replace(b"\xdb\xdd", b"\xdb")
        if (len(message) == 16 and message.startswith(bytes.fromhex("fdb4" + twc))
                and sum(message[1:-1]) & 255 == message[-1]):
            return message[4]
    return None


def read_plug(port, twc):
    """Ask past TWCManager, so only while it is stopped."""
    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        mode = termios.CS8 | termios.CREAD | termios.CLOCAL
        chars = termios.tcgetattr(fd)[6]
        termios.tcsetattr(fd, termios.TCSANOW, [0, 0, mode, 0, termios.B9600, termios.B9600, chars])
        termios.tcflush(fd, termios.TCIOFLUSH)
        os.write(fd, plug_question(twc))
        data, end = b"", time.monotonic() + 1  # it answers within half a second
        while (left := end - time.monotonic()) > 0:
            if select.select([fd], [], [], left)[0]:
                data += os.read(fd, 512)
        return parse_plug(data, twc)
    finally:
        os.close(fd)


def offer_charger(url, amps):
    if amps:
        body = json.dumps({"chargeNowRate": amps, "chargeNowDuration": LEASE}).encode()
        http(url + "/api/chargeNow", body)
    else:
        http(url + "/api/cancelChargeNow", b"{}")


def heating_on(url):
    return json.loads(http(url + "/rpc/Switch.GetStatus?id=0"))["output"]


def pause_heating(url):
    """The Shelly's own timer ends the pause; an "off" from its price script cancels it."""
    if heating_on(url):
        off = url + "/rpc/Switch.Set?id=0&on=false"
        if not json.loads(http(off + f"&toggle_after={PAUSE}"))["was_on"]:
            http(off)  # the script was faster: without this the timer would undo its "off"
            return
        log.info("floor heating paused for %s s", PAUSE)


def set_link(talk):
    subprocess.run(["systemctl", "start" if talk else "stop", "twcmanager"], check=True, timeout=30)


def restart_twcmanager():
    """It does not notice when the USB adapter stops reading: only opening the port again helps."""
    subprocess.run(["systemctl", "restart", "twcmanager"], check=True, timeout=30)


def parse_request(node):
    """evcc writes only changes, so a missing value means it has not asked for power."""
    values = node if isinstance(node, dict) else {}
    values = {k: float(v["value"]) for k, v in values.items() if v["value"] is not None}
    return {"enable": 0, **values}


def read_request(url, headers):
    return parse_request(json.loads(http(url + "/input/get?node=evcc", headers=headers)))


def post_status(url, headers, values):
    query = urllib.parse.urlencode({"node": "twc", "fulljson": json.dumps(values)})
    http(url + "/input/post", query.encode(), headers)


def attempt(what, function, *args):
    try:
        return function(*args)
    except Exception as error:  # any broken source counts as "no reading"
        log.warning("%s: %s", what, error)
        return None


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    iotawatt = os.environ["IOTAWATT_URL"]
    twc = os.environ.get("TWCMANAGER_URL", "http://127.0.0.1:8080")
    twc_id = os.environ["TWC_ID"]
    shelly = os.environ.get("SHELLY_URL")
    own_vin = os.environ.get("CAR_VIN", "").strip().upper()
    emoncms = os.environ["EMONCMS_URL"]
    headers = {"Authorization": "Bearer " + os.environ["EMONCMS_KEY"]}

    guard, link, relief, preheat = Guard(), Link(time.monotonic()), Relief(), Preheat()
    wanted, last_evcc, last, renewed = 0, time.monotonic(), None, 0
    last_vin, last_plug, shelly_checked, heard = "", None, float("-inf"), time.monotonic()
    while True:
        now = time.monotonic()
        charger = attempt("charger", read_charger, twc) if link.talk else None
        if charger or not link.talk:
            heard = now
        elif now - heard >= LOST:
            log.warning("no answer from the charger for %s s, restarting TWCManager", LOST)
            attempt("TWCManager", restart_twcmanager)
            heard = link.since = time.monotonic()  # the state counts only a while after linking
        phases = attempt("IoTaWatt", read_phases, iotawatt)
        ask = last == (False, 0) and link.may_ask(now)  # last: TWCManager has really stopped
        plug = attempt("plug", read_plug, "/dev/ttyUSB0", twc_id) if ask else None
        if plug not in (None, last_plug):
            log.info("plug state %s", plug)
            last_plug = plug
        request = attempt("emoncms", read_request, emoncms, headers)
        if request is not None:
            last_evcc = now
        asked = wanted_amps(request, now - last_evcc, time.localtime().tm_hour)
        wanted = wanted if asked is None else asked

        state, car, vin = charger or (0, 0, "")
        if vin and vin != last_vin:
            log.info("charging car %s", vin)
        last_vin = vin
        offer = guard.step(now, phases, car, preheat.step(now, wanted, car, link))
        room = phases is not None and max(phases) + MIN <= FUSE
        talk = link.step(now, charger and state, offer, car, room)
        offer = link.offer
        if (talk, offer) != last:
            log.info("offer %s A%s (evcc %s A, phases %s, car %s A)", offer,
                     "" if talk else ", silent", wanted, phases, car)
        if (talk, offer) != last or now - renewed >= LEASE / 3:
            try:
                set_link(talk)
                if talk:
                    offer_charger(twc, offer)
                last, renewed = (talk, offer), now
            except Exception as error:  # TWCManager needs a few seconds to start
                log.warning("TWCManager: %s", error)
                if not talk:
                    link.since = now  # not silent yet
        letter = car_status(link.plugged, car)
        if letter and (charger or not talk):
            status = {"status": "ABC".index(letter), "state": state,
                      "enabled": int(wanted >= MIN), "offer": offer, "car": car}
            if own_vin:
                status["vehicle"] = which_car(vin, own_vin)
            if plug is not None:
                status["plug"] = plug  # only for the graph: it changes by itself
            if shelly and now - shelly_checked >= SHELLY_CHECK:
                shelly_checked = now
                if attempt("Shelly", heating_on, shelly) is not None:
                    status["shelly"] = 1  # emoncms keeps the time of the last one
            attempt("status", post_status, emoncms, headers, status)
        # without an answer the car may be part of the load: then only more than FUSE counts
        car_share = car if charger or not link.talk else MIN
        if relief.step(now, phases and phases[0] - car_share) and shelly:
            attempt("Shelly", pause_heating, shelly)
        time.sleep(max(0, 10 - (time.monotonic() - now)))


if __name__ == "__main__":
    main()
