# BLE Proximity Lock

Bluetooth Low Energy proximity monitor for Windows. Locks your PC when you walk away from it.

Uses an iBeacon (e.g. from an iPhone) to measure signal strength (RSSI). When the signal drops below a threshold — or the beacon is lost — it locks your workstation.

## Features

- **Tray mode** — runs in the background with a system tray icon
- **Console mode** — interactive live display of RSSI values
- **Auto-lock** — locks Windows when signal is weak or beacon disappears
- **Beacon filtering** — target a specific iBeacon by UUID
- **Name/address filtering** — target a specific device name or MAC
- **Dynamic icon** — tray shows current RSSI value; color indicates lock state
- **Single-click toggle** — left-click the tray icon to start/stop monitoring
- **Configurable** — lock threshold, consecutive strikes, cooldown, refresh interval

## Requirements

- **Windows 10/11**
- **Python 3.10+**
- **Bluetooth adapter**

### Python packages

```
bleak
pystray
pillow
```

Install:

```
pip install bleak pystray pillow
```

## Usage

### Tray mode (background)

```powershell
pyw ble_monitor.py --beacon="YOUR-BEACON-UUID" --lock=-70
```

The icon appears in the system tray:
- **Green** = monitoring, signal OK
- **Yellow** = low signal
- **Red** = LOCKED
- **Grey** = stopped

Left-click the icon to start/stop monitoring. Right-click for menu.

### Console mode (interactive)

```powershell
py ble_monitor.py --console --beacon="YOUR-BEACON-UUID" --lock=-70
```

Shows a live RSSI display with signal strength, stats, and lock status.
Press `q` to quit, `r` to reset stats.

### Scan for nearby BLE devices

```powershell
py ble_monitor.py scan
```

Lists all visible BLE devices with their MAC, RSSI, and beacon UUID (if iBeacon).

## Options

| Option | Description |
|--------|-------------|
| `--beacon=UUID` | Filter by iBeacon UUID |
| `--name=NAME` | Filter by device name (case-insensitive) |
| `--addr=MAC` | Filter by MAC address |
| `--lock=RSSI` | Auto-lock when signal < RSSI (e.g. `-70`) |
| `--lock-count=N` | Consecutive low-RSSI packets before lock (default: 3) |
| `--cooldown=N` | Seconds before re-arming lock (default: 30) |
| `--interval=N` | Display refresh interval in seconds (default: 1.0) |

## Finding your beacon UUID

### iPhone
1. Open the **Shortcuts** app
2. Create a new automation → `Personal Automation`
3. Scroll to `NFC` (or any trigger)
4. Add action: `Get contents of URL` → `https://your-server/uuid`
5. Skip — the actual UUID is found via BLE scanning

Or just run:

```powershell
py ble_monitor.py scan
```

and look for your device in the list. If it's an iBeacon-compatible device, the UUID column will be populated.

### Android
Many beacon scanner apps (e.g. "BLE Scanner", "nRF Connect") display the iBeacon UUID.

## How it works

1. Script scans for BLE advertisements matching your target
2. On each packet it records RSSI + detects signal loss
3. If RSSI drops below `--lock` threshold for `--lock-count` consecutive packets, it calls `LockWorkStation()`
4. If no beacon packet is received for 5+ seconds, it treats the signal as `-100 dBm` (far away) and locks
5. After locking, it waits `--cooldown` seconds before re-arming

## License

MIT
