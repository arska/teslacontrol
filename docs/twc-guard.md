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
in. Unplugging during silence goes unseen until the next charge starts.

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
```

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

## First night, 2026-12-24

evcc started the car after almost 6 hours of silence and charged 13.5 kWh at
8.1 cents/kWh. At 04:12 a big load pushed phase 1 to 38 A. The guard lowered the
car from 16 to 10 A, and the phase was back at 33 A in the next 10 s reading.

## Not tested yet

- Whether the car still starts after a third stop in one session.
