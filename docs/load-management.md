# Load management: keep the main fuse from tripping

On 2026-11-23 one phase of the 35A main fuse tripped: the Tesla, the water
heater and the spa together drew over 40A on that phase. evcc now throttles the
Tesla so the house stays under the limit.

## How it works

```
IoTaWatt (LAN) --10s--> emoncms --HTTP, in-cluster--> evcc circuit "main"
                                                         |
                                       Tesla Fleet API <-+ set charge amps
```

- An evcc **circuit** has `maxCurrent: 34` and a **meter** that reports the
  whole house's per-phase current, including the car. The 1A margin under the
  35A fuse covers watts ÷ volts reading low for motor loads. A larger margin
  costs about 690 W of charge power per amp, because the car is throttled on
  all 3 phases while only L1 is full. Overshooting during evcc's reaction time
  is fine: a 35A breaker carries 1.13× (39.5A) for at least an hour.
- Each cycle (60s) evcc caps the Tesla's current so the highest phase stays
  under 34A. If there isn't room even for the car's minimum current (6A), evcc
  pauses charging and resumes when there is.
- **Fail-safe:** if the meter errors for longer than the circuit `timeout`
  (default 1 minute), evcc sets the circuit's current to MaxFloat64 and allows
  0A, so charging stops (`core/circuit/circuit.go`, `overloadOnError`). The
  `jq` below turns emoncms data older than 60s into an error, so a silent
  IoTaWatt stops charging after about 2 minutes instead of evcc running on an
  old reading.
- Response time is roughly 10s (IoTaWatt post) + 60s (evcc cycle) + a few
  seconds (Tesla command). A 35A fuse at 40–45A trips thermally in minutes, so
  that is fast enough. A short spike is not what tripped it.

## evcc configuration

The meter and circuit live in `evcc.yaml` inside `evcc/secret.sops.yaml`
(`sops evcc/secret.sops.yaml`), because the meter URLs carry the emoncms read
API key.

### emoncms feeds

IoTaWatt posts every 10s, all values in watts except the voltage.

| Feed | Input | Meaning |
|---|---|---|
| 17 | `sync` | IoTaWatt reference voltage (226–228 V) |
| 18, 19, 20 | `L1`, `L2`, `L3` | Mains per phase |
| 29 | `autoL1` | Tesla (CT on L1 only; it charges on 3 phases) |
| 28 | `poreallasL1` | Spa |
| 26 | `lvvL1` | Water heater, switches on at 02:00 every night |
| 27 | `lattiaETL1` | Floor heating ET |
| 24 | `lattiaSaunaL1` | Floor heating sauna |
| 21, 30 | `ILPL3`, `ILP2L2` | Heat pumps |
| 22, 23, 25 | `patteriOHL2`, `lattiaWCl3`, `patteriTKL3` | Other heaters |

Every heavy load sits on L1, which is why L1 is the phase that trips. On
2026-11-25 at 21:14 the floor heating switched on while the car and spa were
running, and L1 held 8.76 kW (38.7 A) for over 10 minutes.

### Meter and circuit

Every reading uses `feed/list.json`, which returns all feeds with their latest
`time` and `value` in one response. Current per phase is the phase's watts
divided by the measured voltage (feed 17). The `fabs` keeps a CT mounted the
wrong way round from hiding load. Data older than 60s becomes an error, which
evcc turns into "circuit overloaded" after its 1-minute timeout, so charging
stops.

```yaml
meters:
  - name: house
    type: custom
    power:
      source: http
      uri: http://emoncms.arska-teslacontrol.svc.cluster.local:8080/feed/list.json?apikey=<READ_KEY>
      jq: '(map({key: .id, value: .}) | from_entries) as $f | if (now - $f["18"].time) > 60 then error("emoncms feeds stale") else ($f["18"].value + $f["19"].value + $f["20"].value) end'
    currents:   # same uri, feed 18 / 19 / 20 divided by feed 17
      - source: http
        uri: http://emoncms.arska-teslacontrol.svc.cluster.local:8080/feed/list.json?apikey=<READ_KEY>
        jq: '(map({key: .id, value: .}) | from_entries) as $f | if (now - $f["18"].time) > 60 then error("emoncms feeds stale") else ($f["18"].value / $f["17"].value | fabs) end'
      # ... L2 with $f["19"], L3 with $f["20"]

circuits:
  - name: main
    title: Hauptsicherung
    maxCurrent: 34
    meter: house
```

A second meter gives the loadpoint real charge power: feed 29 × 3, because the
car's CT sits on L1 only and the car charges evenly on 3 phases. It is wrong if
the car ever charges on 1 phase. It lives in evcc's database, not in
`evcc.yaml`: the loadpoint's meter picker only offers UI-created meters, so it
was added there as a user-defined device (Add meter in the loadpoint dialog):

