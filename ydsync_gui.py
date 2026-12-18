# -*- coding: utf-8 -*-
"""
ydsync_gui.py — GUI-обёртка для rclone (синхронизация с Яндекс Диском).

Возможности:
  * Выбор источника, назначения (remote:path), режима sync/copy.
  * Ограничение частоты запросов, исключения системных/временных файлов.
  * Кнопки: предпросмотр (dry-run), синхронизация, создание задачи в Планировщике.
  * Логирование в файл + окно вывода.

Режимы запуска:
  (без аргументов)   — открыть GUI
  --run              — выполнить синхронизацию без GUI (для Планировщика задач)
  --run-dry          — выполнить предпросмотр без GUI
  --print-cmd        — вывести команду rclone и выйти (отладка)
"""

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "ydsync_config.json")
RCLONE = "rclone"
TASK_NAME = "YDSync"

# Скрывать окна консоли у всех дочерних процессов (Windows).
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEFAULT_CONFIG = {
    "source": r"D:\YD\YandexDisk",
    "dest": "ydisk:",
    "mode": "sync",  # sync | copy | bisync
    "tpslimit": 5,
    "exclude_desktop_ini": True,
    "exclude_thumbs": True,
    "exclude_temp": True,
    "log_sync": os.path.join(APP_DIR, "sync.log"),
    "log_dry": os.path.join(APP_DIR, "dry_run.log"),
    # Двусторонняя синхронизация (bisync)
    "bisync_conflict": "newer",   # none|newer|older|larger|smaller|path1|path2
    "bisync_resync_mode": "newer",  # чем разрешать конфликт при первом --resync
    "bisync_max_delete": 100,     # предохранитель от массовых удалений
    "bisync_workdir": os.path.join(APP_DIR, "bisync_state"),
    # Режим слежения (near real-time)
    "watch_debounce": 8,          # секунд тишины после изменения
    "watch_poll": 5,              # секунд между проверками локальных изменений
    "watch_cloud_interval": 180,  # секунд между опросами облака
    "watch_log": os.path.join(APP_DIR, "watch.log"),
}


# --------------------------------------------------------------------------
# Конфигурация
# --------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print("Не удалось прочитать конфиг: %s" % e, file=sys.stderr)
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------
# Построение команды rclone
# --------------------------------------------------------------------------
def build_command(cfg, dry_run=False):
    cmd = [RCLONE, cfg["mode"], cfg["source"], cfg["dest"]]
    if dry_run:
        cmd.append("--dry-run")
    cmd += ["--progress", "--tpslimit", str(cfg.get("tpslimit", 5))]
    log = cfg.get("log_dry") if dry_run else cfg.get("log_sync")
    if log:
        cmd += ["--log-file", log]
    cmd += ["--log-level", "INFO"]
    if cfg.get("exclude_desktop_ini"):
        cmd += ["--exclude", "desktop.ini"]
    if cfg.get("exclude_thumbs"):
        cmd += ["--exclude", "Thumbs.db"]
    if cfg.get("exclude_temp"):
        cmd += ["--exclude", "~$*"]
    return cmd


def build_bisync_command(cfg, dry_run=False, resync=False):
    """Двусторонняя синхронизация rclone bisync (ПК ⇄ облако)."""
    cmd = [RCLONE, "bisync", cfg["source"], cfg["dest"]]
    if resync:
        cmd.append("--resync")
        mode = cfg.get("bisync_resync_mode", "newer")
        if mode and mode != "none":
            cmd += ["--resync-mode", mode]
    if dry_run:
        cmd.append("--dry-run")
    cmd += ["--tpslimit", str(cfg.get("tpslimit", 5))]
    wd = cfg.get("bisync_workdir")
    if wd:
        cmd += ["--workdir", wd]
    # Автовосстановление после обрывов
    cmd += ["--resilient", "--recover"]
    # Разрешение конфликтов
    cmode = cfg.get("bisync_conflict", "newer")
    if cmode and cmode != "none":
        cmd += ["--conflict-resolve", cmode]
    # Предохранитель от массовых удалений
    md = int(cfg.get("bisync_max_delete", 100) or 0)
    if md > 0:
        cmd += ["--max-delete", str(md)]
    log = cfg.get("log_dry") if dry_run else cfg.get("log_sync")
    if log:
        cmd += ["--log-file", log]
    cmd += ["--log-level", "INFO"]
    if cfg.get("exclude_desktop_ini"):
        cmd += ["--exclude", "desktop.ini"]
    if cfg.get("exclude_thumbs"):
        cmd += ["--exclude", "Thumbs.db"]
    if cfg.get("exclude_temp"):
        cmd += ["--exclude", "~$*"]
    return cmd


