import asyncio
import sys
import time
import os
import threading
from datetime import datetime
import uuid
import struct

try:
    from bleak import BleakScanner
except ImportError:
    print("\n=== bleak not installed ===\nRun: pip install bleak\n")
    sys.exit(1)

CONSOLE_MODE = '--console' in sys.argv or '-c' in sys.argv

if os.name == 'nt' and not CONSOLE_MODE:
    try:
        from bleak.backends.winrt import util as _bleak_util
        _original_mta = _bleak_util.assert_mta
        async def _patched_mta():
            try:
                await _original_mta()
            except Exception:
                import ctypes
                ctypes.windll.ole32.CoInitializeEx(0, 2)
        _bleak_util.assert_mta = _patched_mta
    except Exception:
        pass

TARGET_NAME = None
TARGET_ADDRESS = None
TARGET_BEACON_UUID = None
REFRESH_INTERVAL = 1.0
LOCK_THRESHOLD = None
LOCK_COUNT = 3
LOCK_COOLDOWN = 30

APPLE_MFG_ID = 0x004C

lock_info = {
    'enabled': False,
    'threshold': None,
    'count': 3,
    'status': 'stopped',
    'low_count': 0,
    'locked': False,
    'cooldown_until': 0,
}

stop_event = threading.Event()
status_listeners = []

def subscribe(listener):
    status_listeners.append(listener)

def notify_status(key, value):
    for fn in status_listeners:
        try:
            fn(key, value)
        except:
            pass

def parse_ibeacon(mfg_data):
    if APPLE_MFG_ID not in mfg_data:
        return None
    data = mfg_data[APPLE_MFG_ID]
    if len(data) < 21 or data[0] != 0x02 or data[1] != 0x15:
        return None
    uuid_bytes = data[2:18]
    major = int.from_bytes(data[18:20], 'big')
    minor = int.from_bytes(data[20:22], 'big')
    tx_power = data[22] if len(data) > 22 else None
    return {
        'uuid': str(uuid.UUID(bytes=uuid_bytes)),
        'major': major,
        'minor': minor,
        'tx_power': tx_power,
    }

def rssi_to_bars(rssi):
    if rssi >= -50: return "||||||"
    elif rssi >= -65: return "||||| "
    elif rssi >= -75: return "||||  "
    elif rssi >= -85: return "|||   "
    elif rssi >= -95: return "||    "
    else: return "|     "

def rssi_to_color(val):
    if val >= -60: return "\033[92m"
    elif val >= -75: return "\033[93m"
    else: return "\033[91m"

def clear():
    os.system("cls" if os.name == "nt" else "clear")

def lock_windows():
    try:
        import ctypes
        ctypes.windll.user32.LockWorkStation()
        return True
    except:
        try:
            os.system("rundll32.exe user32.dll,LockWorkStation")
            return True
        except:
            return False

def is_workstation_locked():
    try:
        import ctypes
        from ctypes import wintypes
        wtsapi32 = ctypes.windll.wtsapi32
        ptr = ctypes.c_void_p()
        bytes_returned = wintypes.DWORD(0)
        result = wtsapi32.WTSQuerySessionInformationW(
            None, wintypes.WORD(-1), 9,
            ctypes.byref(ptr), ctypes.byref(bytes_returned))
        if result:
            state = ctypes.cast(ptr, ctypes.POINTER(wintypes.DWORD)).contents.value
            wtsapi32.WTSFreeMemory(ptr)
            return state != 0
        return True
    except:
        return True

