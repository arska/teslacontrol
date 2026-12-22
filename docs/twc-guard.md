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
| twc_guard.py | TWCManager's charge-now rate expires, off within 90 s |
| TWCManager or the Pi | the Wall Connector stops by itself without a master (not tested yet) |
| internet or emoncms | the last request stays for 15 minutes, then 16 A from 00:00 to 07:00 |
| evcc alone | the last request stays; the evcc alerts report it |

After a stop for lack of room the guard waits 15 minutes, because the car
refuses to charge after a few stops in one session.

If emoncms loses the request, charging pauses until evcc notices and asks again.
The guard assumes the car draws the same current on all 3 phases, like the S85d.
A car charging on one phase needs a per-phase calculation first.

## Install on the Pi

```bash
scp pi/twc_guard.py pi/twc-guard.service arska@<pi>:
sudo install -m 644 twc_guard.py /usr/local/lib/
sudo install -m 644 twc-guard.service /etc/systemd/system/
sudo install -m 600 /dev/null /etc/twc-guard.env   # then fill it, see below
sudo systemctl enable --now twc-guard
```

`/etc/twc-guard.env`:

```
IOTAWATT_URL=http://192.168.88.23
EMONCMS_URL=https://emoncms.aukia.com
EMONCMS_KEY=<emoncms read & write key>
```

TWCManager must be set to "Do not charge" outside its schedule
(`nonScheduledAction` 2), otherwise the charge does not end when the guard dies.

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
plan on the vehicle; scheduled charging off in the car, or it waits for its own
start time.

## To check on the real charger

- Which state it reports with no car, and with a car while 0 A is offered.
  State 0 is sent to evcc as "no car", and evcc never starts a charge then.
- Whether the car starts by itself after hours at 0 A.
- That the current drops when the water heater or the spa switches on.
