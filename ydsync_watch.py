# -*- coding: utf-8 -*-
"""
ydsync_watch.py — фоновый наблюдатель за папкой (near real-time синхронизация).

Логика:
  1. Периодически сканирует локальную папку и вычисляет «отпечаток»
     (путь + размер + время изменения).
  2. Если отпечаток изменился — ждёт паузу «тишины» (debounce) и запускает
     двустороннюю синхронизацию rclone bisync.
  3. Дополнительно раз в N секунд запускает bisync, чтобы подтянуть
     изменения, сделанные в облаке (у Яндекса нет push-уведомлений).

Запуск:
  pythonw ydsync_watch.py            — запустить наблюдение
  pythonw ydsync_watch.py --once     — один прогон bisync и выход
  pythonw ydsync_watch.py --status   — показать, запущен ли наблюдатель

Настройки берутся из ydsync_config.json (общие с GUI).
"""

import argparse
import datetime
import json
import os
import subprocess
import sys
import time

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "ydsync_config.json")
RCLONE = "rclone"

# Имя мьютекса наблюдателя (отдельно от мьютекса синхронизации)
WATCH_MUTEX = "Global\\YDSync_watch_mutex"
SYNC_MUTEX = "Global\\YDSync_rclone_mutex"


DEFAULT_CONFIG = {
    "source": r"D:\YD\YandexDisk",
    "dest": "ydisk:",
    "tpslimit": 5,
    "exclude_desktop_ini": True,
    "exclude_thumbs": True,
    "exclude_temp": True,
    "log_sync": os.path.join(APP_DIR, "sync.log"),
    "bisync_conflict": "newer",
    "bisync_resync_mode": "newer",
    "bisync_max_delete": 100,
    "bisync_workdir": os.path.join(APP_DIR, "bisync_state"),
    "watch_debounce": 8,
    "watch_poll": 5,
    "watch_cloud_interval": 180,
    "watch_log": os.path.join(APP_DIR, "watch.log"),
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    return cfg


def log(msg, cfg=None):
    cfg = cfg or load_config()
    path = cfg.get("watch_log") or os.path.join(APP_DIR, "watch.log")
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "%s  %s\n" % (stamp, msg)
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    try:
        sys.stdout.write(line)
        sys.stdout.flush()
    except Exception:
        pass


# --------------------------------------------------------------------------
# Мьютекс
# --------------------------------------------------------------------------
def create_mutex(name):
    """Возвращает (handle, acquired). acquired=False, если уже занят."""
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL,
                                          wintypes.LPCWSTR]
        handle = kernel32.CreateMutexW(None, True, name)
        err = ctypes.get_last_error()
        if not handle:
            return None, True
        if err == 183:  # ERROR_ALREADY_EXISTS
            return handle, False
        return handle, True
    except Exception:
        return None, True


def release_mutex(handle):
    if not handle:
        return
    try:
        import ctypes
        ctypes.windll.kernel32.ReleaseMutex(handle)
        ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Отпечаток папки
# --------------------------------------------------------------------------
def is_excluded(name, cfg):
    if cfg.get("exclude_desktop_ini") and name == "desktop.ini":
        return True
    if cfg.get("exclude_thumbs") and name == "Thumbs.db":
        return True
    if cfg.get("exclude_temp") and name.startswith("~$"):
        return True
    return False


def scan_signature(source, cfg):
    """Быстрый «отпечаток» содержимого папки: список (отн.путь, размер, mtime)."""
    items = []
    for root, dirs, files in os.walk(source):
        dirs[:] = [d for d in dirs if not is_excluded(d, cfg)]
        for fn in files:
            if is_excluded(fn, cfg):
                continue
            full = os.path.join(root, fn)
            try:
                st = os.stat(full)
                if not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, source)
                items.append((rel, st.st_size, int(st.st_mtime)))
            except (OSError, ValueError):
                # пропускаем спец. файлы (напр. 'nul') и прочие нечитаемые пути
                continue
    items.sort()
    return items