def draw_status(rssi, device, beacon, target_desc, stats, uptime):
    color = rssi_to_color(rssi)
    bars = rssi_to_bars(rssi)
    clear()
    print(f"\033[96m{'='*60}\033[0m")
    print(f"\033[96m  BLE RSSI MONITOR  |  {datetime.now().strftime('%H:%M:%S')}\033[0m")
    print(f"\033[96m  Target: {target_desc}  |  uptime: {uptime:.0f}s\033[0m", end="")
    if lock_info['enabled']:
        s = lock_info['status']
        if s == 'armed':
            print(f"  |  \033[92mLOCK: armed\033[0m")
        elif s == 'LOCKED!':
            print(f"  |  \033[91mLOCK: LOCKED!\033[0m")
        elif s == 'cooldown':
            cd = max(0, lock_info['cooldown_until'] - time.time())
            print(f"  |  \033[93mLOCK: cooldown {cd:.0f}s\033[0m")
        else:
            print(f"  |  \033[93mLOCK: {s}\033[0m")
    else:
        print()
    print(f"\033[96m  Display: every {REFRESH_INTERVAL}s  |  [r]efresh  [q]uit\033[0m")
    print(f"\033[96m{'='*60}\033[0m")
    name = device.name or "(no name)"
    extra = ""
    if beacon:
        extra = f"\n  Beacon:  {beacon['uuid']}  major={beacon['major']} minor={beacon['minor']}"
    status_text = 'Excellent' if rssi >= -50 else 'Good' if rssi >= -65 else 'Fair' if rssi >= -75 else 'Weak' if rssi >= -85 else 'Very weak' if rssi >= -95 else 'No signal'
    print(f"""
  Device:  {name}
  MAC:     {device.address}
  RSSI:    {color}{rssi} dBm\033[0m
  Signal:  {color}{bars}\033[0m
  Status:  {status_text}{extra}
  Stats:   min={stats['min']} dBm  max={stats['max']} dBm  avg={stats['avg']:.0f} dBm  samples={stats['count']}
  Last packet: {datetime.now().strftime('%H:%M:%S.%f')[:-3]}
""")

def parse_args(args=None):
    global TARGET_NAME, TARGET_ADDRESS, TARGET_BEACON_UUID
    global REFRESH_INTERVAL, LOCK_THRESHOLD, LOCK_COUNT, LOCK_COOLDOWN, CONSOLE_MODE
    if args is None:
        args = sys.argv[1:]
    for arg in args:
        if arg.startswith("--name="):
            TARGET_NAME = arg.split("=", 1)[1].lower()
        elif arg.startswith("--addr="):
            TARGET_ADDRESS = arg.split("=", 1)[1].lower()
        elif arg.startswith("--beacon=") or arg.startswith("--uuid="):
            TARGET_BEACON_UUID = arg.split("=", 1)[1].lower()
        elif arg.startswith("--interval="):
            try: REFRESH_INTERVAL = max(0.1, float(arg.split("=", 1)[1]))
            except: pass
        elif arg.startswith("--lock="):
            try:
                LOCK_THRESHOLD = int(arg.split("=", 1)[1])
                if LOCK_THRESHOLD > 0: LOCK_THRESHOLD = -abs(LOCK_THRESHOLD)
            except: pass
        elif arg.startswith("--lock-count="):
            try: LOCK_COUNT = max(1, int(arg.split("=", 1)[1]))
            except: pass
        elif arg.startswith("--cooldown="):
            try: LOCK_COOLDOWN = max(5, int(arg.split("=", 1)[1]))
            except: pass
        elif arg == "--console" or arg == "-c":
            CONSOLE_MODE = True

    lock_info['enabled'] = LOCK_THRESHOLD is not None
    lock_info['threshold'] = LOCK_THRESHOLD
    lock_info['count'] = LOCK_COUNT
    if not lock_info['enabled']:
        lock_info['status'] = 'monitoring'

def build_target_desc():
    parts = []
    if TARGET_NAME: parts.append(f"name={TARGET_NAME}")
    if TARGET_ADDRESS: parts.append(f"addr={TARGET_ADDRESS}")
    if TARGET_BEACON_UUID: parts.append(f"uuid={TARGET_BEACON_UUID[:8]}...")
    return ", ".join(parts) or "(all devices)"

