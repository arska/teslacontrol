# Wall Connector control without Tesla

```
evcc (cloud) <--> emoncms inputs <--> twc_guard.py (Pi) --> TWCManager --RS485--> Wall Connector
                                            ^
                                  IoTaWatt (LAN), amps per phase
```

evcc decides when to charge: "smart" follows the plan and the spot price,
"immediate" charges now. `pi/twc_guard.py` runs on the Raspberry Pi `twc` and
never offers more than the fullest phase has left under 34 A. It works while
Tesla is unreachable.

| What fails | What happens |
|---|---|
| IoTaWatt | 6 A at once, off after a minute |
| twc_guard.py | systemd stops TWCManager with it, the car stops after a minute; the guard restarts after 5 s |
| TWCManager or the Pi | the Wall Connector stops by itself after a minute without a master |
| internet or emoncms | the last request stays for 15 minutes, then 16 A from 00:00 to 07:00 |
| twc_guard.py or the Pi for 10 minutes | the alert `TwcGuardSilent` arrives on Telegram |
| evcc alone | the last request stays; the evcc alerts report it |

After a stop for lack of room the guard waits 15 minutes, because the car
refuses to charge after a few stops in one session.

If emoncms loses the request, charging pauses until evcc notices and asks again.
The guard assumes the car draws the same current on all 3 phases, like the S85d.
A car charging on one phase needs a per-phase calculation first.

**"Off" means silence.** A Gen2 Wall Connector takes 0 A as 6 A, so the guard
lowers the car to 6 A and then stops TWCManager. Measured on 2026-12-23 with the
S85d:

- The car stops 60 s after the last message and starts 15 to 20 s after TWCManager
  is back, also when it was plugged in during the silence.
- During that minute it keeps its last current, hence the step to 6 A first.
- While it waits, the car shows "Unable to charge - No primary Wall Connector" and
  the app "Ladefehler - Kein Strom". That is expected.
- Lowering 16 A to 6 A takes about 3 s, raising about 10 s.
- TWCManager's docs say a Tesla refuses to charge after about three such stops
  until it is plugged in again. Two in a row were fine. Each gap in evcc's plan
  uses one.

