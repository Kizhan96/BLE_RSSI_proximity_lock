# BLE Proximity Lock

Bluetooth Low Energy proximity monitor for Windows. Locks your PC when you walk away from it.

Uses a BLE beacon to measure signal strength (RSSI). When the signal drops below a threshold — or the beacon is lost — it locks your workstation.

## Read this first: wearables advertise rarely

The single most important setting is `--timeout`.

A phone broadcasts BLE several times per second. **A smartwatch does not.**
Measured on an Amazfit GTR 2e over a 120 s capture:

```
t = 6.7  11.7  22.7  27.7  42.6  47.5  57.4  62.4  66.7  76.6  81.5  91.5  96.4  101.4
        gaps:  5    11     5    15     5    10     5     4    10     5    10     5   seconds
```

Gaps of 11 and 15 seconds are completely normal for this watch. If
`--timeout` is set below that (the original code used **5 s**), the tool
decides you have left and locks the workstation while you are sitting at
your desk. That is the classic "it locks randomly" symptom.

Defaults are tuned for this behaviour: `--timeout=25`.

The watch also sends **each advertisement twice** (two advertising sets,
one carrying the name and one without). Those duplicates are collapsed, so
`--lock-count` counts real observations rather than raw packets.

## Target selection

| Option | Use when |
|--------|----------|
| `--addr=MAC` | The device has a fixed BLE address (**typical for Amazfit**) |
| `--fp=HEX` | The device rotates its address (Android phones usually do) |
| `--name=NAME` | Fallback when the payload is unstable or absent |
| `--beacon=UUID` | iBeacon only |

Run `scan` and read the `MACs` column: more than 1 means the address rotates,
so use `--fp`. One means `--addr` is fine.

Note that on some devices the manufacturer payload embeds the MAC address
itself, which makes `--fp` rotate along with it. If `scan` shows an `FPs`
column greater than 1 with a varying leading byte, prefer `--addr` or
`--name`.

## Features

- **Tray mode** — runs in the background with a system tray icon
- **Console mode** — interactive live display of RSSI values
- **Auto-lock** — locks Windows when signal is weak or the beacon disappears
- **Median filtering** — kills RSSI spikes that would otherwise false-trigger
- **Hysteresis** — separate lock and re-arm thresholds, no flapping around the border
- **Duplicate collapse** — double advertising sets count once
- **Scan mode** — shows which nearby devices rotate their MAC, prints the `--fp` value
- **Dynamic icon** — tray shows current RSSI value; color indicates lock state
- **Single-click toggle** — left-click the tray icon to start/stop monitoring

## Requirements

- **Windows 10/11**
- **Python 3.10+**
- **Bluetooth adapter**

```
pip install bleak pystray pillow
```

## Setup

### 1. Find your watch

```
py ble_monitor.py scan 30
```

```
Name                 RSSI     MACs  FPs  Pkts   Signal  Fingerprint
------------------------------------------------------------------------------
Amazfit GTR 2e        -48 dBm  1     5    28      |||||   m0157:010a03ff|s0000fee0...:210f0000
Pixel 10a             -64 dBm  2     1    53      ||||    m0157:...
JBL Speaker           -84 dBm  1     1    5      |||     s0000fcf1...:044b7c5c

MACs = 1 everywhere: no address randomization seen, --addr is safe.
```

Devices advertising with a low `Pkts` column are the slow ones — those are
the ones that need a large `--timeout`.

### 2. Run it

For the GTR 2e specifically:

```
py ble_monitor.py --addr=CC:8B:1E:78:FA:50 --lock=-63 --timeout=25
```

Left-click the tray icon to start/stop monitoring. Right-click for menu.

Tray colors: **green** = monitoring, **yellow** = low signal, **red** = LOCKED, **grey** = stopped.

## Measured behaviour (Amazfit GTR 2e)

Calibration run — sitting at the desk, then walking into another room, then
returning. Raw CSV from `--log`:

```
за столом:    медиана -50 -48 -54 -51 -48 -48 -48 -48 -48 -48 -48
отошёл:       медиана -70 -76 -68
вернулся:     медиана -44 -39
```

At the desk the signal is tight, around **-48..-54 dBm**. In another room it is
**-68..-76 dBm**. That is a clean 14 dB gap, so `--lock=-60` sits in the middle
with room on both sides.

Note that raw samples at the desk span a much wider -44..-78 dBm because the
watch is on your wrist: turning your arm changes the reading by tens of dB.
That is why the threshold is applied to the **filtered** value, not the raw one.

In the other room the watch also went **silent for 75 seconds**, so in practice
the lock is triggered by the "no packets" path rather than by RSSI. That makes
the threshold far less critical than it looks — a whole grid of `--lock` from
-56 to -65 and `--hold` from 10 to 40 produced identical timing on this data.

Two adapter quirks handled here:

- **`RSSI = -127` means "not measurable"** in the Bluetooth spec. The Realtek
  adapter reports it as a normal number, which looks like maximum distance.
  Samples at or below -125 dBm are discarded.
- **Each advertisement arrives twice** (two advertising sets, one carrying the
  name and one without). Duplicates within 0.6 s are collapsed, otherwise the
  strike counter advances twice per real observation.

## Calibration

```
py ble_monitor.py --console --addr=CC:8B:1E:78:FA:50 --median=3 --log=cal.csv
```

Do three phases of about a minute each: sit at the desk, walk 3-5 metres away,
come back. Then compare the medians and put `--lock` between them.

`--dry-run` reports what would lock (tray turns red, console prints
`DRY-RUN (would lock!)`) but never actually locks the workstation. Use it while
tuning, then drop the flag.