def matches_target(device, advertisement_data):
    if TARGET_ADDRESS and device.address.lower() == TARGET_ADDRESS:
        return True
    if TARGET_NAME and device.name and TARGET_NAME in device.name.lower():
        return True
    if TARGET_BEACON_UUID and advertisement_data and advertisement_data.manufacturer_data:
        beacon = parse_ibeacon(advertisement_data.manufacturer_data)
        if beacon and beacon['uuid'].lower() == TARGET_BEACON_UUID:
            return True
    if not any([TARGET_NAME, TARGET_ADDRESS, TARGET_BEACON_UUID]):
        return True
    return False

async def monitor_loop(notify=None):
    NO_SIGNAL_TIMEOUT = 5
    NO_SIGNAL_RSSI = -100

    state = {
        'device': None,
        'rssi': None,
        'beacon': None,
        'stats': {'min': 0, 'max': 0, 'avg': 0, 'count': 0, 'sum': 0},
        'last_rssi': None,
    }

    lock_info['status'] = 'armed' if lock_info['enabled'] else 'monitoring'
    lock_info['locked'] = False
    lock_info['low_count'] = 0

    start_time = time.time()
    last_display = 0
    last_packet_time = 0.0
    target_desc = build_target_desc()

    def check_lock(rssi, now):
        if not lock_info['enabled'] or lock_info['locked']:
            return
        if now < lock_info['cooldown_until']:
            label = f"cooldown {max(0, lock_info['cooldown_until'] - now):.0f}s"
            if lock_info['status'] != label:
                lock_info['status'] = label
                notify_status('status', label)
        elif rssi < lock_info['threshold']:
            lock_info['low_count'] += 1
            label = f"{lock_info['low_count']}/{lock_info['count']} low"
            lock_info['status'] = label
            notify_status('low_count', lock_info['low_count'])
            if lock_info['low_count'] >= lock_info['count']:
                lock_windows()
                lock_info['locked'] = True
                lock_info['low_count'] = 0
                lock_info['status'] = "LOCKED!"
                lock_info['cooldown_until'] = now + LOCK_COOLDOWN
                notify_status('locked', True)
        else:
            lock_info['low_count'] = 0
            if lock_info['status'] != 'armed':
                lock_info['status'] = 'armed'
                notify_status('status', 'armed')

        if lock_info['locked'] and not is_workstation_locked():
            lock_info['locked'] = False
            lock_info['low_count'] = 0
            lock_info['status'] = 'armed'
            notify_status('locked', False)

    def callback(device, advertisement_data):
        nonlocal last_display, last_packet_time
        if not matches_target(device, advertisement_data):
            return
        rssi = advertisement_data.rssi if advertisement_data else None
        if rssi is None:
            return
        last_packet_time = time.time()
        state['device'] = device
        if advertisement_data and advertisement_data.manufacturer_data:
            b = parse_ibeacon(advertisement_data.manufacturer_data)
            if b: state['beacon'] = b

        rssi_changed = rssi != state['last_rssi']
        if rssi_changed:
            s = state['stats']
            s['count'] += 1
            s['sum'] += rssi
            s['avg'] = s['sum'] / s['count']
            if s['count'] == 1 or rssi < s['min']: s['min'] = rssi
            if s['count'] == 1 or rssi > s['max']: s['max'] = rssi
            state['last_rssi'] = rssi
        state['rssi'] = rssi

        now = time.time()
        check_lock(rssi, now)

        if notify:
            notify('rssi', rssi)

        if CONSOLE_MODE and rssi_changed and now - last_display >= 0.1:
            last_display = now
            draw_status(rssi, device, state['beacon'], target_desc,
                       state['stats'], time.time() - start_time)

    scanner = BleakScanner(detection_callback=callback, scanning_mode="active")

    try:
        await scanner.start()
        if CONSOLE_MODE:
            print(" Scanning...  [r]refresh  [q]quit")
            import msvcrt
        else:
            notify_status('started', True)

        while not stop_event.is_set():
            now = time.time()

            if state['device'] and last_packet_time > 0 and now - last_packet_time > NO_SIGNAL_TIMEOUT:
                state['rssi'] = NO_SIGNAL_RSSI
                check_lock(NO_SIGNAL_RSSI, now)
                if notify:
                    notify('rssi', NO_SIGNAL_RSSI)
                if CONSOLE_MODE and now - last_display >= REFRESH_INTERVAL:
                    last_display = now
                    draw_status(NO_SIGNAL_RSSI, state['device'], state['beacon'],
                               target_desc, state['stats'], time.time() - start_time)
                await asyncio.sleep(NO_SIGNAL_TIMEOUT)
                continue

            if CONSOLE_MODE and os.name == 'nt':
                import msvcrt
                while msvcrt.kbhit():
                    ch = msvcrt.getch()
                    if ch in (b'q', b'Q'):
                        return
                    if ch in (b'r', b'R'):
                        state['last_rssi'] = None
                        break

            if CONSOLE_MODE and state['device'] and now - last_display >= REFRESH_INTERVAL:
                last_display = now
                draw_status(state['rssi'] or 0, state['device'], state['beacon'],
                           target_desc, state['stats'], time.time() - start_time)

            await asyncio.sleep(0.05)
    finally:
        await scanner.stop()
        if CONSOLE_MODE:
            clear()
            print("Done.")
        else:
            notify_status('started', False)