def bisync_initialized(cfg):
    """Проверяет, был ли уже успешный bisync (есть файлы состояния)."""
    wd = cfg.get("bisync_workdir")
    if not wd or not os.path.isdir(wd):
        return False
    try:
        for root, dirs, files in os.walk(wd):
            for fn in files:
                if fn.endswith(".lst"):
                    return True
    except Exception:
        pass
    return False


def build_command_for(cfg, dry_run=False, resync=False):
    """Выбрать команду в зависимости от режима (sync/copy/bisync)."""
    if cfg.get("mode") == "bisync":
        # Первый запуск bisync обязательно требует --resync.
        if not resync and not bisync_initialized(cfg):
            resync = True
        return build_bisync_command(cfg, dry_run=dry_run, resync=resync)
    return build_command(cfg, dry_run=dry_run)


def run_headless(dry_run=False):
    """Запуск синхронизации без GUI (для Планировщика задач)."""
    cfg = load_config()
    cmd = build_command_for(cfg, dry_run=dry_run)
    log = cfg.get("log_dry") if dry_run else cfg.get("log_sync")

    # Защита от дублей: если синхронизация уже идёт — тихо выходим.
    lock = SingleInstance()
    if not lock.acquired:
        try:
            with open(log, "a", encoding="utf-8") as lf:
                lf.write("\n=== %s : ПРОПУЩЕНО, другая синхронизация уже выполняется ===\n"
                         % ("DRY-RUN" if dry_run else "SYNC"))
        except Exception:
            pass
        return 0

    try:
        with open(log, "a", encoding="utf-8") as lf:
            lf.write("\n=== %s : %s ===\n" % (
                "DRY-RUN" if dry_run else "SYNC",
                __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL,
                              creationflags=NO_WINDOW)
        return proc.returncode
    except Exception as e:
        try:
            with open(log, "a", encoding="utf-8") as lf:
                lf.write("ОШИБКА запуска: %s\n" % e)
        except Exception:
            pass
        return 1
    finally:
        lock.release()


# --------------------------------------------------------------------------
# Вспомогательное
# --------------------------------------------------------------------------
MUTEX_NAME = "Global\\YDSync_rclone_mutex"


class SingleInstance:
    """Именованный мьютекс Windows: не даёт запускать две синхронизации
    одновременно (из GUI, Планировщика или .bat). Освобождается
    автоматически при завершении или падении процесса."""

    ERROR_ALREADY_EXISTS = 183

    def __init__(self, name=MUTEX_NAME):
        self.handle = None
        self.acquired = False
        try:
            import ctypes
            from ctypes import wintypes
            self._ctypes = ctypes
            self._wintypes = wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL,
                                              wintypes.LPCWSTR]
            handle = kernel32.CreateMutexW(None, True, name)
            last_err = ctypes.get_last_error()
            self.handle = handle
            if not handle:
                self.acquired = True  # не смогли проверить — не блокируем
            elif last_err == self.ERROR_ALREADY_EXISTS:
                self.acquired = False
            else:
                self.acquired = True
        except Exception:
            self.acquired = True  # на не-Windows просто пропускаем проверку

    def release(self):
        if self.handle:
            try:
                self._ctypes.windll.kernel32.ReleaseMutex(self.handle)
                self._ctypes.windll.kernel32.CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None
        self.acquired = False


def pythonw_path():
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def rclone_running():
    """True, если уже запущен процесс rclone (напр. из .bat или Планировщика)."""
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq rclone.exe", "/NH"],
                           capture_output=True, text=True, encoding="cp866",
                           creationflags=subprocess.CREATE_NO_WINDOW)
        return "rclone.exe" in (r.stdout or "")
    except Exception:
        return False


def is_remote(path):
    """True, если путь — это remote rclone (ydisk:...), а не локальный (D:\\...)."""
    if not path:
        return False
    # Локальный путь: 'D:\\...', '\\\\server\\...' или есть разделитель '\\'
    if len(path) >= 2 and path[1] == ":" and (len(path) == 2 or path[2] in "\\/"):
        return False
    if "\\" in path:
        return False
    # Есть ':' (ydisk: или ydisk:path) — считаем remote
    return ":" in path


def transfer_direction(cfg):
    """Направление передачи: 'up' (на сервер), 'down' (на ПК), 'both' (двусторонне)."""
    mode = cfg.get("mode")
    if mode == "bisync":
        return "both"
    src_remote = is_remote(cfg.get("source", ""))
    dst_remote = is_remote(cfg.get("dest", ""))
    if src_remote and not dst_remote:
        return "down"
    if dst_remote and not src_remote:
        return "up"
    return "both"


def direction_text(direction):
    return {
        "up": "загрузка на сервер…",
        "down": "скачивание на ПК…",
        "both": "двусторонний обмен…",
    }.get(direction, "синхронизация…")


