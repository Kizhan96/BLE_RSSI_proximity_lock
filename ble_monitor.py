import asyncio
import sys
import time
import os
import threading
from datetime import datetime
import uuid
import struct
import json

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
TARGET_FINGERPRINT = None
REFRESH_INTERVAL = 1.0
LOCK_THRESHOLD = None
UNLOCK_THRESHOLD = None
LOCK_COUNT = 3
LOCK_COOLDOWN = 30
MEDIAN_WINDOW = 3
JUMP_DBM = 20
NO_SIGNAL_TIMEOUT = 25
NO_SIGNAL_RSSI = -100
NO_SIGNAL_POLL = 0.5
MIN_SAMPLE_INTERVAL = 0.6
RSSI_INVALID_FLOOR = -125
DRY_RUN = False
LOCK_HOLD = 0
LOG_PATH = None

APPLE_MFG_ID = 0x004C
HYSTERESIS_DBM = 8

lock_info = {
    'enabled': False,
    'threshold': None,
    'unlock': None,
    'count': 3,
    'status': 'stopped',
    'low_count': 0,
    'low_since': None,
    'locked': False,
    'latched': False,
    'cooldown_until': 0,
}

RUNTIME = {
    'device': '', 'addr': '', 'fingerprint': '', 'rssi': None,
    'median': None, 'count': 0, 'min': None, 'max': None, 'avg': None,
    'duplicates': 0, 'invalid': 0, 'last_seen': 0.0, 'target': '',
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

def adv_fingerprint(adv):
    """MAC-независимый отпечаток: manufacturer/service data в виде hex."""
    if not adv:
        return ''
    parts = []
    md = getattr(adv, 'manufacturer_data', None) or {}
    for cid in sorted(md):
        payload = md[cid] or b''
        parts.append(f"m{cid:04x}:{payload.hex()}")
    sd = getattr(adv, 'service_data', None) or {}
    for su in sorted(sd):
        payload = sd[su] or b''
        parts.append(f"s{str(su).replace('-', '')}:{payload.hex()}")
    return "|".join(parts)

def adv_fingerprint_hex(adv):
    """Та же строка, но только hex-символы — для substring-матчинга."""
    return adv_fingerprint(adv).replace('|', '').replace(':', '')

class RssiFilter:
    """Скользящая медиана: режет одиночные выбросы RSSI в обе стороны.

    Если очередной пакет отличается от текущей медианы больше чем на jump_db,
    это не выброс, а реальное изменение обстановки (ушёл/вернулся). Окно
    сбрасывается и этот пакет не учитывается, иначе фильтр «залипает» на
    старых значениях и блокирует ноут уже после возвращения к столу.
    """

    def __init__(self, size=MEDIAN_WINDOW, jump_db=JUMP_DBM):
        self.size = max(1, size)
        self.jump_db = jump_db
        self.samples = []

    def push(self, rssi):
        # По спецификации Bluetooth RSSI = -127 означает "недоступно".
        # Адаптер Realtek отдаёт это как обычное число, и без проверки
        # оно выглядит как предельная дальность -> ложная блокировка.
        if rssi is None or rssi <= RSSI_INVALID_FLOOR:
            return None
        if self.samples:
            med = self.median()
            if abs(rssi - med) > self.jump_db:
                # Резкий скачок - начало нового окна, а не выброс. Раньше
                # замер отбрасывался, и уход со стола стоил целого
                # интервала ожидания (часы вещают раз в 5-15 секунд).
                # Одиночный всплеск и так гасится окном и таймером hold.
                self.samples = [rssi]
                return float(rssi)
        self.samples.append(rssi)
        if len(self.samples) > self.size:
            del self.samples[0]
        return self.median()

    def median(self):
        if not self.samples:
            return None
        s = sorted(self.samples)
        n = len(s)
        if n % 2:
            return float(s[n // 2])
        return (s[n // 2 - 1] + s[n // 2]) / 2.0

    def reset(self):
        self.samples = []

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

def draw_status(rssi, device, beacon, target_desc, stats, uptime, raw_rssi=None,
                fingerprint=None, dropped=0, invalid=0):
    color = rssi_to_color(rssi)
    bars = rssi_to_bars(rssi)
    raw_note = f"   (raw {raw_rssi})" if raw_rssi is not None and raw_rssi != rssi else ""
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
        elif s == 'DRY-RUN LOCK!':
            print(f"  |  \033[91mLOCK: DRY-RUN (would lock!)\033[0m")
        elif s.startswith('cooldown'):
            cd = max(0, lock_info['cooldown_until'] - time.time())
            print(f"  |  \033[93mLOCK: cooldown {cd:.0f}s\033[0m")
        else:
            print(f"  |  \033[93mLOCK: {s}\033[0m")
    else:
        print()
    if lock_info['enabled']:
        print(f"\033[96m  lock < {lock_info['threshold']}  arm > {lock_info['unlock']}  "
              f"median {MEDIAN_WINDOW}  " +
              (f"hold {LOCK_HOLD}s" if LOCK_HOLD else f"strikes {lock_info['count']}") +
              "\033[0m")
    print(f"\033[96m  Display: every {REFRESH_INTERVAL}s  |  [r]efresh  [q]uit\033[0m")
    print(f"\033[96m{'='*60}\033[0m")
    name = device.name or "(no name)"
    extra = ""
    if beacon:
        extra = f"\n  Beacon:  {beacon['uuid']}  major={beacon['major']} minor={beacon['minor']}"
    if fingerprint:
        extra += f"\n  FP:      {fingerprint}"
    status_text = 'Excellent' if rssi >= -50 else 'Good' if rssi >= -65 else 'Fair' if rssi >= -75 else 'Weak' if rssi >= -85 else 'Very weak' if rssi >= -95 else 'No signal'
    print(f"""
  Device:  {name}
  MAC:     {device.address}
  RSSI:    {color}{rssi} dBm\033[0m{raw_note}
  Signal:  {color}{bars}\033[0m
  Status:  {status_text}{extra}
  Stats:   min={stats['min']} dBm  max={stats['max']} dBm  avg={stats['avg']:.0f} dBm  samples={stats['count']}
  Dropped: {dropped} duplicate(s), {invalid} unmeasurable
  Last packet: {datetime.now().strftime('%H:%M:%S.%f')[:-3]}
""")

def config_path():
    override = os.environ.get('BLE_PROXIMITY_CONFIG')
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ble_config.json')

CONFIG_FIELDS = (
    'target_addr', 'target_name', 'target_fp', 'target_beacon',
    'lock', 'unlock', 'hold', 'lock_count', 'cooldown',
    'timeout', 'median', 'jump', 'interval', 'refresh',
    'dry_run', 'auto_start', 'autostart_win', 'window_geometry',
)

CONFIG_DEFAULTS = {
    'target_addr': '', 'target_name': '', 'target_fp': '', 'target_beacon': '',
    'lock': -63, 'unlock': None, 'hold': 8, 'lock_count': 3, 'cooldown': 30,
    'timeout': 25, 'median': 3, 'jump': 20, 'interval': 1.0, 'refresh': 1.0,
    'dry_run': False, 'auto_start': True, 'autostart_win': True,
    'window_geometry': '1688x1007+231+153',
}

def load_config():
    cfg = dict(CONFIG_DEFAULTS)
    try:
        with open(config_path(), encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            for k in CONFIG_FIELDS:
                if k in data:
                    cfg[k] = data[k]
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return cfg

def save_config(cfg):
    tmp = config_path() + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({k: cfg.get(k) for k in CONFIG_FIELDS}, f, indent=2, ensure_ascii=False)
    os.replace(tmp, config_path())

def apply_config(cfg):
    """Проставляет глобалы из конфига. Затем поверх ложатся аргументы CLI."""
    global TARGET_NAME, TARGET_ADDRESS, TARGET_BEACON_UUID, TARGET_FINGERPRINT
    global REFRESH_INTERVAL, LOCK_THRESHOLD, UNLOCK_THRESHOLD, LOCK_COUNT, LOCK_COOLDOWN
    global MEDIAN_WINDOW, JUMP_DBM, NO_SIGNAL_TIMEOUT, LOCK_HOLD, DRY_RUN, LOG_PATH

    TARGET_ADDRESS = (cfg.get('target_addr') or '').strip().lower() or None
    TARGET_NAME = (cfg.get('target_name') or '').strip().lower() or None
    TARGET_BEACON_UUID = (cfg.get('target_beacon') or '').strip().lower() or None
    fp = (cfg.get('target_fp') or '').strip().lower().replace('|', '').replace(':', '')
    TARGET_FINGERPRINT = fp or None

    def as_int(key, lo, hi, default):
        try:
            v = int(float(cfg.get(key)))
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, v))

    def as_rssi(key, default):
        # пустое значение = порог не задан (автоблокировка выключена),
        # мусор = откат к значению по умолчанию, а не 0 (иначе rssi < 0
        # и блокировка с первой же секунды)
        raw = cfg.get(key)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        try:
            v = int(float(raw))
        except (TypeError, ValueError):
            return default
        if v > 0:
            v = -abs(v)
        return max(-127, min(0, v))

    LOCK_THRESHOLD = as_rssi('lock', CONFIG_DEFAULTS['lock'])
    UNLOCK_THRESHOLD = as_rssi('unlock', None)
    LOCK_COUNT = as_int('lock_count', 1, 100, 3)
    LOCK_COOLDOWN = as_int('cooldown', 5, 3600, 30)
    NO_SIGNAL_TIMEOUT = as_int('timeout', 2, 3600, 25)
    MEDIAN_WINDOW = as_int('median', 1, 31, 3)
    JUMP_DBM = as_int('jump', 5, 60, 20)
    LOCK_HOLD = as_int('hold', 0, 3600, 30)
    try:
        REFRESH_INTERVAL = max(0.1, float(cfg.get('interval') or 1.0))
    except (TypeError, ValueError):
        REFRESH_INTERVAL = 1.0
    DRY_RUN = bool(cfg.get('dry_run'))
    LOG_PATH = None

    if UNLOCK_THRESHOLD is None and LOCK_THRESHOLD is not None:
        UNLOCK_THRESHOLD = LOCK_THRESHOLD + HYSTERESIS_DBM
    if LOCK_THRESHOLD is not None and UNLOCK_THRESHOLD is not None:
        UNLOCK_THRESHOLD = min(UNLOCK_THRESHOLD, LOCK_THRESHOLD + HYSTERESIS_DBM)

    lock_info['enabled'] = LOCK_THRESHOLD is not None
    lock_info['threshold'] = LOCK_THRESHOLD
    lock_info['unlock'] = UNLOCK_THRESHOLD
    lock_info['count'] = LOCK_COUNT

def parse_args(args=None):
    global TARGET_NAME, TARGET_ADDRESS, TARGET_BEACON_UUID, TARGET_FINGERPRINT
    global REFRESH_INTERVAL, LOCK_THRESHOLD, UNLOCK_THRESHOLD, LOCK_COUNT, LOCK_COOLDOWN
    global MEDIAN_WINDOW, JUMP_DBM, NO_SIGNAL_TIMEOUT, DRY_RUN, LOCK_HOLD
    global LOG_PATH, CONSOLE_MODE
    if args is None:
        args = sys.argv[1:]
    apply_config(load_config())
    for arg in args:
        if arg.startswith("--name="):
            TARGET_NAME = arg.split("=", 1)[1].lower()
        elif arg.startswith("--addr="):
            TARGET_ADDRESS = arg.split("=", 1)[1].lower()
        elif arg.startswith("--beacon=") or arg.startswith("--uuid="):
            TARGET_BEACON_UUID = arg.split("=", 1)[1].lower()
        elif arg.startswith("--fp=") or arg.startswith("--fingerprint="):
            TARGET_FINGERPRINT = arg.split("=", 1)[1].strip().lower().replace("|", "").replace(":", "")
            if not TARGET_FINGERPRINT:
                TARGET_FINGERPRINT = None
        elif arg.startswith("--interval="):
            try: REFRESH_INTERVAL = max(0.1, float(arg.split("=", 1)[1]))
            except: pass
        elif arg.startswith("--lock="):
            try:
                LOCK_THRESHOLD = int(arg.split("=", 1)[1])
                if LOCK_THRESHOLD > 0: LOCK_THRESHOLD = -abs(LOCK_THRESHOLD)
            except: pass
        elif arg.startswith("--unlock="):
            try:
                UNLOCK_THRESHOLD = int(arg.split("=", 1)[1])
                if UNLOCK_THRESHOLD > 0: UNLOCK_THRESHOLD = -abs(UNLOCK_THRESHOLD)
            except: pass
        elif arg.startswith("--lock-count="):
            try: LOCK_COUNT = max(1, int(arg.split("=", 1)[1]))
            except: pass
        elif arg.startswith("--cooldown="):
            try: LOCK_COOLDOWN = max(5, int(arg.split("=", 1)[1]))
            except: pass
        elif arg.startswith("--median="):
            try: MEDIAN_WINDOW = max(1, min(31, int(arg.split("=", 1)[1])))
            except: pass
        elif arg.startswith("--jump="):
            try: JUMP_DBM = max(5, min(60, int(arg.split("=", 1)[1])))
            except: pass
        elif arg.startswith("--timeout="):
            try: NO_SIGNAL_TIMEOUT = max(2, int(arg.split("=", 1)[1]))
            except: pass
        elif arg == "--dry-run":
            DRY_RUN = True
        elif arg in ("--settings", "-s"):
            pass
        elif arg.startswith("--hold="):
            try: LOCK_HOLD = max(0, int(arg.split("=", 1)[1]))
            except: pass
        elif arg.startswith("--log="):
            LOG_PATH = arg.split("=", 1)[1]
        elif arg == "--console" or arg == "-c":
            CONSOLE_MODE = True

    if UNLOCK_THRESHOLD is None and LOCK_THRESHOLD is not None:
        UNLOCK_THRESHOLD = LOCK_THRESHOLD + HYSTERESIS_DBM
    if LOCK_THRESHOLD is not None and UNLOCK_THRESHOLD is not None:
        UNLOCK_THRESHOLD = min(UNLOCK_THRESHOLD, LOCK_THRESHOLD + HYSTERESIS_DBM)

    lock_info['enabled'] = LOCK_THRESHOLD is not None
    lock_info['threshold'] = LOCK_THRESHOLD
    lock_info['unlock'] = UNLOCK_THRESHOLD
    lock_info['count'] = LOCK_COUNT
    if not lock_info['enabled']:
        lock_info['status'] = 'monitoring'

def build_target_desc():
    parts = []
    if TARGET_FINGERPRINT: parts.append(f"fp={TARGET_FINGERPRINT[:12]}")
    if TARGET_NAME: parts.append(f"name={TARGET_NAME}")
    if TARGET_ADDRESS: parts.append(f"addr={TARGET_ADDRESS}")
    if TARGET_BEACON_UUID: parts.append(f"uuid={TARGET_BEACON_UUID[:8]}...")
    return ", ".join(parts) or "(all devices)"

def matches_target(device, advertisement_data):
    if TARGET_FINGERPRINT:
        fp = adv_fingerprint_hex(advertisement_data)
        if fp and TARGET_FINGERPRINT in fp:
            return True
    if TARGET_ADDRESS and device.address.lower() == TARGET_ADDRESS:
        return True
    if TARGET_NAME and device.name and TARGET_NAME in device.name.lower():
        return True
    if TARGET_BEACON_UUID and advertisement_data and advertisement_data.manufacturer_data:
        beacon = parse_ibeacon(advertisement_data.manufacturer_data)
        if beacon and beacon['uuid'].lower() == TARGET_BEACON_UUID:
            return True
    if not any([TARGET_FINGERPRINT, TARGET_NAME, TARGET_ADDRESS, TARGET_BEACON_UUID]):
        return True
    return False

def poll_rearm():
    """Снимает флаг locked, если рабочая станция уже разблокирована вручную."""
    if lock_info['locked'] and not is_workstation_locked():
        lock_info['locked'] = False
        lock_info['latched'] = False
        lock_info['low_count'] = 0
        lock_info['low_since'] = None
        lock_info['status'] = 'armed'
        notify_status('locked', False)
        notify_status('status', 'armed')

def do_lock(now):
    if not DRY_RUN:
        lock_windows()
    lock_info['locked'] = True
    lock_info['latched'] = False
    lock_info['low_count'] = 0
    lock_info['low_since'] = None
    lock_info['status'] = "DRY-RUN LOCK!" if DRY_RUN else "LOCKED!"
    lock_info['cooldown_until'] = now + LOCK_COOLDOWN
    notify_status('locked', True)

def check_lock(rssi, now):
    if not lock_info['enabled']:
        return

    if lock_info['locked']:
        poll_rearm()
        return

    if now < lock_info['cooldown_until']:
        label = f"cooldown {max(0, lock_info['cooldown_until'] - now):.0f}s"
        if lock_info['status'] != label:
            lock_info['status'] = label
            notify_status('status', label)
        return

    unlock_at = lock_info['unlock'] or (lock_info['threshold'] + HYSTERESIS_DBM)

    if rssi < lock_info['threshold']:
        if lock_info['low_since'] is None:
            lock_info['low_since'] = now
        lock_info['latched'] = True
        if LOCK_HOLD > 0:
            # Подтверждение по времени, а не по числу пакетов: часы вещают
            # раз в 5-15 секунд, поэтому "3 удара" - это от 15 до 45 секунд
            # в зависимости от фазы, и подсчет попросту бессмысленен.
            held = now - lock_info['low_since']
            lock_info['status'] = f"low {held:.0f}/{LOCK_HOLD}s"
            if held >= LOCK_HOLD:
                do_lock(now)
        else:
            lock_info['low_count'] += 1
            lock_info['status'] = f"{lock_info['low_count']}/{lock_info['count']} low"
            notify_status('low_count', lock_info['low_count'])
            if lock_info['low_count'] >= lock_info['count']:
                do_lock(now)
    else:
        # Сигнал выше порога - условие "низко" сейчас не выполняется, таймер
        # hold сбрасывается. Раньше он сбрасывался только когда счетчик уже был
        # защалкнен, и удар "нет пакетов" за столом отравлял таймер на минуты:
        # потом первый же низкий замер удовлетворял hold мгновенно.
        lock_info['low_since'] = None
        if lock_info['latched']:
            if rssi >= unlock_at:
                lock_info['latched'] = False
                lock_info['low_count'] = 0
                lock_info['status'] = 'armed'
                notify_status('status', 'armed')
        elif lock_info['status'] != 'armed':
            lock_info['status'] = 'armed'

async def monitor_loop(notify=None):
    state = {
        'device': None,
        'rssi': None,
        'smoothed': None,
        'beacon': None,
        'fingerprint': '',
        'duplicates': 0,
        'invalid': 0,
        'log': None,
        'stats': {'min': 0, 'max': 0, 'avg': 0, 'count': 0, 'sum': 0},
        'last_rssi': None,
    }
    rssi_filter = RssiFilter(MEDIAN_WINDOW, JUMP_DBM)

    lock_info['status'] = 'armed' if lock_info['enabled'] else 'monitoring'
    lock_info['locked'] = False
    lock_info['latched'] = False
    lock_info['low_count'] = 0
    # без сброса метка времени переживает перезапуск монитора, и первый же
    # низкий замер посчитает hold от старой точки - мгновенная блокировка
    lock_info['low_since'] = None

    log_f = None
    if LOG_PATH:
        try:
            log_f = open(LOG_PATH, 'w', encoding='utf-8')
            log_f.write('t,rssi,median,status\n')
            log_f.flush()
        except Exception:
            log_f = None

    start_time = time.time()
    last_display = 0
    last_packet_time = 0.0
    signal_lost = False
    next_loss_strike = 0.0
    last_sample_time = 0.0
    target_desc = build_target_desc()

    def callback(device, advertisement_data):
        nonlocal last_display, last_packet_time, signal_lost, last_sample_time
        if not matches_target(device, advertisement_data):
            return
        rssi = advertisement_data.rssi if advertisement_data else None
        if rssi is None:
            return
        last_packet_time = time.time()
        signal_lost = False

        if rssi <= RSSI_INVALID_FLOOR:
            # Устройство на месте, но адаптер не смог измерить мощность.
            # Считать это "сигнал пропал" нельзя - это ложная блокировка.
            state['invalid'] += 1
            return

        # Часы шлют по две рекламные записи на одно событие (с именем и без),
        # они приходят в одном burst. Без этого счётчик low_count рос вдвое
        # быстрее, чем задумано, и --lock-count=3 означал полтора реальных
        # замера вместо трёх.
        now = time.time()
        if now - last_sample_time < MIN_SAMPLE_INTERVAL:
            state['duplicates'] += 1
            return
        last_sample_time = now

        state['device'] = device
        fp = adv_fingerprint(advertisement_data)
        if fp:
            state['fingerprint'] = fp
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

        smoothed = rssi_filter.push(rssi)
        if smoothed is not None:
            state['smoothed'] = smoothed
            check_lock(smoothed, now)

        RUNTIME['device'] = device.name or '(no name)'
        RUNTIME['addr'] = device.address
        RUNTIME['rssi'] = rssi
        RUNTIME['median'] = smoothed
        RUNTIME['count'] = state['stats']['count']
        RUNTIME['min'] = state['stats']['min']
        RUNTIME['max'] = state['stats']['max']
        RUNTIME['avg'] = state['stats']['avg']
        RUNTIME['duplicates'] = state['duplicates']
        RUNTIME['invalid'] = state['invalid']
        RUNTIME['last_seen'] = now
        if log_f:
            log_f.write('%.1f,%s,%s,%s\n' % (
                time.time() - start_time, rssi,
                '' if smoothed is None else round(smoothed, 1),
                lock_info['status'].replace(',', ';')))
            log_f.flush()

        if notify:
            notify('rssi', smoothed if smoothed is not None else rssi)

        if CONSOLE_MODE and rssi_changed and now - last_display >= 0.1:
            last_display = now
            draw_status(smoothed if smoothed is not None else rssi, device, state['beacon'],
                       target_desc, state['stats'], time.time() - start_time,
                       raw_rssi=rssi, fingerprint=state['fingerprint'],
                       dropped=state['duplicates'], invalid=state['invalid'])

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
                # Удаление сигнала - медленный запасной путь. Один "удар" за
                # NO_SIGNAL_TIMEOUT непрерывного молчания, а не за каждый poll:
                # часы вещают раз в 5-15 секунд, и частый опрос оборачивался бы
                # блокировкой от одного-единственного пропущенного пакета.
                if not signal_lost:
                    signal_lost = True
                    rssi_filter.reset()
                    next_loss_strike = now + NO_SIGNAL_TIMEOUT
                    check_lock(NO_SIGNAL_RSSI, now)
                elif now >= next_loss_strike:
                    next_loss_strike = now + NO_SIGNAL_TIMEOUT
                    check_lock(NO_SIGNAL_RSSI, now)
                else:
                    poll_rearm()
                state['rssi'] = NO_SIGNAL_RSSI
                state['smoothed'] = NO_SIGNAL_RSSI
                if notify:
                    notify('rssi', NO_SIGNAL_RSSI)
                if CONSOLE_MODE and now - last_display >= REFRESH_INTERVAL:
                    last_display = now
                    draw_status(NO_SIGNAL_RSSI, state['device'], state['beacon'],
                               target_desc, state['stats'], time.time() - start_time,
                               fingerprint=state['fingerprint'])
                await asyncio.sleep(NO_SIGNAL_POLL)
                continue

            signal_lost = False
            poll_rearm()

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
                draw_status(state['smoothed'] or 0, state['device'], state['beacon'],
                           target_desc, state['stats'], time.time() - start_time,
                           raw_rssi=state['rssi'], fingerprint=state['fingerprint'],
                           dropped=state['duplicates'], invalid=state['invalid'])

            await asyncio.sleep(0.05)
    finally:
        await scanner.stop()
        if log_f:
            try:
                log_f.close()
            except Exception:
                pass
        if CONSOLE_MODE:
            clear()
            print("Done.")
        else:
            notify_status('started', False)

def build_args_line(cfg):
    # строка аргументов для задачи автозапуска - из тех же настроек
    parts = ['ble_monitor.py']
    if cfg.get('target_addr'):
        parts.append('--addr=' + str(cfg['target_addr']).strip())
    if cfg.get('target_name'):
        parts.append('--name=' + str(cfg['target_name']).strip())
    if cfg.get('target_fp'):
        parts.append('--fp=' + str(cfg['target_fp']).strip())
    if cfg.get('target_beacon'):
        parts.append('--beacon=' + str(cfg['target_beacon']).strip())
    if cfg.get('lock') is not None:
        parts.append('--lock=%d' % int(cfg['lock']))
    if cfg.get('unlock') is not None:
        parts.append('--unlock=%d' % int(cfg['unlock']))
    if cfg.get('hold'):
        parts.append('--hold=%d' % int(cfg['hold']))
    parts.append('--timeout=%d' % int(cfg.get('timeout') or 25))
    parts.append('--median=%d' % int(cfg.get('median') or 3))
    if cfg.get('dry_run'):
        parts.append('--dry-run')
    return ' '.join(parts)

def pythonw_path():
    import shutil
    exe = shutil.which('pythonw')
    if exe:
        return exe
    import sys
    cand = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe')
    return cand if os.path.exists(cand) else sys.executable

def _apply_autostart(cfg, args_line):
    try:
        from settings_window import register_autostart
        return register_autostart(bool(cfg.get('autostart_win')),
                                  args_line,
                                  os.path.dirname(os.path.abspath(__file__)),
                                  pythonw_path())
    except Exception as e:
        return False, str(e)

async def collect_devices(duration=12):
    # общий скан: строки (label, addr, name, fp, macs)
    found = {}

    def new_entry():
        return {'names': set(), 'addrs': set(), 'fp_list': [], 'pkts': 0, 'best': None}

    def fold(entry, device, adv, fp):
        if device.name:
            entry['names'].add(device.name)
        if device.address:
            entry['addrs'].add(device.address)
        if fp and fp not in entry['fp_list']:
            entry['fp_list'].append(fp)
        entry['pkts'] += 1
        rssi = adv.rssi if adv else None
        if rssi is not None and rssi > RSSI_INVALID_FLOOR:
            if entry['best'] is None or rssi > entry['best']:
                entry['best'] = rssi

    def on_device(device, adv):
        fp = adv_fingerprint(adv)
        entry = found.setdefault(device.address or fp or '(unknown)', new_entry())
        fold(entry, device, adv, fp)

    scanner = BleakScanner(detection_callback=on_device, scanning_mode='active')
    await scanner.start()
    try:
        await asyncio.sleep(duration)
    finally:
        await scanner.stop()

    merged = []
    for _, e in sorted(found.items(),
                       key=lambda kv: kv[1]['best'] if kv[1]['best'] is not None else -999,
                       reverse=True):
        for mg in merged:
            if fp_prefix_match(mg['fp_list'], e['fp_list']):
                mg['addrs'] |= e['addrs']
                mg['names'] |= e['names']
                mg['pkts'] += e['pkts']
                for fp in e['fp_list']:
                    if fp not in mg['fp_list']:
                        mg['fp_list'].append(fp)
                if e['best'] is not None and (mg['best'] is None or e['best'] > mg['best']):
                    mg['best'] = e['best']
                break
        else:
            merged.append(e)

    rows = []
    for e in merged:
        names = sorted(n for n in e['names'] if n)
        name = names[0] if names else '(no name)'
        addr = sorted(e['addrs'])[0] if e['addrs'] else ''
        fp = e['fp_list'][0] if e['fp_list'] else ''
        rssi = '%4d dBm' % e['best'] if e['best'] is not None else '  N/A   '
        label = '%s  %-18s %s MACs=%d pkts=%d' % (rssi, (name or addr)[:18],
                                                   ' ' * 2, len(e['addrs']), e['pkts'])
        rows.append((label, addr, name, fp, len(e['addrs'])))
    return rows

def usage():
    print("""BLE Proximity Lock
Usage:
  python ble_monitor.py [options]              tray mode (background, system tray)
  python ble_monitor.py --console [options]    console mode (interactive)
  python ble_monitor.py scan                   list nearby BLE devices
  python ble_monitor.py --settings             open the settings window

Target selection (use --fp for anything that rotates its MAC, e.g. a watch):
  --fp=HEX            match by advertisement fingerprint (manufacturer/service data)
  --name=NAME         match by device name
  --addr=MAC          match by BLE MAC address (breaks if the device randomizes it)
  --beacon=UUID       match by iBeacon UUID

Locking:
  --lock=RSSI         auto-lock when smoothed RSSI < RSSI (e.g. --lock=-63)
  --unlock=RSSI       re-arm only above this RSSI (default: --lock + 8)
  --lock-count=N      consecutive low samples before lock (default: 3)
  --cooldown=N        seconds before re-arming lock (default: 30)
  --timeout=N         seconds without any packet before counting a miss (default: 25)
  --median=N          sliding median window for RSSI (default: 3, max 31)
  --jump=N            RSSI jump (dB) that resets the window as a real move (default: 20)
  --interval=N        display refresh interval (default: 1.0)
  --hold=N            lock only after the signal stays low for N seconds
  --log=PATH          append t,rssi,median,status to PATH (for tuning)
  --dry-run           never really lock; report what would have locked

  Note: wearables advertise rarely. Measured Amazfit GTR 2e: one packet every
  5-15 s. Keep --timeout above your device's worst observed gap, or it will
  lock while you sit at the desk.

Scan:
  python ble_monitor.py scan [seconds]   (default 30)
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
        self.lock_state = 'stopped'
        self.settings = None
        self.monitor_thread = None
        self.scanning = False

    def _build_menu(self):
        import pystray
        label = "Stop monitoring" if self.monitoring else "Start monitoring"
        return pystray.Menu(
            pystray.MenuItem("Settings...", self.on_settings, default=True),
            pystray.MenuItem(label, self.on_start),
            pystray.MenuItem("Lock now", self.on_lock_now),
            pystray.MenuItem("Scan for devices", self.on_scan_menu),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self.on_quit),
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
            elif key == 'low_count':
                self.set_color('low')
            elif key == 'locked':
                self.set_color('locked' if value else 'armed')

        subscribe(update_listener)

    def set_color(self, name):
        self.current_color = name
        if self.icon is None:
            return
        rssi_text = str(self.last_rssi) if self.last_rssi is not None else None
        img = create_tray_icon(COLORS.get(name, COLORS['stopped']), rssi_text)
        try:
            self.icon.icon = img
        except Exception:
            pass
        label = "BLE Monitor"
        if self.last_rssi is not None:
            label = f"{self.last_rssi} dBm"
        if name == 'stopped':
            label = "BLE Monitor (stopped)"
        elif name == 'low':
            label = f"{self.last_rssi or ''} dBm low signal"
        elif name == 'locked':
            label = "BLE Monitor (LOCKED)"
        try:
            self.icon.title = label
        except Exception:
            pass

    def on_settings(self, icon=None, item=None):
        if self.settings is None:
            return
        self.settings.show()

    def on_start(self, icon=None, item=None):
        if self.monitoring:
            self.stop_monitor()
        else:
            self.start_monitor()

    def on_scan_menu(self, icon=None, item=None):
        def done(rows, error=None):
            if error:
                icon.notify(error, 'BLE Monitor')
                return
            if not rows:
                icon.notify('Nothing found', 'BLE Monitor')
                return
            lines = []
            for label, addr, name, fp, macs in rows[:6]:
                lines.append('%s  %s' % (addr or name or '?', 'MACs=%d' % macs))
                lines.append('   ' + (fp or '(none)')[:52])
            lines.append('')
            lines.append('Full list in Settings...')
            icon.notify('\n'.join(lines), 'BLE Monitor')

        self.scan_devices(done)

    def scan_devices(self, callback):
        if self.scanning:
            return
        self.scanning = True

        def run():
            try:
                import asyncio
                rows = asyncio.run(collect_devices(12))
                callback(rows)
            except Exception as e:
                callback([], error='scan failed: %s' % e)
            finally:
                self.scanning = False

        threading.Thread(target=run, daemon=True).start()

    def get_config(self):
        return load_config()

    def status_snapshot(self):
        rssi = RUNTIME.get('rssi')
        return {
            'rssi': ('%d dBm' % rssi) if isinstance(rssi, (int, float)) else '--',
            'state': self.current_color,
            'status': lock_info['status'],
            'monitoring': self.monitoring,
        }

    def runtime_snapshot(self):
        return dict(RUNTIME)

    def save_geometry(self, cfg):
        try:
            save_config(cfg)
        except Exception:
            pass

    def test_lock(self):
        if self.settings:
            self.settings.requests.put(('log', 'проверка блокировки...'))
        if not load_config().get('dry_run'):
            lock_windows()
        elif self.settings:
            self.settings.requests.put(('log', 'пробный режим - ноут не заблокирован'))

    def save_and_apply(self, cfg):
        # сохранить конфиг, обновить автозапуск, перезапустить монитор
        prev = load_config()
        save_config(cfg)

        if bool(prev.get('autostart_win')) != bool(cfg.get('autostart_win')):
            ok, err = _apply_autostart(cfg, build_args_line(cfg))
            if not ok:
                self._log('autostart: %s' % (err or 'failed'))

        was_monitoring = self.monitoring
        if was_monitoring:
            self.stop_monitor()
        parse_args()
        self._rebuild_menu()
        if was_monitoring or cfg.get('auto_start'):
            self.start_monitor()

    def _log(self, line):
        try:
            with open(os.path.expanduser('~/ble_error.log'), 'a', encoding='utf-8') as f:
                f.write('%s: [settings] %s\n' % (datetime.now(), line))
        except Exception:
            pass

    def _rebuild_menu(self):
        if self.icon:
            try:
                self.icon.menu = self._build_menu()
            except Exception:
                pass

    def _toggle_monitor(self, *args):
        self.on_start(self.icon, None)

    def on_lock_now(self, icon=None, item=None):
        lock_windows()

    def on_quit(self, icon, item):
        stop_event.set()
        self.running = False
        if self.settings:
            self.settings.quit_app()
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
        elif self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass

    def start_monitor(self):
        if self.monitoring:
            return
        self.monitoring = True
        stop_event.clear()
        parse_args()
        self._rebuild_menu()
        self.monitor_thread = threading.Thread(target=self._run_async, daemon=True)
        self.monitor_thread.start()

    def stop_monitor(self):
        stop_event.set()
        t = self.monitor_thread
        if t and t.is_alive():
            t.join(timeout=3.0)
        self.monitor_thread = None
        lock_info['locked'] = False
        lock_info['latched'] = False
        lock_info['low_count'] = 0
        lock_info['low_since'] = None
        lock_info['status'] = 'stopped'
        stop_event.clear()
        self.monitoring = False
        self._rebuild_menu()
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
    from settings_window import SettingsWindow

    tray = TrayApp()
    parse_args()
    cfg = load_config()
    has_target = any([TARGET_FINGERPRINT, TARGET_BEACON_UUID, TARGET_ADDRESS, TARGET_NAME])
    try:
        tray.run()
        if has_target and (cfg.get('auto_start') or sys.argv[1:]):
            tray.start_monitor()
        # Главный поток отдаётся Tk: pystray крутит свой цикл в отдельном
        # потоке, а Tk в фоновом потоке падает. Пока окно скрыто, mainloop
        # просто крутится и разбирает очередь запросов из трея.
        win = SettingsWindow(tray)
        tray.settings = win
        win.serve(show=False)
    except Exception:
        import traceback
        with open(os.path.expanduser("~/ble_error.log"), "a", encoding="utf-8") as f:
            f.write(f"[tray] {datetime.now()}: {traceback.format_exc()}\n")
        raise
    except KeyboardInterrupt:
        stop_event.set()
        if tray.icon:
            tray.icon.stop()

def run_settings_only():
    # открыть окно настроек без трея
    import tkinter as tk
    parse_args()
    holder = {}

    class _App:
        def get_config(self):
            return load_config()

        def status_snapshot(self):
            return {'rssi': '--', 'state': 'settings', 'status': 'not monitoring'}

        def scan_devices(self, cb):
            def run():
                try:
                    import asyncio
                    cb(asyncio.run(collect_devices(12)))
                except Exception as e:
                    cb([], error=str(e))
            threading.Thread(target=run, daemon=True).start()

        def test_lock(self):
            if not load_config().get('dry_run'):
                lock_windows()

        def save_and_apply(self, cfg):
            save_config(cfg)

    from settings_window import SettingsWindow
    SettingsWindow(_App(), quit_on_hide=True).serve(show=True)


def run_console():
    parse_args()
    try:
        asyncio.run(monitor_loop())
    except KeyboardInterrupt:
        pass

def run_scan():
    dur = 30
    for a in sys.argv[2:]:
        try:
            dur = max(3, min(300, int(a)))
            break
        except ValueError:
            pass
    asyncio.run(scan_all(dur))

def stable_fingerprint(fps, min_len=8):
    """Наибольший общий hex-префикс всех наблюдавшихся fingerprint'ов.

    Это ровно то, что нужно скормить --fp: часть payload'а у часов может
    подтекать (счётчик, заряд), а начало остаётся постоянным.
    """
    hexes = [fp.replace('|', '').replace(':', '') for fp in fps if fp]
    if not hexes:
        return None
    common = hexes[0]
    for h in hexes[1:]:
        i = 0
        limit = min(len(common), len(h))
        while i < limit and common[i] == h[i]:
            i += 1
        common = common[:i]
        if len(common) < min_len:
            return None
    return common if len(common) >= min_len else None

def fp_prefix_match(a_list, b_list):
    """Оба списка могут описывать одно устройство: разные рекламные наборы
    дают вложенные payload (adv + scan response), и у ротирующих адрес
    меняется при неизменном содержимом."""
    for a in a_list:
        for b in b_list:
            if a == b or a.startswith(b) or b.startswith(a):
                return True
    return False

async def scan_all(duration=30):
    print(f"Scanning BLE devices... ({duration} sec, active)\n")

    found = {}

    def new_entry():
        return {'names': set(), 'addrs': set(), 'fp_list': [], 'pkts': 0, 'best': None}

    def fold(entry, device, adv, fp):
        if device.name:
            entry['names'].add(device.name)
        if device.address:
            entry['addrs'].add(device.address)
        if fp and fp not in entry['fp_list']:
            entry['fp_list'].append(fp)
        entry['pkts'] += 1
        rssi = adv.rssi if adv else None
        if rssi is not None and (entry['best'] is None or rssi > entry['best']):
            entry['best'] = rssi

    def on_device(device, adv):
        fp = adv_fingerprint(adv)
        # группируем по MAC: одно устройство может присылать разные рекламные
        # наборы (с именем и без), и по payload оно развалилось бы на строки
        entry = found.setdefault(device.address or fp or "(unknown)", new_entry())
        fold(entry, device, adv, fp)

    scanner = BleakScanner(detection_callback=on_device, scanning_mode="active")
    await scanner.start()
    try:
        await asyncio.sleep(duration)
    finally:
        await scanner.stop()

    if not found:
        print("No devices found. Bluetooth ON?")
        return

    # сливаем группы с совместимым payload: одно устройство под разными MAC
    merged = []
    for _, e in sorted(found.items(), key=lambda kv: kv[1]['best'] if kv[1]['best'] is not None else -999,
                       reverse=True):
        for m in merged:
            if fp_prefix_match(m['fp_list'], e['fp_list']):
                m['addrs'] |= e['addrs']
                m['names'] |= e['names']
                m['pkts'] += e['pkts']
                for fp in e['fp_list']:
                    if fp not in m['fp_list']:
                        m['fp_list'].append(fp)
                if e['best'] is not None and (m['best'] is None or e['best'] > m['best']):
                    m['best'] = e['best']
                break
        else:
            merged.append(e)

    rows = []
    for e in merged:
        names = sorted(n for n in e['names'] if n)
        rows.append({
            'name': names[0] if names else "(no name)",
            'best': e['best'], 'pkts': e['pkts'],
            'macs': len(e['addrs']), 'fps': len(e['fp_list']),
            'fp': e['fp_list'][0] if e['fp_list'] else None,
            'fp_list': e['fp_list'],
        })
    rows.sort(key=lambda r: r['best'] if r['best'] is not None else -999, reverse=True)

    print(f"{'Name':<20} {'RSSI':<8} {'MACs':<5} {'FPs':<4} {'Pkts':<6} {'Signal':<7} Fingerprint")
    print("-" * 118)
    for r in rows:
        rssi = r['best']
        rssi_str = f"{rssi} dBm" if rssi is not None else "N/A"
        bars = rssi_to_bars(rssi) if rssi is not None else ""
        fp = r['fp'] or "(no mfg/service data)"
        print(f"{r['name'][:19]:<20} {rssi_str:<8} {r['macs']:<5} {r['fps']:<4} {r['pkts']:<6} {bars:<7} {fp}")
    print()

    rotating = [r for r in rows if r['macs'] > 1]
    if rotating:
        print("MACs > 1 -> device rotates its BLE address; --addr will not work for it.")
        print("Match those by Fingerprint instead:")
        for r in rotating:
            fp = stable_fingerprint(r['fp_list'])
            if fp:
                print(f"   {r['name'][:19]:<20} --fp={fp}")
            else:
                print(f"   {r['name'][:19]:<20} --name=\"{r['name']}\"   (payload unstable)")
        print()
        print("Start with:  python ble_monitor.py --fp=<prefix> --lock=-65")
    else:
        print("MACs = 1 everywhere: no address randomization seen, --addr is safe.")
    print()
    print("Then calibrate in console mode:")
    print("   python ble_monitor.py --console --addr=<MAC> --lock=-65")
    print()


def _quiet_stdio():
    # Под pythonw.exe sys.stdout/sys.stderr равны None, и любой print()
    # падает с AttributeError. Подменяем на пустые потоки.
    class _Null:
        def write(self, *_):
            return 0
        def flush(self):
            pass
        def isatty(self):
            return False
    if sys.stdout is None:
        sys.stdout = _Null()
    if sys.stderr is None:
        sys.stderr = _Null()

def detach_from_console():
    # Трей-режим не должен держать окно консоли. Если запустили через
    # python.exe - перезапускаем себя на pythonw.exe и выходим.
    if os.name != 'nt':
        return False
    if 'pythonw' in os.path.basename(sys.executable).lower():
        return False
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), 'pythonw.exe')
    if not os.path.exists(cand):
        return False
    import subprocess
    flags = 0x00000008 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
    try:
        subprocess.Popen([cand] + sys.argv,
                         cwd=os.path.dirname(os.path.abspath(__file__)),
                         close_fds=True, creationflags=flags)
    except Exception:
        return False
    return True

def wants_console():
    # режимы, которым stdout нужен по делу
    if CONSOLE_MODE:
        return True
    argv = sys.argv[1:]
    if not argv:
        return False
    if argv[0] == 'scan':
        return True
    if '--help' in argv or '-h' in argv:
        return True
    return False

def main():
    _quiet_stdio()
    if '--help' in sys.argv or '-h' in sys.argv:
        usage()
        return
    if '--settings' in sys.argv or '-s' in sys.argv:
        run_settings_only()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "scan":
        run_scan()
        return
    if CONSOLE_MODE:
        run_console()
    else:
        if not wants_console() and detach_from_console():
            return
        run_tray()

if __name__ == "__main__":
    main()