def usage():
    print("""BLE RSSI Monitor
Usage:
  python ble_monitor.py [options]            tray mode (background, system tray)
  python ble_monitor.py --console [options]   console mode (interactive)
  python ble_monitor.py scan                  list nearby BLE devices

Options:
  --beacon=UUID       filter by iBeacon UUID
  --name=NAME         filter by device name
  --addr=MAC          filter by MAC address
  --lock=RSSI         auto-lock when signal < RSSI (e.g. --lock=-80)
  --lock-count=N      consecutive low packets before lock (default: 3)
  --cooldown=N        seconds before re-arming lock (default: 30)
  --interval=N        display refresh interval (default: 1.0)
""")

def create_tray_icon(color_rgb, rssi_text=None):
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([6, 6, 58, 58], fill=(*color_rgb, 255))
    draw.ellipse([10, 10, 54, 54], fill=(*color_rgb, 200))
    if rssi_text is not None:
        try:
            font = ImageFont.truetype("arial.ttf", 20)
        except:
            font = ImageFont.load_default()
        bbox = draw.textbbox((0, 0), rssi_text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        draw.text(((64 - tw) / 2, (64 - th) / 2), rssi_text, fill="white", font=font)
    return img

COLORS = {
    'stopped': (120, 120, 120),
    'armed': (0, 180, 0),
    'low': (200, 180, 0),
    'locked': (200, 0, 0),
}

class TrayApp:
    def __init__(self):
        self.icon = None
        self.running = False
        self.monitoring = False
        self.current_color = 'stopped'
        self.last_rssi = None

    def _build_menu(self):
        import pystray
        label = "Stop" if self.monitoring else "Start"
        return pystray.Menu(
            pystray.MenuItem(label, self.on_start),
            pystray.MenuItem("Lock now", self.on_lock_now),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self.on_quit),
            pystray.MenuItem(
                "Toggle",
                self._toggle_monitor,
                default=True,
                visible=False,
            ),
        )

    def run(self):
        import pystray
        self.icon = pystray.Icon(
            "BLE Monitor",
            create_tray_icon(COLORS['stopped']),
            "BLE Monitor",
            self._build_menu()
        )
        self.running = True
        self.icon.run_detached()

        def update_listener(key, value):
            if key == 'started':
                if value:
                    self.set_color('armed')
                else:
                    self.set_color('stopped')
                    self.last_rssi = None
            elif key == 'status':
                if value == 'armed':
                    self.set_color('armed')
                elif 'low' in value:
                    self.set_color('low')
            elif key == 'locked':
                self.set_color('locked' if value else 'armed')

        subscribe(update_listener)

    def set_color(self, name):
        self.current_color = name
        rssi_text = str(self.last_rssi) if self.last_rssi is not None else None
        img = create_tray_icon(COLORS.get(name, COLORS['stopped']), rssi_text)
        self.icon.icon = img
        label = f"BLE Monitor"
        if self.last_rssi is not None:
            label = f"{self.last_rssi} dBm"
        if name == 'stopped':
            label = "BLE Monitor (stopped)"
        elif name == 'low':
            label = f"{self.last_rssi or ''} dBm low signal"
        elif name == 'locked':
            label = "BLE Monitor (LOCKED)"
        self.icon.title = label

    def on_start(self, icon, item):
        if self.monitoring:
            self.stop_monitor()
        else:
            self.start_monitor()

    def _toggle_monitor(self, *args):
        self.on_start(self.icon, None)

    def on_lock_now(self, icon, item):
        lock_windows()

    def on_quit(self, icon, item):
        stop_event.set()
        self.running = False
        icon.stop()

    def start_monitor(self):
        self.monitoring = True
        stop_event.clear()
        parse_args()
        self.icon.menu = self._build_menu()
        t = threading.Thread(target=self._run_async, daemon=True)
        t.start()

    def stop_monitor(self):
        lock_info['enabled'] = False
        lock_info['locked'] = True
        lock_info['low_count'] = 0
        lock_info['status'] = 'stopped'
        stop_event.set()
        self.monitoring = False
        self.icon.menu = self._build_menu()
        self.set_color('stopped')

    def _notify(self, key, value):
        if key == 'rssi':
            self.last_rssi = value
            self.set_color(self.current_color)

    def _run_async(self):
        try:
            if os.name == 'nt':
                try:
                    import ctypes
                    ctypes.windll.ole32.CoInitializeEx(0, 2)
                except Exception:
                    pass
            asyncio.run(monitor_loop(notify=self._notify))
        except Exception as e:
            import traceback
            with open(os.path.expanduser("~/ble_error.log"), "a") as f:
                f.write(f"{datetime.now()}: {traceback.format_exc()}\n")
            self.monitoring = False
            self.set_color('stopped')