## Autostart

A scheduled task `BLEProximityLock` runs the tray app at logon:

```
py ble_monitor.py --addr=CC:8B:1E:78:FA:50 --lock=-60 --hold=30 --timeout=25 --median=3
```

It uses `pythonw.exe`, so no console window appears. Useful commands:

```powershell
# запустить сейчас, не дожидаясь логина
Start-ScheduledTask -TaskName BLEProximityLock

# остановить
Stop-ScheduledTask -TaskName BLEProximityLock

# посмотреть состояние
Get-ScheduledTask -TaskName BLEProximityLock | Get-ScheduledTaskInfo

# удалить
Unregister-ScheduledTask -TaskName BLEProximityLock -Confirm:$false
```

Errors are appended to `~/ble_error.log`.

**Only one instance should run.** If you launch `py ble_monitor.py` by hand
while the task is running, two monitors compete for the same beacon. Stop the
task first.

## Interface

**Left-click the tray icon** to open the settings window, or right-click for the
menu (start/stop monitoring, lock now, scan, quit).

Three columns side by side, **no scrolling at all** — the minimum size
(1060x560) is set to the widest the content ever needs, so nothing is ever
clipped and the mouse wheel does nothing. The window is resizable, remembers
its size and position, and is DPI-aware so it stays legible on 125-150%
displays. Closing it hides the window — the tray keeps running. Esc also
hides it.

Columns:

- **Устройство и сканирование** — MAC, name, fingerprint and iBeacon UUID,
  plus the nearby-device list. "Сканировать" fills the list with signal
  strength, MAC count and packet count; "Взять выбранное" puts the right value
  in the right field (fingerprint when the address rotates, MAC otherwise).
- **Блокировка / Обработка сигнала** — lock threshold, re-arm threshold, hold
  seconds, strike count, cooldown, dry run; no-packet timeout, median window,
  jump reset, refresh interval; start-with-Windows.
- **Состояние** — live device, address, RSSI, median, min/max/average, sample
  count, dropped duplicates, unmeasurable samples, and seconds since the last
  packet.
- **Footer** — live RSSI, lock status, coloured status dot, and a small log of
  what the window did.

Saving restarts the monitor so changes apply immediately. Settings live in
`ble_config.json`; command line arguments still override the file.

The window can also be opened without the tray:

```
py ble_monitor.py --settings
```

## Usage

### Console mode

```
py ble_monitor.py --console --addr=MAC --lock=-63
```

Press `q` to quit, `r` to reset stats.

## Options

### Target selection

| Option | Description |
|--------|-------------|
| `--fp=HEX` | Match by advertisement fingerprint (survives address rotation) |
| `--name=NAME` | Match by device name |
| `--addr=MAC` | Match by BLE MAC address |
| `--beacon=UUID` | Match by iBeacon UUID |

### Locking

| Option | Description |
|--------|-------------|
| `--lock=RSSI` | Auto-lock when smoothed RSSI < RSSI (e.g. `-63`) |
| `--unlock=RSSI` | Re-arm only above this RSSI (default: `--lock + 8`) |
| `--lock-count=N` | Consecutive low observations before lock (default: 3) |
| `--cooldown=N` | Seconds before re-arming lock (default: 30) |
| `--timeout=N` | Seconds with no packet before a miss is counted (default: 25) |
| `--median=N` | Sliding median window for RSSI (default: 3, max 31) |
| `--jump=N` | RSSI jump in dB treated as a real move, resets the window (default: 20) |
| `--interval=N` | Display refresh interval (default: 1.0) |
| `--hold=N` | Lock only after the signal stays low for N seconds (overrides `--lock-count`) |
| `--log=PATH` | Write `t,rssi,median,status` to PATH, for tuning |
| `--dry-run` | Report what would lock without actually locking |

## How it works

1. Scans BLE advertisements and matches on the chosen target
2. Duplicate advertisements within `MIN_SAMPLE_INTERVAL` are collapsed
3. Raw RSSI goes through a sliding median filter
4. If a sample jumps more than `--jump` dB from the current median, it is
   treated as actually moving rather than as noise: the window resets and
   that sample is dropped. Without this the filter lags and locks you out
   right after you sit back down
5. The filtered value is compared against `--lock`; `--lock-count`
   consecutive lows trigger `LockWorkStation()`
6. Once below the threshold, the counter only resets above `--unlock` — the
   band between the two is hysteresis, so a lucky sample cannot clear it
7. If no packet arrives for `--timeout` seconds, one miss is counted, and
   further misses every `--timeout` seconds of continued silence. This is a
   slow safety net: on the GTR 2e it fires about 75 s after you are gone,
   while the RSSI path fires in roughly 20 s
8. After locking, the script watches for the workstation being unlocked and
   re-arms

## Troubleshooting

**Locks while I'm sitting there** — raise `--timeout` above your device's
worst observed gap. Run `py ble_monitor.py scan 120` and look at the `Pkts`
column: low packet counts mean you need a long timeout. Then raise `--lock`.

**Takes ages to lock** — that is usually the absence path, which waits three
misses. The RSSI path is the fast one; make sure `--lock` is high enough
(less negative) that walking away actually drops below it.

**Locks too eagerly** — raise `--lock`, raise `--lock-count`, or widen
`--median`.

**Loses the watch randomly** — re-run `scan` and re-check `--addr`. If the
MAC changed (factory reset, re-pairing), pick up the new one.

**Nothing matches** — the device may not advertise manufacturer or service
data at all. Then there is no MAC-independent way to identify it; use
`--name=`.

## License

MIT