def task_exists():
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.proc = None
        self._lock = None
        self._phase = None
        self.q = queue.Queue()

        root.title("Yandex Disk Sync — управление синхронизацией")
        root.geometry("760x640")
        root.minsize(680, 560)

        pad = {"padx": 8, "pady": 4}
        frm = ttk.Frame(root)
        frm.pack(fill="both", expand=True, padx=10, pady=10)

        # --- Источник ---
        ttk.Label(frm, text="Источник (локальная папка):").grid(row=0, column=0, sticky="w", **pad)
        self.var_source = tk.StringVar(value=self.cfg["source"])
        ttk.Entry(frm, textvariable=self.var_source).grid(row=0, column=1, sticky="ew", **pad)
        ttk.Button(frm, text="Обзор…", command=self.browse_source).grid(row=0, column=2, **pad)

        # --- Назначение ---
        ttk.Label(frm, text="Назначение (remote:path):").grid(row=1, column=0, sticky="w", **pad)
        self.var_dest = tk.StringVar(value=self.cfg["dest"])
        ttk.Entry(frm, textvariable=self.var_dest).grid(row=1, column=1, sticky="ew", **pad)
        ttk.Label(frm, text="напр. ydisk:  или  ydisk:Backup").grid(row=1, column=2, sticky="w", **pad)

        # --- Режим ---
        ttk.Label(frm, text="Режим:").grid(row=2, column=0, sticky="w", **pad)
        self.var_mode = tk.StringVar(value=self.cfg["mode"])
        mode_frm = ttk.Frame(frm)
        mode_frm.grid(row=2, column=1, columnspan=2, sticky="w", **pad)
        ttk.Radiobutton(mode_frm, text="sync (зеркало, удаляет в облаке)",
                        variable=self.var_mode, value="sync").pack(side="left")
        ttk.Radiobutton(mode_frm, text="copy (только копирование)",
                        variable=self.var_mode, value="copy").pack(side="left", padx=8)
        ttk.Radiobutton(mode_frm, text="bisync (двусторонне)",
                        variable=self.var_mode, value="bisync").pack(side="left", padx=8)

        # --- tpslimit ---
        ttk.Label(frm, text="Лимит запросов (--tpslimit):").grid(row=3, column=0, sticky="w", **pad)
        self.var_tps = tk.IntVar(value=self.cfg["tpslimit"])
        ttk.Spinbox(frm, from_=1, to=50, textvariable=self.var_tps, width=6).grid(row=3, column=1, sticky="w", **pad)

        # --- Исключения ---
        ttk.Label(frm, text="Исключать:").grid(row=4, column=0, sticky="nw", **pad)
        exc_frm = ttk.Frame(frm)
        exc_frm.grid(row=4, column=1, columnspan=2, sticky="w", **pad)
        self.var_ex_desktop = tk.BooleanVar(value=self.cfg["exclude_desktop_ini"])
        self.var_ex_thumbs = tk.BooleanVar(value=self.cfg["exclude_thumbs"])
        self.var_ex_temp = tk.BooleanVar(value=self.cfg["exclude_temp"])
        ttk.Checkbutton(exc_frm, text="desktop.ini", variable=self.var_ex_desktop).pack(side="left")
        ttk.Checkbutton(exc_frm, text="Thumbs.db", variable=self.var_ex_thumbs).pack(side="left", padx=12)
        ttk.Checkbutton(exc_frm, text="~$* (временные Office)", variable=self.var_ex_temp).pack(side="left")

        frm.columnconfigure(1, weight=1)

        # --- Подключение / авторизация ---
        conn_frm = ttk.LabelFrame(root, text="Подключение к Яндекс Диску (rclone remote)")
        conn_frm.pack(fill="x", padx=10, pady=6)
        ttk.Label(conn_frm, text="Remote:").pack(side="left", padx=(6, 2), pady=6)
        self.var_remote = tk.StringVar(value=self.remote_name(self.cfg.get("dest", "ydisk:")))
        ttk.Entry(conn_frm, textvariable=self.var_remote, width=14).pack(side="left", pady=6)
        self.btn_check = ttk.Button(conn_frm, text="Проверить подключение",
                                    command=self.check_connection)
        self.btn_check.pack(side="left", padx=6, pady=6)
        self.btn_auth = ttk.Button(conn_frm, text="Авторизоваться (открыть браузер)",
                                   command=self.authorize)
        self.btn_auth.pack(side="left", padx=6, pady=6)
        self.lbl_conn = ttk.Label(conn_frm, text="")
        self.lbl_conn.pack(side="left", padx=8)

        # --- Кнопки ---
        btn_frm = ttk.Frame(root)
        btn_frm.pack(fill="x", padx=10)
        self.btn_save = ttk.Button(btn_frm, text="Сохранить настройки", command=self.save)
        self.btn_save.pack(side="left", padx=4, pady=4)
        self.btn_dry = ttk.Button(btn_frm, text="Предпросмотр (dry-run)", command=lambda: self.start(dry_run=True))
        self.btn_dry.pack(side="left", padx=4, pady=4)
        self.btn_run = ttk.Button(btn_frm, text="Синхронизировать", command=lambda: self.start(dry_run=False))
        self.btn_run.pack(side="left", padx=4, pady=4)
        self.btn_stop = ttk.Button(btn_frm, text="Стоп", command=self.stop, state="disabled")
        self.btn_stop.pack(side="left", padx=4, pady=4)

        sched_frm = ttk.LabelFrame(root, text="Автоматический запуск (Планировщик задач Windows)")
        sched_frm.pack(fill="x", padx=10, pady=6)
        self.btn_task_create = ttk.Button(sched_frm, text="Создать/обновить задачу…", command=self.schedule_dialog)
        self.btn_task_create.pack(side="left", padx=4, pady=6)
        self.btn_task_del = ttk.Button(sched_frm, text="Удалить задачу", command=self.delete_task)
        self.btn_task_del.pack(side="left", padx=4, pady=6)
        self.btn_task_run = ttk.Button(sched_frm, text="Запустить задачу сейчас", command=self.run_task_now)
        self.btn_task_run.pack(side="left", padx=4, pady=6)
        self.lbl_task = ttk.Label(sched_frm, text="")
        self.lbl_task.pack(side="left", padx=10)
        self.refresh_task_label()

        # --- Постоянная синхронизация (наблюдатель) ---
        watch_frm = ttk.LabelFrame(root, text="Постоянная синхронизация (почти реальное время)")
        watch_frm.pack(fill="x", padx=10, pady=6)
        self.btn_watch_start = ttk.Button(watch_frm, text="▶ Запустить наблюдение",
                                          command=self.watch_start)
        self.btn_watch_start.pack(side="left", padx=4, pady=6)
        self.btn_watch_stop = ttk.Button(watch_frm, text="■ Остановить",
                                         command=self.watch_stop)
        self.btn_watch_stop.pack(side="left", padx=4, pady=6)
        self.btn_watch_autostart = ttk.Button(watch_frm, text="Автозапуск при входе",
                                              command=self.watch_toggle_autostart)
        self.btn_watch_autostart.pack(side="left", padx=4, pady=6)
        self.lbl_watch = ttk.Label(watch_frm, text="")
        self.lbl_watch.pack(side="left", padx=10)
        self.refresh_watch_label()

        # --- Нижние элементы: сначала прижимаем к низу, чтобы не обрезались ---
        # Порядок упаковки при side="bottom" инвертируется: первым упакованный
        # элемент оказывается самым нижним.
        logbar = ttk.Frame(root)
        logbar.pack(side="bottom", fill="x", padx=10, pady=(0, 10))
        ttk.Button(logbar, text="Открыть папку с логами", command=self.open_logs).pack(side="left")
        ttk.Button(logbar, text="Очистить журнал", command=self.clear_log).pack(side="left", padx=6)

        # --- Статус + прогресс-бар ---
        status_frm = ttk.Frame(root)
        status_frm.pack(side="bottom", fill="x", padx=10, pady=(0, 4))
        self.lbl_status = ttk.Label(status_frm, text="Готово", width=22, anchor="w")
        self.lbl_status.pack(side="left")
        self.pbar = ttk.Progressbar(status_frm, mode="determinate", maximum=100)
        self.pbar.pack(side="left", fill="x", expand=True, padx=6)
        self.lbl_pct = ttk.Label(status_frm, text="", width=30, anchor="e")
        self.lbl_pct.pack(side="left")

        # --- Текущая активность (перезаписываемая строка rclone) ---
        self.lbl_activity = ttk.Label(root, text="", anchor="w",
                                      foreground="#555555")
        self.lbl_activity.pack(side="bottom", fill="x", padx=10)

        # --- Лог (занимает всё оставшееся место) ---
        self.log = scrolledtext.ScrolledText(root, height=12, wrap="none",
                                             font=("Consolas", 9))
        self.log.pack(side="bottom", fill="both", expand=True, padx=10, pady=(0, 6))
        self.log.configure(state="disabled")

        ttk.Label(root, text="Журнал:").pack(side="bottom", anchor="w", padx=10)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.poll_queue)

    # ---------------- UI helpers ----------------
    def browse_source(self):
        d = filedialog.askdirectory(initialdir=self.var_source.get() or "D:\\")
        if d:
            self.var_source.set(d)

    def collect_cfg(self):
        cfg = dict(self.cfg)
        cfg["source"] = self.var_source.get().strip()
        cfg["dest"] = self.var_dest.get().strip()
        cfg["mode"] = self.var_mode.get()
        cfg["tpslimit"] = int(self.var_tps.get())
        cfg["exclude_desktop_ini"] = bool(self.var_ex_desktop.get())
        cfg["exclude_thumbs"] = bool(self.var_ex_thumbs.get())
        cfg["exclude_temp"] = bool(self.var_ex_temp.get())
        return cfg

    def save(self):
        self.cfg = self.collect_cfg()
        save_config(self.cfg)
        self.append_log("[настройки сохранены в %s]\n" % CONFIG_PATH)
        messagebox.showinfo("Сохранено", "Настройки сохранены:\n%s" % CONFIG_PATH)

    def append_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text)
        self.log.see("end")
        self.log.configure(state="disabled")

    def clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def open_logs(self):
        os.startfile(APP_DIR)

    # ---------------- Подключение / авторизация ----------------
    @staticmethod
    def remote_name(dest):
        """Из 'ydisk:' или 'ydisk:Backup' вернуть 'ydisk'."""
        return dest.split(":", 1)[0].strip() or "ydisk"

    def check_connection(self):
        remote = self.var_remote.get().strip().rstrip(":")
        self.lbl_conn.configure(text="проверка…")
        self.append_log("\n>>> rclone lsd %s:\n" % remote)

        def worker():
            try:
                r = subprocess.run([RCLONE, "lsd", remote + ":"],
                                   capture_output=True, text=True,
                                   encoding="utf-8", errors="replace",
                                   creationflags=subprocess.CREATE_NO_WINDOW)
                if r.returncode == 0:
                    self.q.put(("\n", "[подключение OK: %s: доступен]\n%s" % (remote, r.stdout)))
                else:
                    self.q.put(("\n", "[ОШИБКА подключения %s:]\n%s%s" % (remote, r.stdout, r.stderr)))
            except FileNotFoundError:
                self.q.put(("\n", "[ОШИБКА: rclone не найден в PATH]"))
            except Exception as e:
                self.q.put(("\n", "[ОШИБКА проверки подключения: %s]" % e))

        threading.Thread(target=worker, daemon=True).start()

    def authorize(self):
        remote = self.var_remote.get().strip().rstrip(":")
        if not remote:
            messagebox.showwarning("Remote", "Укажите имя remote (например, ydisk).")
            return
        if not messagebox.askyesno(
                "Авторизация",
                "Запустить настройку подключения '%s'?\n\n"
                "Откроется окно ввода. Для OAuth rclone откроет браузер — "
                "войдите в аккаунт Яндекса и подтвердите доступ.\n\n"
                "Продолжить?" % remote):
            return
        # Запускаем интерактивную настройку в отдельном окне консоли.
        cmd = "%s config reconnect %s:" % (RCLONE, remote)
        try:
            subprocess.Popen('start "rclone authorize %s" cmd /k "%s"' % (remote, cmd),
                             shell=True)
            self.append_log("\n[открыто окно авторизации rclone для '%s:']\n"
                            "После входа в браузере вернитесь сюда и нажмите "
                            "\"Проверить подключение\".\n" % remote)
        except Exception as e:
            messagebox.showerror("Ошибка", str(e))

    # ---------------- Запуск rclone ----------------
    def start(self, dry_run=False):
        if self.proc is not None:
            messagebox.showwarning("Уже выполняется",
                                   "Дождитесь завершения или нажмите Стоп.")
            return
        # Проверка на дубли на уровне системы (GUI / Планировщик / .bat)
        lock = SingleInstance()
        if not lock.acquired or rclone_running():
            lock.release()
            messagebox.showwarning(
                "Синхронизация уже идёт",
                "Другая синхронизация уже запущена (в этом окне, из Планировщика "
                "задач или из .bat-скрипта).\n\nДождитесь её завершения.")
            self.set_status("уже выполняется", indeterminate=False)
            return
        self.cfg = self.collect_cfg()
        save_config(self.cfg)
        cmd = build_command_for(self.cfg, dry_run=dry_run)
        self.append_log("\n>>> %s\n" % " ".join(cmd))
        self.set_running(True)
        self._lock = lock
        self._phase = None
        self.pbar["value"] = 0
        self.lbl_pct.configure(text="")
        self.lbl_activity.configure(text="")
        if dry_run:
            self.set_status("проверка…", indeterminate=True)
        else:
            self.set_status(direction_text(transfer_direction(self.cfg)),
                            indeterminate=True)
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW)
        except FileNotFoundError:
            self.append_log("ОШИБКА: rclone не найден в PATH.\n")
            self.set_running(False)
            self.proc = None
            lock.release()
            self._lock = None
            return
        t = threading.Thread(target=self._reader, args=(self.proc,), daemon=True)
        t.start()

    def _reader(self, proc):
        """Читаем поток rclone, различая разделители:
        \\n — обычная строка журнала, \\r — перезаписываемая строка прогресса.
        Отдаём кортеж (разделитель, текст)."""
        buf = ""
        try:
            while True:
                chunk = proc.stdout.read(1)
                if chunk == "":
                    break
                if chunk in ("\r", "\n"):
                    if buf:
                        self.q.put((chunk, buf))
                        buf = ""
                else:
                    buf += chunk
            if buf:
                self.q.put(("\n", buf))
        finally:
            proc.stdout.close()
            self.q.put(None)

    def poll_queue(self):
        try:
            while True:
                item = self.q.get_nowait()
                if item is None:
                    rc = self.proc.returncode if self.proc else -1
                    self.append_log("\n[завершено, код возврата: %s]\n" % rc)
                    self.proc = None
                    self.set_running(False)
                    if self._lock is not None:
                        self._lock.release()
                        self._lock = None
                else:
                    if isinstance(item, tuple):
                        sep, text = item
                    else:
                        sep, text = "\n", str(item)
                    # rclone может склеивать строки статистики без перевода строки —
                    # разделяем их перед обработкой.
                    for part in self._split_stat_lines(text):
                        self._handle_line(part, sep)
        except queue.Empty:
            pass
        except Exception as e:
            self.append_log("\n[ошибка обработки вывода: %s]\n" % e)
        self.root.after(100, self.poll_queue)

    STAT_PREFIXES = ("Transferred:", "Checks:", "Elapsed time:",
                     "Errors:", "Transferring:", "Checking:")

    @classmethod
    def _split_stat_lines(cls, text):
        import re
        pattern = r"(?=(?:" + "|".join(
            re.escape(p) for p in cls.STAT_PREFIXES) + r"))"
        parts = re.split(pattern, text)
        return [p for p in parts if p != ""]

    def _handle_line(self, text, sep):
        s = text.strip()
        if not s:
            return
        if self._is_progress(s):
            self._update_progress(s)
        elif s.startswith("Transferring:") or s.startswith("Checking:") or s.startswith("* "):
            # Строка текущей активности (перезаписываемая) — не засоряем журнал.
            self.lbl_activity.configure(text=s.lstrip("* ").strip())
        elif sep == "\r":
            self.lbl_activity.configure(text=s)
        else:
            self.append_log(text + "\n")
            if text.startswith("[подключение OK"):
                self.lbl_conn.configure(text="подключение OK")
            elif text.startswith("[ОШИБКА подключения") or text.startswith("[ОШИБКА: rclone"):
                self.lbl_conn.configure(text="ошибка подключения")

    @staticmethod
    def _is_progress(line):
        s = line.strip()
        return (s.startswith("Transferred:") or s.startswith("Checks:")
                or s.startswith("Elapsed time:") or s.startswith("Errors:"))

    def _update_progress(self, line):
        import re
        s = line.strip()

        # Фаза передачи: "Transferred:  1.234 GiB / 2.000 GiB, 62%, 5 MiB/s, ETA 10s"
        if s.startswith("Transferred:"):
            m = re.search(r"([\d.]+\s*\w?i?B)\s*/\s*([\d.]+\s*\w?i?B),\s*(\d+)%", s)
            if m:
                self._phase = "transfer"
                pct = int(m.group(3))
                self._set_bar(pct)
                eta = re.search(r"ETA\s+([\d.]+[smhd]|\-)", s)
                txt = "%s/%s  %d%%" % (m.group(1), m.group(2), pct)
                if eta and eta.group(1) != "-":
                    txt += "  ~%s" % eta.group(1)
                elif pct >= 100:
                    txt += "  готово"
                self.lbl_pct.configure(text=txt)
            return

        # Фаза проверки/сканирования: "Checks:  357 / 357, 100%, Listed 1173"
        if s.startswith("Checks:"):
            m = re.search(r"(\d+)\s*/\s*(\d+),\s*(\d+)%", s)
            if m:
                pct = int(m.group(3))
                self._set_bar(pct)
                if self._phase != "transfer":
                    self.lbl_pct.configure(
                        text="проверка %s/%s  %d%%" % (m.group(1), m.group(2), pct))
            return

    def _set_bar(self, pct):
        try:
            self.pbar.stop()
        except Exception:
            pass
        self.pbar.configure(mode="determinate")
        self.pbar["value"] = pct

    def set_status(self, text, indeterminate=False):
        self.lbl_status.configure(text=text)
        if indeterminate:
            self.pbar.configure(mode="indeterminate")
            self.pbar.start(80)
        else:
            try:
                self.pbar.stop()
            except Exception:
                pass
            self.pbar.configure(mode="determinate")

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            self.append_log("\n[остановлено пользователем]\n")

    def on_close(self):
        if self.proc is not None:
            if not messagebox.askyesno("Синхронизация идёт",
                    "Синхронизация ещё выполняется. Прервать и выйти?"):
                return
            try:
                self.proc.terminate()
            except Exception:
                pass
        if self._lock is not None:
            self._lock.release()
            self._lock = None
        self.root.destroy()

    def set_running(self, running):
        state = "disabled" if running else "normal"
        for b in (self.btn_save, self.btn_dry, self.btn_run, self.btn_task_create,
                  self.btn_task_del, self.btn_task_run, self.btn_check, self.btn_auth):
            b.configure(state=state)
        self.btn_stop.configure(state="normal" if running else "disabled")
        if not running:
            self.set_status("Готово", indeterminate=False)
            self.lbl_activity.configure(text="")

    # ---------------- Наблюдатель (постоянная синхронизация) ----------------
    WATCH_SCRIPT = os.path.join(APP_DIR, "ydsync_watch.py")

    def watch_running(self):
        try:
            r = subprocess.run([sys.executable, self.WATCH_SCRIPT, "--status"],
                               capture_output=True, text=True, timeout=10,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            return "RUNNING" in (r.stdout or "")
        except Exception:
            return False

    def refresh_watch_label(self):
        if self.watch_running():
            self.lbl_watch.configure(text="наблюдение активно")
            self.btn_watch_start.configure(state="disabled")
            self.btn_watch_stop.configure(state="normal")
        else:
            self.lbl_watch.configure(text="наблюдение остановлено")
            self.btn_watch_start.configure(state="normal")
            self.btn_watch_stop.configure(state="disabled")
        self._update_watch_autostart_label()

    def _watch_autostart_task(self):
        return "YDSyncWatch"

    def _watch_autostart_exists(self):
        r = subprocess.run(["schtasks", "/Query", "/TN", self._watch_autostart_task()],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=NO_WINDOW)
        return r.returncode == 0

    def _update_watch_autostart_label(self):
        if self._watch_autostart_exists():
            self.btn_watch_autostart.configure(text="Автозапуск: ВКЛ")
        else:
            self.btn_watch_autostart.configure(text="Автозапуск при входе")

    def watch_start(self):
        if self.var_mode.get() != "bisync":
            if not messagebox.askyesno(
                    "Включить двусторонний режим?",
                    "Для постоянной синхронизации нужен режим bisync "
                    "(двусторонний).\n\nПереключить режим на bisync и запустить?"):
                return
            self.var_mode.set("bisync")
            self.cfg = self.collect_cfg()
            save_config(self.cfg)
        if self.watch_running():
            messagebox.showinfo("Уже запущено", "Наблюдение уже активно.")
            return
        exe = pythonw_path()
        try:
            subprocess.Popen([exe, self.WATCH_SCRIPT],
                             creationflags=subprocess.CREATE_NO_WINDOW | 0x00000008,
                             cwd=APP_DIR)
            self.append_log("[наблюдение запущено — почти реальное время]\n")
            self.root.after(1500, self.refresh_watch_label)
        except Exception as e:
            messagebox.showerror("Ошибка", str(e))

    def watch_stop(self):
        # Останавливаем наблюдателя, снимая его мьютекс через taskkill по командной строке.
        killed = False
        try:
            r = subprocess.run(
                ["wmic", "process", "where",
                 "commandline like '%%ydsync_watch.py%%'", "get", "processid"],
                capture_output=True, text=True, encoding="cp866",
                creationflags=NO_WINDOW)
            for token in (r.stdout or "").split():
                if token.isdigit():
                    subprocess.run(["taskkill", "/PID", token, "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=NO_WINDOW)
                    killed = True
        except Exception:
            pass
        if killed:
            self.append_log("[наблюдение остановлено]\n")
        else:
            self.append_log("[наблюдение не найдено]\n")
        self.root.after(800, self.refresh_watch_label)

    def watch_toggle_autostart(self):
        task = self._watch_autostart_task()
        if self._watch_autostart_exists():
            subprocess.run(["schtasks", "/Delete", "/TN", task, "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=NO_WINDOW)
            self.append_log("[автозапуск наблюдения выключен]\n")
        else:
            exe = pythonw_path()
            tr = '"%s" "%s"' % (exe, self.WATCH_SCRIPT)
            r = subprocess.run(["schtasks", "/Create", "/TN", task, "/TR", tr,
                                "/SC", "ONLOGON", "/F"],
                               capture_output=True, text=True, encoding="cp866",
                               creationflags=NO_WINDOW)
            if r.returncode == 0:
                self.append_log("[автозапуск наблюдения включён]\n")
            else:
                messagebox.showerror("Ошибка",
                    "Не удалось создать задачу (нужны права администратора?):\n\n"
                    + (r.stdout or "") + (r.stderr or ""))
        self._update_watch_autostart_label()

    # ---------------- Планировщик задач ----------------
    def task_command(self):
        return '"%s" "%s" --run' % (pythonw_path(),
                                    os.path.join(APP_DIR, "ydsync_gui.py"))

    def refresh_task_label(self):
        if task_exists():
            self.lbl_task.configure(text="Задача '%s' зарегистрирована" % TASK_NAME)
        else:
            self.lbl_task.configure(text="Задача '%s' не создана" % TASK_NAME)

    def schedule_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Создание задачи в Планировщике")
        win.geometry("420x230")
        win.transient(self.root)
        win.grab_set()

        ttk.Label(win, text="Тип запуска:").pack(anchor="w", padx=12, pady=(12, 0))
        trig = tk.StringVar(value="onlogon")
        ttk.Radiobutton(win, text="При входе в систему", variable=trig, value="onlogon").pack(anchor="w", padx=24)
        ttk.Radiobutton(win, text="Ежедневно", variable=trig, value="daily").pack(anchor="w", padx=24)
        ttk.Radiobutton(win, text="Каждые N часов", variable=trig, value="hourly").pack(anchor="w", padx=24)

        row = ttk.Frame(win)
        row.pack(anchor="w", padx=24, pady=8)
        ttk.Label(row, text="Время (ЧЧ:ММ):").pack(side="left")
        var_time = tk.StringVar(value="12:00")
        ttk.Entry(row, textvariable=var_time, width=7).pack(side="left", padx=6)
        ttk.Label(row, text="или интервал (ч):").pack(side="left", padx=(12, 0))
        var_hours = tk.IntVar(value=6)
        ttk.Spinbox(row, from_=1, to=23, textvariable=var_hours, width=4).pack(side="left", padx=6)

        def create():
            exe = pythonw_path()
            script = os.path.join(APP_DIR, "ydsync_gui.py")
            tr = '"%s" "%s" --run' % (exe, script)
            cmd = ["schtasks", "/Create", "/TN", TASK_NAME, "/TR", tr, "/F"]
            t = trig.get()
            if t == "onlogon":
                cmd += ["/SC", "ONLOGON"]
            elif t == "daily":
                cmd += ["/SC", "DAILY", "/ST", var_time.get().strip()]
            else:
                cmd += ["/SC", "HOURLY", "/MO", str(int(var_hours.get()))]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True,
                                   encoding="cp866", creationflags=NO_WINDOW)
                if r.returncode == 0:
                    messagebox.showinfo("Готово", "Задача '%s' создана.\n\n%s" % (TASK_NAME, r.stdout.strip()))
                    win.destroy()
                else:
                    messagebox.showerror("Ошибка",
                        "Не удалось создать задачу.\n\n%s\n%s" % (r.stdout, r.stderr) +
                        "\n\nВозможно, требуются права администратора.")
            except Exception as e:
                messagebox.showerror("Ошибка", str(e))
            self.refresh_task_label()

        ttk.Button(win, text="Создать", command=create).pack(pady=12)

    def delete_task(self):
        if not task_exists():
            messagebox.showinfo("Нет задачи", "Задача '%s' не найдена." % TASK_NAME)
            return
        if not messagebox.askyesno("Удаление", "Удалить задачу '%s'?" % TASK_NAME):
            return
        r = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
                           capture_output=True, text=True, encoding="cp866",
                           creationflags=NO_WINDOW)
        if r.returncode == 0:
            messagebox.showinfo("Готово", "Задача удалена.")
        else:
            messagebox.showerror("Ошибка", r.stdout + r.stderr)
        self.refresh_task_label()

    def run_task_now(self):
        if not task_exists():
            messagebox.showinfo("Нет задачи", "Сначала создайте задачу.")
            return
        r = subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME],
                           capture_output=True, text=True, encoding="cp866",
                           creationflags=NO_WINDOW)
        if r.returncode == 0:
            self.append_log("\n[задача запущена вручную]\n")
        else:
            messagebox.showerror("Ошибка", r.stdout + r.stderr)


# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true", help="выполнить синхронизацию без GUI")
    parser.add_argument("--run-dry", action="store_true", help="выполнить предпросмотр без GUI")
    parser.add_argument("--print-cmd", action="store_true", help="вывести команду и выйти")
    args = parser.parse_args()

    if args.print_cmd:
        print(" ".join(build_command(load_config(), dry_run=args.run_dry)))
        return 0
    if args.run or args.run_dry:
        return run_headless(dry_run=args.run_dry)

    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
