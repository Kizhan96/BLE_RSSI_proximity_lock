import os
import queue


TASK_NAME = 'BLEProximityLock'

BG = '#f4f5f7'
CARD = '#ffffff'
BORDER = '#d7dae0'
FG = '#1c1f24'
MUTED = '#6b7280'
GOOD = '#0f8a3d'
WARN = '#b7791f'
BAD = '#c53030'


def powershell_quote(text):
    return "'" + str(text).replace("'", "''") + "'"


def enable_dpi_awareness():
    """Без этого окно рисуется в физических пикселях и на 125-150% экранах
    получается мелким, а часть подписей обрезается."""
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


class SettingsWindow:
    """Окно настроек.

    Tk обязан жить в главном потоке, иначе падает с
    "async handler deleted by the wrong thread". Поэтому окно владеет
    главным потоком процесса (serve() блокирует в mainloop), а трей
    общается с ним через очередь, которую разбирает after().

    Вёрстка - три колонки в одну строку, без прокрутки: min-size выставлен
    по самому широкому содержимому, так что элементы не обрезаются и
    колесо мыши ничего не делает.

    Закрытие окна его прячет, а не убивает: трей должен жить дальше.
    show() можно звать из любого потока - он только кладёт запрос в очередь.
    """

    MIN_W = 1060
    MIN_H = 560

    def __init__(self, app, quit_on_hide=False):
        self.app = app
        # Без трея (режим --settings) прятать окно некуда: закрытие = выход.
        # С треем закрытие только прячет, иначе иконка пропала бы из панели задач.
        self.quit_on_hide = quit_on_hide
        self.root = None
        self.requests = queue.Queue()
        self.vars = {}
        self.status_var = None
        self.state_var = None
        self.status_dot = None
        self.device_list = None
        self.scan_status = None
        self.log_box = None
        self._scan_rows = []
        self._closing = False
        self._timers = []

    # ---------- таймеры ----------

    def _every(self, ms, fn):
        # after() не отменяется сам при destroy() и потом ругается
        # "invalid command name", поэтому держим id и гасим в _destroy
        try:
            ident = self.root.after(ms, fn)
        except Exception:
            return
        self._timers.append(ident)
        if len(self._timers) > 16:
            self._timers = self._timers[-8:]

    def _cancel_timers(self):
        for ident in self._timers:
            try:
                self.root.after_cancel(ident)
            except Exception:
                pass
        self._timers = []

    # ---------- вход из других потоков ----------

    def show(self):
        self.requests.put(('show', None))

    def hide(self):
        self.requests.put(('hide', None))

    def quit_app(self):
        self.requests.put(('quit', None))

    # ---------- главный поток ----------

    def serve(self, show=False):
        enable_dpi_awareness()
        import tkinter as tk
        from tkinter import ttk, font as tkfont

        root = tk.Tk()
        self.root = root
        root.withdraw()
        root.title('BLE Proximity Lock')
        root.configure(bg=BG)

        cfg = self.app.get_config()
        try:
            self._autostart_real = autostart_enabled()
            cfg['autostart_win'] = self._autostart_real
        except Exception:
            self._autostart_real = cfg.get('autostart_win')

        self._init_style(ttk, tkfont)

        shell = ttk.Frame(root, style='App.TFrame', padding=(12, 10, 12, 10))
        shell.pack(fill='both', expand=True)
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(0, weight=1)

        cols = ttk.Frame(shell, style='App.TFrame')
        cols.grid(row=0, column=0, sticky='nsew')
        # три колонки по ширину, равные - содержимое выравнивается предсказуемо
        cols.columnconfigure(0, weight=3, uniform='c')
        cols.columnconfigure(1, weight=3, uniform='c')
        cols.columnconfigure(2, weight=3, uniform='c')
        cols.rowconfigure(0, weight=1)

        self._build_device_card(ttk, tk, cols, cfg, 0)
        self._build_lock_card(ttk, tk, cols, cfg, 1)
        self._build_state_card(ttk, tk, cols, 2)

        self._build_footer(ttk, tk, shell, cols)

        geom = cfg.get('window_geometry')
        if geom:
            try:
                root.geometry(geom)
            except Exception:
                root.geometry('%dx%d' % (self.MIN_W, self.MIN_H))
        else:
            root.geometry('%dx%d' % (self.MIN_W, self.MIN_H))
        root.minsize(self.MIN_W, self.MIN_H)
        root.resizable(True, True)

        root.protocol('WM_DELETE_WINDOW', self.hide)
        root.bind('<Escape>', lambda e: self.hide())

        self._every(150, self._pump)
        self._every(400, self._tick_status)
        self._every(120, self._present if show else self.hide)

        root.mainloop()

    def _init_style(self, ttk, tkfont):
        self._log_font = tkfont.Font(family='Consolas', size=8)
        self._mono_font = tkfont.Font(family='Consolas', size=9)
        st = ttk.Style()
        try:
            st.theme_use('vista')
        except Exception:
            pass
        st.configure('App.TFrame', background=BG)
        st.configure('Card.TFrame', background=CARD)
        st.configure('Title.TLabel', background=CARD, foreground=FG,
                     font=('Segoe UI', 10, 'bold'))
        st.configure('Hint.TLabel', background=CARD, foreground=MUTED,
                     font=('Segoe UI', 8))
        st.configure('Field.TLabel', background=CARD, foreground=FG,
                     font=('Segoe UI', 9))
        st.configure('Status.TLabel', background=CARD, foreground=FG,
                     font=('Segoe UI', 9))
        st.configure('Accent.TButton', font=('Segoe UI', 9, 'bold'))
        st.configure('TButton', font=('Segoe UI', 9))
        st.configure('TLabel', background=CARD, font=('Segoe UI', 9))
        st.configure('Card.TLabelframe', background=CARD, bordercolor=BORDER,
                     relief='solid', borderwidth=1)
        st.configure('Card.TLabelframe.Label', background=CARD, foreground=FG,
                     font=('Segoe UI', 9, 'bold'))
        st.configure('TLabelframe', bordercolor=BORDER)

    # ---------- карточки ----------

    def _card(self, ttk, parent, title, column):
        card = ttk.Labelframe(parent, text=title, style='Card.TLabelframe',
                             padding=(10, 6, 10, 8))
        card.grid(row=0, column=column, sticky='nsew',
                  padx=(0, 7) if column < 2 else 0)
        card.columnconfigure(0, weight=1)
        return card

    def _build_device_card(self, ttk, tk, parent, cfg, col):
        card = self._card(ttk, parent, 'Устройство и сканирование', col)
        row = [0]

        def field(key, label, hint):
            r = row[0]
            ttk.Label(card, text=label, style='Field.TLabel').grid(
                row=r, column=0, sticky='w', pady=(4, 0))
            var = tk.StringVar(value=str(cfg.get(key, '') or ''))
            self.vars[key] = var
            ttk.Entry(card, textvariable=var, width=20).grid(
                row=r, column=1, sticky='ew', padx=(8, 0), pady=(4, 0))
            ttk.Label(card, text=hint, style='Hint.TLabel').grid(
                row=r + 1, column=1, sticky='w', padx=(8, 0))
            row[0] = r + 2

        field('target_addr', 'MAC-адрес', 'постоянный адрес')
        field('target_name', 'Имя', 'запасной вариант')
        field('target_fp', 'Отпечаток', 'для ротации адреса')
        field('target_beacon', 'iBeacon UUID', 'если это iBeacon')

        r = row[0] + 1
        ttk.Label(card, text='Устройства рядом', style='Title.TLabel').grid(
            row=r, column=0, columnspan=2, sticky='w')

        r += 1
        wrap = tk.Frame(card, bg=BORDER)
        wrap.grid(row=r, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)
        self.device_list = tk.Listbox(
            wrap, height=8, borderwidth=0, relief='flat', highlightthickness=0,
            bg=CARD, fg=FG, font=self._log_font, selectbackground='#cfe0f7',
            selectforeground=FG, activestyle='none', exportselection=False)
        self.device_list.grid(row=0, column=0, sticky='nsew', padx=1, pady=1)

        r += 1
        btns = ttk.Frame(card, style='Card.TFrame')
        btns.grid(row=r, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        ttk.Button(btns, text='Сканировать', command=self._on_scan).pack(side='left')
        ttk.Button(btns, text='Взять выбранное', command=self._on_pick).pack(
            side='left', padx=(6, 0))
        self.scan_status = tk.StringVar(value='не сканировалось')
        ttk.Label(btns, textvariable=self.scan_status, style='Hint.TLabel').pack(
            side='left', padx=(8, 0))

    def _build_lock_card(self, ttk, tk, parent, cfg, col):
        top = self._card(ttk, parent, 'Блокировка', col)
        bot = ttk.Labelframe(parent, text='Обработка сигнала',
                             style='Card.TLabelframe', padding=(10, 6, 10, 8))
        bot.grid(row=1, column=col, sticky='nsew', padx=(0, 7) if col < 2 else 0,
                 pady=(7, 0))
        bot.columnconfigure(0, weight=1)

        def number(parent, row, key, label, hint, default):
            ttk.Label(parent, text=label, style='Field.TLabel').grid(
                row=row, column=0, sticky='w', pady=(4, 0))
            var = tk.StringVar(value=str(cfg.get(key, default)))
            self.vars[key] = var
            ttk.Entry(parent, textvariable=var, width=8).grid(
                row=row, column=1, sticky='e', padx=(8, 0), pady=(4, 0))
            ttk.Label(parent, text=hint, style='Hint.TLabel').grid(
                row=row, column=2, sticky='w', padx=(6, 0))

        def check(parent, row, key, label):
            var = tk.BooleanVar(value=bool(cfg.get(key)))
            self.vars[key] = var
            ttk.Checkbutton(parent, text=label, variable=var).grid(
                row=row, column=0, columnspan=3, sticky='w', pady=(5, 0))

        r = 0
        number(top, r, 'lock', 'Блокировать ниже', 'dBm, пусто = выключить', -60); r += 1
        number(top, r, 'unlock', 'Взводить выше', 'dBm, пусто = порог + 8', ''); r += 1
        number(top, r, 'hold', 'Держать низким', 'секунд подряд', 30); r += 1
        number(top, r, 'lock_count', 'Подряд низких', 'если hold = 0', 3); r += 1
        number(top, r, 'cooldown', 'Пауза', 'секунд', 30); r += 1
        check(top, r, 'dry_run', 'Пробный режим (не блокировать)'); r += 1
        check(top, r, 'auto_start', 'Наблюдение сразу при запуске')

        r = 0
        number(bot, r, 'timeout', 'Таймаут без пакетов', 'секунд', 25); r += 1
        number(bot, r, 'median', 'Окно медианы', '1-31', 3); r += 1
        number(bot, r, 'jump', 'Сброс при скачке', 'dB', 20); r += 1
        number(bot, r, 'interval', 'Обновление экрана', 'секунд', 1); r += 1
        check(bot, r, 'autostart_win', 'Запуск при входе в Windows')

    def _build_state_card(self, ttk, tk, parent, col):
        card = self._card(ttk, parent, 'Состояние', col)
        self.state_var = tk.StringVar(value='нет данных')
        ttk.Label(card, textvariable=self.state_var, font=self._mono_font,
                  justify='left', background=CARD, foreground=FG).grid(
            row=0, column=0, sticky='nw')

        hint = ('Порог подбирай по замеру:\n'
                '  1. нажми Сканировать\n'
                '  2. выбери устройство\n'
                '  3. посиди 1 мин, потом отойди\n'
                '     на 3-5 метров\n'
                '  4. поставь порог между\n'
                '     медианой за столом\n'
                '     и медианой вдали')
        ttk.Label(card, text=hint, style='Hint.TLabel', justify='left').grid(
            row=1, column=0, sticky='nw', pady=(12, 0))

    def _build_footer(self, ttk, tk, shell, cols):
        footer = ttk.Frame(shell, style='Card.TFrame', padding=(10, 6, 10, 6))
        footer.grid(row=1, column=0, sticky='ew', pady=(10, 0))
        footer.columnconfigure(1, weight=1)

        self.status_dot = tk.Canvas(footer, width=12, height=12,
                                    highlightthickness=0, bg=CARD)
        self.status_dot.grid(row=0, column=0, sticky='w')
        self._dot = self.status_dot.create_oval(2, 2, 10, 10, fill=MUTED, outline='')

        self.status_var = tk.StringVar(value='—')
        ttk.Label(footer, textvariable=self.status_var, style='Status.TLabel').grid(
            row=0, column=1, sticky='w', padx=(8, 0))

        buttons = ttk.Frame(footer, style='Card.TFrame')
        buttons.grid(row=0, column=2, sticky='e')
        ttk.Button(buttons, text='Проверить блокировку',
                   command=self._on_test).pack(side='left', padx=(0, 6))
        ttk.Button(buttons, text='По умолчанию',
                   command=self._on_defaults).pack(side='left', padx=(0, 6))
        ttk.Button(buttons, text='Скрыть', command=self.hide).pack(side='left', padx=(0, 6))
        ttk.Button(buttons, text='Сохранить', style='Accent.TButton',
                   command=self._on_save).pack(side='left')

        self.log_box = tk.Text(footer, height=2, font=self._log_font, bd=0,
                               bg='#fbfbfc', fg=MUTED, relief='flat',
                               highlightthickness=1, highlightbackground=BORDER)
        self.log_box.grid(row=1, column=0, columnspan=3, sticky='ew', pady=(6, 0))
        self.log_box.config(state='disabled')

    # ---------- очередь ----------

    def _pump(self):
        try:
            while True:
                try:
                    kind, payload = self.requests.get_nowait()
                except queue.Empty:
                    break
                if kind == 'show':
                    self._present()
                elif kind == 'hide':
                    self._hide()
                elif kind == 'scan':
                    self._apply_scan(payload[0], payload[1])
                elif kind == 'log':
                    self._append_log(payload)
                elif kind == 'quit':
                    self._destroy()
                    return
        except Exception:
            pass
        if not self._closing and self.root:
            self._every(200, self._pump)

    def _present(self):
        try:
            self.root.deiconify()
            self.root.lift()
            try:
                self.root.focus_force()
            except Exception:
                pass
        except Exception:
            pass

    def _hide(self):
        if self.quit_on_hide:
            self._destroy()
            return
        try:
            self.root.withdraw()
        except Exception:
            pass

    def _destroy(self):
        self._closing = True
        self._cancel_timers()
        try:
            self._save_geometry()
        except Exception:
            pass
        if self.root:
            try:
                self.root.destroy()
            except Exception:
                pass

    def _save_geometry(self):
        try:
            cfg = self.app.get_config()
            cfg['window_geometry'] = self.root.geometry()
            self.app.save_geometry(cfg)
        except Exception:
            pass

    # ---------- значения ----------

    def _collect(self):
        out = {k: v.get() for k, v in self.vars.items()}

        def as_int(key, default):
            try:
                return int(float(str(out.get(key)).strip()))
            except (TypeError, ValueError):
                return default

        def blank(key):
            return not str(out.get(key, '')).strip()

        unlock = None if blank('unlock') else as_int('unlock', -52)
        cfg = {
            'target_addr': str(out.get('target_addr', '')).strip(),
            'target_name': str(out.get('target_name', '')).strip(),
            'target_fp': str(out.get('target_fp', '')).strip(),
            'target_beacon': str(out.get('target_beacon', '')).strip(),
            'lock': None if blank('lock') else as_int('lock', -60),
            'unlock': unlock,
            'hold': max(0, as_int('hold', 30)),
            'lock_count': max(1, as_int('lock_count', 3)),
            'cooldown': max(5, as_int('cooldown', 30)),
            'timeout': max(2, as_int('timeout', 25)),
            'median': max(1, min(31, as_int('median', 3))),
            'jump': max(5, as_int('jump', 20)),
            'interval': max(1, as_int('interval', 1)),
            'dry_run': bool(out.get('dry_run')),
            'auto_start': bool(out.get('auto_start')),
            'autostart_win': bool(out.get('autostart_win')),
        }
        if cfg['lock'] is not None:
            cfg['lock'] = max(-127, min(0, -abs(cfg['lock'])))
            if unlock is not None:
                cfg['unlock'] = max(-127, min(0, -abs(unlock)))
        return cfg

    # ---------- действия ----------

    def _on_scan(self):
        self.scan_status.set('сканирование, ~12 с...')
        self.device_list.delete(0, 'end')
        self.app.scan_devices(
            lambda rows, error=None: self.requests.put(('scan', (rows, error))))

    def _apply_scan(self, rows, error):
        self.device_list.delete(0, 'end')
        self._scan_rows = rows
        for label, addr, name, fp, macs in rows:
            self.device_list.insert('end', label)
        if error:
            self.scan_status.set('ошибка')
            self._append_log('скан не удался: %s' % error)
        elif not rows:
            self.scan_status.set('ничего не найдено')
        else:
            self.scan_status.set('найдено: %d' % len(rows))

    def _on_pick(self):
        sel = self.device_list.curselection()
        if not sel:
            self._append_log('сначала выбери устройство из списка')
            return
        _, addr, name, fp, macs = self._scan_rows[sel[0]]
        if macs > 1 and fp:
            self.vars['target_fp'].set(fp)
            self.vars['target_addr'].set('')
            self._append_log('адрес меняется -> взят отпечаток')
        elif addr:
            self.vars['target_addr'].set(addr)
            self.vars['target_fp'].set('')
            self._append_log('взят MAC %s' % addr)
        elif name:
            self.vars['target_name'].set(name)
            self._append_log('взято имя %s' % name)

    def _on_test(self):
        self.app.test_lock()

    def _on_defaults(self):
        from ble_monitor import CONFIG_DEFAULTS
        for key, value in CONFIG_DEFAULTS.items():
            if key in self.vars:
                self.vars[key].set(str(value))
        self._append_log('значения по умолчанию')

    def _on_save(self):
        cfg = self._collect()
        cfg['window_geometry'] = self.root.geometry()
        self._append_log('сохраняю и перезапускаю монитор...')
        try:
            self.app.save_and_apply(cfg)
            self._append_log('сохранено, монитор перезапущен')
        except Exception as e:
            self._append_log('ошибка: %s' % e)
            return
        self._hide()

    # ---------- живые данные ----------

    def _append_log(self, line):
        if not self.log_box:
            return
        self.log_box.config(state='normal')
        self.log_box.insert('end', str(line).rstrip() + '\n')
        self.log_box.see('end')
        self.log_box.config(state='disabled')

    def _tick_status(self):
        if self._closing or not self.root:
            return
        try:
            snap = self.app.status_snapshot()
            if snap and self.status_var:
                self.status_var.set('RSSI {rssi}    {status}'.format(**snap))
                colour = {'armed': GOOD, 'low': WARN, 'locked': BAD}.get(
                    snap.get('state'), MUTED)
                self.status_dot.itemconfigure(self._dot, fill=colour)
            self._render_state()
            self._every(500, self._tick_status)
        except Exception:
            pass

    def _render_state(self):
        if not self.state_var:
            return
        rt = {}
        try:
            rt = self.app.runtime_snapshot()
        except Exception:
            rt = {}
        if not rt or not rt.get('count'):
            self.state_var.set('нет данных\nнаблюдение не идёт')
            return
        fmt = lambda v: '--' if v is None else (
            '%d' % v if isinstance(v, (int,)) else '%.0f' % v)
        lines = [
            'устройство  %s' % (rt.get('device') or '(no name)'),
            'адрес      %s' % (rt.get('addr') or '--'),
            '',
            'rssi       %s dBm' % fmt(rt.get('rssi')),
            'медиана    %s dBm' % fmt(rt.get('median')),
            'min/max    %s / %s' % (fmt(rt.get('min')), fmt(rt.get('max'))),
            'среднее    %s dBm' % fmt(rt.get('avg')),
            '',
            'замеров    %d' % (rt.get('count') or 0),
            'дублей     %d' % (rt.get('duplicates') or 0),
            'не измерено %d' % (rt.get('invalid') or 0),
        ]
        seen = rt.get('last_seen')
        if seen:
            import time as _t
            lines.append('обновлено  %d с назад' % int(_t.time() - seen))
        self.state_var.set('\n'.join(lines))


def register_autostart(enabled, args_line, workdir, pythonw):
    import subprocess
    if enabled:
        script = (
            "$a = New-ScheduledTaskAction -Execute {exe} -Argument {args} "
            "-WorkingDirectory {wd}; "
            "$t = New-ScheduledTaskTrigger -AtLogOn; "
            "$p = New-ScheduledTaskPrincipal -UserId $env:USERDOMAIN\\$env:USERNAME "
            "-LogonType Interactive -RunLevel Limited; "
            "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
            "-DontStopIfGoingOnBatteries -StartWhenAvailable "
            "-ExecutionTimeLimit (New-TimeSpan -Hours 0) -MultipleInstances IgnoreNew; "
            "Register-ScheduledTask -TaskName {name} -Action $a -Trigger $t "
            "-Principal $p -Settings $s -Force | Out-Null"
        ).format(exe=powershell_quote(pythonw), args=powershell_quote(args_line),
                 wd=powershell_quote(workdir), name=powershell_quote(TASK_NAME))
    else:
        script = ("Unregister-ScheduledTask -TaskName {name} -Confirm:$false "
                  "-ErrorAction SilentlyContinue").format(name=powershell_quote(TASK_NAME))

    try:
        proc = subprocess.run(
            ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', script],
            capture_output=True, text=True, timeout=60)
    except Exception as e:
        return False, str(e)
    return proc.returncode == 0, (proc.stderr or '').strip()


def autostart_enabled():
    import subprocess
    try:
        proc = subprocess.run(
            ['powershell', '-NoProfile', '-Command',
             "if (Get-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue) "
             "{ 'yes' } else { 'no' }" % TASK_NAME],
            capture_output=True, text=True, timeout=30)
        return 'yes' in (proc.stdout or '').lower()
    except Exception:
        return False