```yaml
power:
  source: http
  uri: http://emoncms.arska-teslacontrol.svc.cluster.local:8080/feed/list.json?apikey=<READ_KEY>
  jq: '(map({key: .id, value: .}) | from_entries) as $f | if (now - $f["29"].time) > 60 then error("emoncms feeds stale") else ($f["29"].value * 3 | fabs) end'
currents:   # same entry three times, one per phase
  - source: http
    uri: http://emoncms.arska-teslacontrol.svc.cluster.local:8080/feed/list.json?apikey=<READ_KEY>
    jq: '(map({key: .id, value: .}) | from_entries) as $f | if (now - $f["29"].time) > 60 then error("emoncms feeds stale") else ($f["29"].value / $f["17"].value | fabs) end'
```

**The `currents` are what stops the car from cycling.** evcc's limit is the
car's own current plus the spare room on the fuse. Without measured currents it
assumes the car draws 0A unless the status is "charging"
(`actualMaxChargeCurrent()` in `core/loadpoint.go`), and after a start Tesla
still reports "connected" for up to 3 minutes. evcc then counted the car as
house load, stopped it, saw room and started it again a minute later. From
2026-11-25 to 2026-11-30, 39 of 54 stops happened with the status at
"connected" while the car drew over 1 kW. Added on 2026-11-30.

A loadpoint change in the UI takes effect after an evcc restart
(`oc rollout restart deploy/evcc`).

The URL goes to the emoncms Service directly, so it bypasses oauth2-proxy and
works over plain HTTP inside the cluster. The read key is `users.apikey_read`
in the emoncms database.

**The loadpoint must reference the circuit.** The Tesla loadpoint is configured
in the evcc UI (stored in evcc's database), so select circuit `main` in its
settings there. evcc does not assign loadpoints to the root circuit by itself
(`core/loadpoint.go`, `CircuitRef`). Without that, the circuit only measures
and nothing is throttled, while `EvccCircuitMissing` stays silent because the
circuit exists.

Notes:

- After an evcc restart while the car was charging, evcc briefly stopped it: it
  started with an offered current of 0, so it counted the car's draw, which the
  house meter already includes, a second time. Seen on 2026-11-25 at 21:30,
  before the charge meter reported `currents`; not retested since.
- `interval` is one fixed ticker for evcc's whole loop (`core/site.go`), so it
  cannot be shorter while charging and longer while idle.
- `interval: 60s` (top of `evcc.yaml`) sets how often evcc reads the meter and
  the car. Each cycle costs one billed Tesla `vehicle_data` call, because the
  Vehicle API-only charger reads its status from the car.
- Every change of charge current is a paid Fleet API command (about €0.001).

## Tesla wake-ups: off, the car starts charging itself

Since 2026-12-07 evcc never wakes the car: the vehicle S85d has
`wakeupdisabled: true` (the "Disable wake-up calls" advanced option in the UI,
feature `WakeUpDisabled`) and the loadpoint and vehicle default mode is `now`.
The car's own scheduled charging (Tesla app) decides when to charge, and evcc
only throttles it for the fuse while it charges. evcc's plan and price
optimization are not used.

Why: when a set-current or start command fails because the car is asleep or
offline, evcc sends a wake-up on every cycle, with no limit and no back-off
(`setLimit` in `core/loadpoint.go`, upstream issue evcc-io/evcc#36972). Tesla
answers 408 both for a sleeping and an offline car, and an offline car never
wakes. The car was offline overnight on 2026-12-04/05 and 2026-12-06/07, and
the wake-ups cost about 12 EUR and 10 EUR in Fleet API credits, more than the
plan saved on power.

While the car sleeps, evcc still logs `set charge current limit 16A: asleep`
once per cycle: the command is retried every minute, without a wake-up.

## Checking it works

1. evcc UI → the loadpoint shows the circuit, and the evcc log shows
   `circuit` lines with `current: ...A` at debug level.
2. `curl -s http://evcc...:7070/api/state | jq .circuits` (from a pod in the
   namespace) shows `main` with `current` close to the IoTaWatt reading.
3. Prometheus has `evcc_circuit_current{circuit="main"}`.
4. While charging, switch on the water heater: within about a minute the
   Tesla's charge current drops.

## Alerts

In `monitoring/prometheusrule.yaml`, fed by `evcc_circuit_*` from
json_exporter (`monitoring/json-exporter.yaml`):

- `EvccCircuitOverCurrent` (critical): over `maxCurrent` for 2 minutes. evcc
  couldn't fix it: the car didn't respond, or the spa and water heater alone are
  over the limit.
- `EvccCircuitMeterStale`: evcc has no fresh reading and has stopped charging.
- `EvccCircuitMissing`: evcc has no current-limited circuit at all, for example
  after a config change lost it.