def run_tray():
    import pystray
    tray = TrayApp()
    parse_args()
    auto_start = TARGET_BEACON_UUID or TARGET_ADDRESS or TARGET_NAME
    try:
        tray.run()
        if auto_start:
            tray.start_monitor()
        while tray.running:
            time.sleep(0.5)
    except Exception:
        import traceback
        with open(os.path.expanduser("~/ble_error.log"), "a") as f:
            f.write(f"[tray] {datetime.now()}: {traceback.format_exc()}\n")
        raise
    except KeyboardInterrupt:
        stop_event.set()
        if tray.icon:
            tray.icon.stop()

def run_console():
    parse_args()
    try:
        asyncio.run(monitor_loop())
    except KeyboardInterrupt:
        pass

def run_scan():
    asyncio.run(scan_all())

async def scan_all():
    print("Scanning BLE devices... (8 sec)\n")
    devices = await BleakScanner.discover(timeout=8, return_adv=True)
    if not devices:
        print("No devices found. Bluetooth ON?")
        return
    print(f"{'Name':<22} {'MAC':<18} {'RSSI':<7} {'Beacon UUID':<38} {'Signal'}")
    print("-"*100)
    for addr, (dev, adv) in sorted(devices.items(), key=lambda x: x[1][1].rssi or -999, reverse=True):
        name = dev.name or "(no name)"
        rssi = adv.rssi if adv else None
        rssi_str = f"{rssi} dBm" if rssi is not None else "N/A"
        bars = rssi_to_bars(rssi) if rssi is not None else ""
        beacon = parse_ibeacon(adv.manufacturer_data) if adv and adv.manufacturer_data else None
        uuid_str = beacon['uuid'] if beacon else ""
        print(f"{name:<22} {addr:<18} {rssi_str:<7} {uuid_str:<38} {bars}")
    print()

def main():
    if '--help' in sys.argv or '-h' in sys.argv:
        usage()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "scan":
        run_scan()
        return
    if CONSOLE_MODE:
        run_console()
    else:
        run_tray()

if __name__ == "__main__":
    main()