The guard keeps talking while no car is connected, so it sees a car being plugged
in. After two minutes of silence it asks the charger for its "plug state" every 10
seconds. That offers no power: on 2026-12-24 the car stayed off through 15 minutes
of questions. The layout is in
[TWCProtocolMonitor](https://github.com/ukoda/TWCProtocolMonitor/blob/HEAD/Protocol.md).

| Car, without a master | Plug state |
|---|---|
| plugged in, not charging | 3 |
| unplugged | 2, within 10 s |
| plugged in again | still 2, the charger blinks red 4 times |
| plugged in while the guard talked, then off | mostly 2, for 40 minutes |

So 2 only makes the guard talk again and look at 0 A for 20 s before it reports the
car as gone. Each look can start the car for a moment, so one that finds the car is the
last until the next charge or until the car is gone. A look that was cut short is
repeated after 15 minutes. The guard asks only while every phase has room for the 6 A
such a start takes.

**Known gap:** after a look that found the car, an unplug is missed until evcc next asks
for power. Until 2026-12-24 a 3 in between allowed another look, and the car started a
second time while it just stood there. The guard logs each change of the answer:
`journalctl -u twc-guard | grep "plug state"`. The Pi keeps that log in memory, not on
the SD card.

The two minutes are there because the car stops only after 60 s of silence, and a
question in that time might keep it charging.

The guard trusts the charger's state only 20 s after linking or a new offer.
State 0 means "no car" only at 0 A, measured on 2026-12-24:

| Car | 6 A or more on offer | 0 A on offer |
|---|---|---|
| plugged in, not charging | 9, then 0 after 12 s | 9 after 3 s |
| unplugged | 0 | 0 |

So when state 0 comes while power is on offer, the guard offers 0 A for 20 s and
looks again before it tells evcc that the car is gone. While the state stays 0, it
repeats that every 15 minutes, so a later unplug shows up within that time.

evcc can only load the car while Tesla answers. If evcc restarts while Tesla refuses, the
plan is gone and "smart" never charges until the next restart.

## Install on the Pi

```bash
scp pi/twc_guard.py pi/twc-guard.service pi/twcmanager-local.conf arska@<pi>:
sudo install -m 644 twc_guard.py /usr/local/lib/
sudo install -m 644 twc-guard.service /etc/systemd/system/
sudo install -D -m 644 twcmanager-local.conf /etc/systemd/system/twcmanager.service.d/local.conf
sudo install -m 600 /dev/null /etc/twc-guard.env   # then fill it, see below
sudo systemctl daemon-reload
sudo systemctl disable twcmanager   # the guard starts and stops it
sudo systemctl enable --now twc-guard
```

`/etc/twc-guard.env`:

```
IOTAWATT_URL=http://192.168.88.23
EMONCMS_URL=https://emoncms.aukia.com
EMONCMS_KEY=<emoncms read & write key>
TWC_ID=<the charger's 4 digits, "TWC 1234" in the log of twcmanager>
SHELLY_URL=http://<shelly>
```

`SHELLY_URL` is optional, see "Floor heating".

The guard does not start without the first four, and then nothing charges. So add a new one
before installing a script that needs it.

TWCManager must be set to "Do not charge" outside its schedule
(`nonScheduledAction` 2) and must have no schedule of its own (`scheduledAmpsMax`
0). Otherwise it may offer more than the guard allows.

TWCManager's web page on port 8080 has no login. `twcmanager-local.conf` closes it
to everything but the Pi itself. To open it from a laptop:
`ssh -L 8080:127.0.0.1:8080 arska@<pi>`.

### Updates

Debian installs security updates by itself:

```bash
sudo apt install unattended-upgrades
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' |
  sudo tee /etc/apt/apt.conf.d/20auto-upgrades
```

It never reboots, and leaves the Raspberry Pi kernel and firmware alone. An update
of Docker restarts Home Assistant, not the guard. The guard, TWCManager and Home
Assistant are updated by hand, because a bad version there stops the charging or
the fuse protection while nobody is watching.

## evcc

Add the charger in the UI as a user-defined device and select it in the
loadpoint in place of the Tesla one. It holds the write key, so it stays in
evcc's database. A restart of evcc is needed afterwards.

```yaml
status:
  source: http
  uri: http://emoncms.arska-teslacontrol.svc.cluster.local:8080/input/get?node=twc
  headers:
    Authorization: Bearer <WRITE_KEY>
  jq: if (now - .status.time) > 120 then error("charger status stale") else ["A","B","C"][.status.value] end
enabled:   # same source, uri and headers
  jq: .enabled.value == 1
enable:
  source: http
  uri: http://emoncms.arska-teslacontrol.svc.cluster.local:8080/input/post
  method: POST
  headers:
    Authorization: Bearer <WRITE_KEY>
    Content-Type: application/x-www-form-urlencoded
  body: node=evcc&fulljson={"enable":${enable:%d}}
maxcurrent:   # same source, uri, method and headers
  body: node=evcc&fulljson={"maxcurrent":${maxcurrent}}
```

Also needed: tariff `nordpool`, region `FI`; default mode "smart"; a repeating
plan on the vehicle. In the car: scheduled charging off, or it waits for its own
start time, and the current at 16 A, because the lower of the two limits counts.

## Floor heating

Lowering the car is not always enough: in the 30 days to 2026-12-25 the house alone
kept phase 1 above 34 A for 29 minutes, at up to 43 A. The hall floor and the
whirlpool take 12 A each there. So when phase 1 carries more than 28 A without the car
for a minute, the guard switches the floor heating off for 15 minutes. With 28 A the car
still has its 6 A.

- The heating hangs on one Shelly Plus 1. Its script from porssari.fi picks the cheap
  hours and switches the relay only when its plan changes, so it does not undo a pause.
- The Shelly's own timer (`toggle_after`) ends the pause, also when the Pi is down. An
  "off" from the script during the pause cancels the timer (tested on 2026-12-25), so
  the heating does not come back in an expensive hour.
- On the data of those 30 days this leaves 2 minutes above 34 A, at up to 36 A, for
  about 80 pauses. It assumes that the Shelly switches both floors on phase 1.

Give the Shelly a fixed address in the router.

## TeslaMate

TeslaMate looks at an idle car only every 21 minutes, so it misses the start of
many drives. evcc's config therefore has a second notification service, which makes
it look every 15 seconds for 15 minutes:

```yaml
- type: custom
  send:
    source: http
    uri: http://teslamate:4000/api/car/2/logging/resume
    method: PUT
```

evcc calls it on every event (connected, started, stopped, disconnected), not only on
"disconnected". While charging has been off
for two minutes or more, an unplug takes up to about 70 seconds to get there: 10 until
the guard asks, 20 to 30 for its check, 30 for evcc. Right after a stop, the two minutes
of silence come on top. With power on offer and an idle car it can take 15 minutes, see
above. Drives that start
elsewhere are not covered.

## First night, 2026-12-24

evcc started the car after almost 6 hours of silence and charged 13.5 kWh at
8.1 cents/kWh. At 04:12 a big load pushed phase 1 to 38 A. The guard lowered the
car from 16 to 10 A, and the phase was back at 33 A in the next 10 s reading.

## Not tested yet

- Whether the car still starts after a third stop in one session.