# --------------------------------------------------------------------------
# Запуск bisync
# --------------------------------------------------------------------------
def build_bisync(cfg, resync=False):
    cmd = [RCLONE, "bisync", cfg["source"], cfg["dest"]]
    if resync:
        cmd.append("--resync")
        mode = cfg.get("bisync_resync_mode", "newer")
        if mode and mode != "none":
            cmd += ["--resync-mode", mode]
    cmd += ["--tpslimit", str(cfg.get("tpslimit", 5))]
    wd = cfg.get("bisync_workdir")
    if wd:
        cmd += ["--workdir", wd]
    cmd += ["--resilient", "--recover"]
    cmode = cfg.get("bisync_conflict", "newer")
    if cmode and cmode != "none":
        cmd += ["--conflict-resolve", cmode]
    md = int(cfg.get("bisync_max_delete", 100) or 0)
    if md > 0:
        cmd += ["--max-delete", str(md)]
    logf = cfg.get("log_sync")
    if logf:
        cmd += ["--log-file", logf]
    cmd += ["--log-level", "INFO"]
    if cfg.get("exclude_desktop_ini"):
        cmd += ["--exclude", "desktop.ini"]
    if cfg.get("exclude_thumbs"):
        cmd += ["--exclude", "Thumbs.db"]
    if cfg.get("exclude_temp"):
        cmd += ["--exclude", "~$*"]
    return cmd


def run_bisync(cfg, resync=False):
    """Запускает bisync под защитным мьютексом синхронизации."""
    handle, acquired = create_mutex(SYNC_MUTEX)
    if not acquired:
        log("bisync пропущен: другая синхронизация уже идёт", cfg)
        release_mutex(handle)
        return None
    cmd = build_bisync(cfg, resync=resync)
    log("запуск: %s" % " ".join(cmd), cfg)
    try:
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        log("bisync завершён, код %s" % proc.returncode, cfg)
        return proc.returncode
    except Exception as e:
        log("ОШИБКА bisync: %s" % e, cfg)
        return 1
    finally:
        release_mutex(handle)


# --------------------------------------------------------------------------
# Основной цикл
# --------------------------------------------------------------------------
def watch_loop(cfg):
    handle, acquired = create_mutex(WATCH_MUTEX)
    if not acquired:
        log("наблюдатель уже запущен — выходим", cfg)
        return 0

    source = cfg["source"]
    debounce = int(cfg.get("watch_debounce", 8))
    poll = int(cfg.get("watch_poll", 5))
    cloud_interval = int(cfg.get("watch_cloud_interval", 180))

    # Первый запуск: делаем resync, чтобы согласовать стороны.
    if not os.path.isdir(source):
        log("источник не найден: %s" % source, cfg)
        release_mutex(handle)
        return 1

    # Маркер первого resync храним внутри рабочей папки bisync (workdir),
    # чтобы он соответствовал текущей паре источник/назначение.
    wd = cfg.get("bisync_workdir") or os.path.join(APP_DIR, "bisync_state")
    state_file = os.path.join(wd, ".resync_done")
    os.makedirs(wd, exist_ok=True)
    if not os.path.exists(state_file):
        log("первый запуск — выполняю resync для согласования сторон", cfg)
        rc = run_bisync(cfg, resync=True)
        if rc == 0:
            try:
                with open(state_file, "w") as f:
                    f.write("ok")
            except Exception:
                pass

    log("наблюдение запущено (debounce=%ss, poll=%ss, cloud=%ss)"
        % (debounce, poll, cloud_interval), cfg)

    last_sig = scan_signature(source, cfg)
    pending_change = False
    last_change_time = 0.0
    last_cloud_check = time.time()

    try:
        while True:
            time.sleep(poll)
            sig = scan_signature(source, cfg)
            now = time.time()

            if sig != last_sig:
                last_sig = sig
                pending_change = True
                last_change_time = now
                log("обнаружены локальные изменения, ожидание тишины…", cfg)

            # Debounce: запуск после паузы тишины
            if pending_change and (now - last_change_time) >= debounce:
                log("тишина %ss — запускаю bisync" % debounce, cfg)
                run_bisync(cfg)
                # После синхронизации пересчитываем отпечаток
                last_sig = scan_signature(source, cfg)
                pending_change = False
                last_cloud_check = time.time()

            # Периодическая проверка облака
            elif not pending_change and (now - last_cloud_check) >= cloud_interval:
                log("плановая проверка облака", cfg)
                run_bisync(cfg)
                last_sig = scan_signature(source, cfg)
                last_cloud_check = time.time()
    except KeyboardInterrupt:
        log("наблюдатель остановлен (Ctrl+C)", cfg)
    finally:
        release_mutex(handle)
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true",
                        help="один прогон bisync и выход")
    parser.add_argument("--resync", action="store_true",
                        help="с --once: выполнить resync")
    parser.add_argument("--status", action="store_true",
                        help="проверить, запущен ли наблюдатель")
    args = parser.parse_args()

    cfg = load_config()

    if args.status:
        handle, acquired = create_mutex(WATCH_MUTEX)
        running = not acquired
        release_mutex(handle)
        print("RUNNING" if running else "STOPPED")
        return 0

    if args.once:
        return run_bisync(cfg, resync=args.resync) or 0

    return watch_loop(cfg)


if __name__ == "__main__":
    sys.exit(main())
