#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Zapret Launcher
================
Простая графическая "VPN-подобная" оболочка над Flowseal/zapret-discord-youtube.

Что делает:
  - показывает список доступных стратегий (general*.bat) как профили;
  - одной кнопкой запускает/останавливает winws2.exe (zapret 2.x) / winws.exe (1.x) с выбранным профилем;
  - проверяет GitHub Releases и одной кнопкой ставит обновление, сохраняя
    ваши пользовательские списки (list-general-user.txt и т.п.).
"""

import os
import re
import sys
import json
import time
import shutil
import zipfile
import tempfile
import threading
import subprocess
import urllib.request
import urllib.error

import tkinter as tk
from tkinter import ttk, messagebox, filedialog

# --------------------------------------------------------------------------
# Константы / конфигурация
# --------------------------------------------------------------------------

IS_WINDOWS = sys.platform.startswith("win")
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

APP_TITLE = "Zapret Launcher"
WINDOW_TITLE = "Zapret Launcher (by hhaty)"
GITHUB_REPO = "Flowseal/zapret-discord-youtube"
GITHUB_API_LATEST = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
USER_AGENT = "ZapretLauncher/1.0 (+https://github.com/{})".format(GITHUB_REPO)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# Когда программа собрана в exe (PyInstaller), __file__ указывает на временную
# папку распаковки (особенно в режиме --onefile) — там ничего нельзя надёжно
# хранить между запусками. В этом случае берём папку, где реально лежит .exe.
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = SCRIPT_DIR

CONFIG_PATH = os.path.join(APP_DIR, "launcher_config.json")

# В zapret-discord-youtube 2.0 ядро заменено на zapret2: процесс называется
# winws2.exe (раньше было winws.exe). Следим за обоими, чтобы лаунчер работал
# и со старыми, и с новыми сборками.
PROCESS_NAMES = ("winws2.exe", "winws.exe")
PROCESS_NAME = PROCESS_NAMES[0]  # для обратной совместимости
SERVICE_NAME = "zapret"


def find_icon_path(filename="icon.ico") -> str:
    """Ищет иконку: сначала во временной папке распаковки PyInstaller
    (--onefile кладёт туда всё, что было передано через --add-data),
    затем рядом с exe/скриптом."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, filename))
    candidates.append(os.path.join(APP_DIR, filename))
    candidates.append(os.path.join(SCRIPT_DIR, filename))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return ""


def apply_window_icon(window):
    """Ставит иконку окна максимально надёжным способом. iconbitmap() с .ico
    на Windows иногда не может прочитать современные иконки (например, если
    файл на самом деле PNG под видом .ico, либо содержит только сжатые PNG-
    кадры) — поэтому в первую очередь пробуем iconphoto() с обычным PNG,
    он поддерживается Tk нативно и работает надёжнее."""
    png_path = find_icon_path("icon.png")
    if png_path:
        try:
            img = tk.PhotoImage(file=png_path)
            window.iconphoto(True, img)
            window._icon_img_ref = img  # держим ссылку, иначе Tk может её "забыть"
            return
        except Exception:
            pass
    ico_path = find_icon_path("icon.ico")
    if ico_path and IS_WINDOWS:
        try:
            window.iconbitmap(ico_path)
        except Exception:
            pass


def hide_file_windows(path: str):
    """Ставит атрибут "Скрытый" файлу в Windows (например, конфигу),
    чтобы он не мозолил глаза в проводнике."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        FILE_ATTRIBUTE_HIDDEN = 0x02
        ctypes.windll.kernel32.SetFileAttributesW(str(path), FILE_ATTRIBUTE_HIDDEN)
    except Exception:
        pass

# Цветовая схема (тёмная, в стиле VPN-клиентов)
BG = "#111319"
PANEL = "#191c24"
PANEL_ALT = "#1f2330"
BORDER = "#2a2e3b"
ACCENT = "#6c5ce7"
ACCENT_HOVER = "#8072ee"
TEXT = "#eceefb"
SUBTEXT = "#8b8fa6"
GREEN = "#33d17a"
RED = "#ef5757"
YELLOW = "#f2c94c"

KNOWN_TAGS = {
    "general.bat": ("Стандартный", "Рекомендуется для старта"),
    "general (ALT).bat": ("ALT", "Альтернативная стратегия"),
    "general (EXP).bat": ("EXP", "Экспериментальная стратегия"),
    "general (FAKE TLS AUTO).bat": ("FAKE TLS AUTO", "Автоподбор fake TLS"),
    "general (SIMPLE FAKE).bat": ("SIMPLE FAKE", "Упрощённый fake-режим"),
}


# --------------------------------------------------------------------------
# Вспомогательные функции: права администратора
# --------------------------------------------------------------------------

def is_admin() -> bool:
    if not IS_WINDOWS:
        return True
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin():
    """Перезапускает программу с правами администратора без мелькания
    консольного окна cmd."""
    import ctypes

    SW_HIDE = 0
    exe = sys.executable
    frozen = getattr(sys, "frozen", False)

    if frozen:
        # exe уже сам является программой — параметры это только argv[1:]
        args = sys.argv[1:]
    else:
        # Если скрипт запущен через консольный python.exe — переключаемся на
        # pythonw.exe (та же папка), у него нет консоли вообще, поэтому при
        # перезапуске с UAC не будет мелькать чёрное окно.
        if IS_WINDOWS and os.path.basename(exe).lower() == "python.exe":
            candidate = os.path.join(os.path.dirname(exe), "pythonw.exe")
            if os.path.isfile(candidate):
                exe = candidate
        # ShellExecuteW: exe — это "file", поэтому путь к самому скрипту нужно
        # передать первым параметром, а не argv[0] (который и так этот путь).
        args = [os.path.abspath(__file__)] + sys.argv[1:]

    params = " ".join('"{}"'.format(a) for a in args)

    try:
        ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, APP_DIR, SW_HIDE)
    except Exception:
        pass
    sys.exit(0)


# --------------------------------------------------------------------------
# Конфиг
# --------------------------------------------------------------------------

def load_config() -> dict:
    if os.path.isfile(CONFIG_PATH):
        hide_file_windows(CONFIG_PATH)  # на случай, если файл остался с прошлой версии
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_config(cfg: dict):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        hide_file_windows(CONFIG_PATH)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Поиск папки zapret и профилей
# --------------------------------------------------------------------------

# Имя подпапки внутри exe, куда при сборке кладутся файлы zapret через
# PyInstaller --add-data "zapret-discord-youtube-X.X.X;zapret_data"
BUNDLED_DIR_NAME = "zapret_data"


def looks_like_zapret_dir(path: str) -> bool:
    return bool(path) and os.path.isfile(os.path.join(path, "service.bat")) \
        and os.path.isdir(os.path.join(path, "bin"))


def autodetect_zapret_dir() -> str:
    """Ищем папку zapret-discord-youtube* рядом с программой (для случая,
    когда пользователь сам распаковал zapret рядом со скриптом/exe)."""
    if not os.path.isdir(APP_DIR):
        return ""
    for name in os.listdir(APP_DIR):
        full = os.path.join(APP_DIR, name)
        if os.path.isdir(full) and looks_like_zapret_dir(full):
            return full
    return ""


def get_persistent_data_dir() -> str:
    """Постоянное место для файлов zapret, не зависящее от того, куда положен
    exe, и не удаляемое между запусками (важно для сборки --onefile, которая
    распаковывает себя во временную папку при каждом запуске)."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.path.expanduser("~")
    return os.path.join(base, "ZapretLauncher")


def get_bundled_zapret_source() -> str:
    """Путь к файлам zapret, вшитым внутрь exe при сборке (см. BUNDLED_DIR_NAME).
    Для --onefile PyInstaller распаковывает их во временную sys._MEIPASS,
    для --onedir/обычного .py — они лежат прямо рядом с программой."""
    base = getattr(sys, "_MEIPASS", None) or APP_DIR
    candidate = os.path.join(base, BUNDLED_DIR_NAME)
    return candidate if looks_like_zapret_dir(candidate) else ""


def resolve_zapret_dir(cfg: dict) -> str:
    """Определяет, какую папку zapret использовать, в порядке приоритета:
    1) сохранённая в настройках (если она всё ещё на месте);
    2) папка рядом с программой, разложенная пользователем вручную;
    3) уже распакованная ранее постоянная копия (%LOCALAPPDATA%\\ZapretLauncher);
    4) первый запуск: копируем данные, вшитые внутрь exe, в постоянную папку.
    Если ничего не найдено — возвращает пустую строку (юзер увидит кнопку
    «Скачать zapret автоматически»)."""
    saved = cfg.get("zapret_dir")
    if looks_like_zapret_dir(saved):
        return saved

    auto = autodetect_zapret_dir()
    if auto:
        return auto

    persistent_dir = os.path.join(get_persistent_data_dir(), "zapret")
    if looks_like_zapret_dir(persistent_dir):
        return persistent_dir

    bundled = get_bundled_zapret_source()
    if bundled:
        os.makedirs(persistent_dir, exist_ok=True)
        merge_copy_tree(bundled, persistent_dir)
        if looks_like_zapret_dir(persistent_dir):
            return persistent_dir

    return ""


def read_local_version(zapret_dir: str) -> str:
    service_bat = os.path.join(zapret_dir, "service.bat")
    if not os.path.isfile(service_bat):
        return "?"
    try:
        with open(service_bat, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        m = re.search(r'LOCAL_VERSION=["\']?([\d.]+)', content)
        if m:
            return m.group(1)
    except Exception:
        pass
    # запасной вариант: файл версии из папки .service (есть в репозитории)
    try:
        vf = os.path.join(zapret_dir, ".service", "version.txt")
        if os.path.isfile(vf):
            with open(vf, "r", encoding="utf-8", errors="ignore") as f:
                v = f.read().strip().lstrip("vV")
            if re.fullmatch(r"[\w.\-]+", v or ""):
                return v
    except Exception:
        pass
    return "?"


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def _guess_hint(label: str) -> str:
    """Человекочитаемая подсказка для стратегий, которых нет в KNOWN_TAGS
    (в 2.0 их стало больше: ALT2, FAKE TLS AUTO ALT3, SIMPLE FAKE ALT2 и т.д.)."""
    up = label.upper()
    if up.startswith("FAKE TLS AUTO"):
        return "Автоподбор fake TLS, вариант"
    if up.startswith("SIMPLE FAKE"):
        return "Упрощённый fake-режим, вариант"
    if up.startswith("ALT"):
        return "Альтернативная стратегия"
    if up.startswith("EXP"):
        return "Экспериментальная стратегия"
    return "Стратегия"


def list_profiles(zapret_dir: str):
    """Возвращает список профилей: [{file, path, label, hint}], отсортированный."""
    if not zapret_dir or not os.path.isdir(zapret_dir):
        return []
    profiles = []
    for name in os.listdir(zapret_dir):
        if not name.lower().endswith(".bat"):
            continue
        if not name.lower().startswith("general"):
            continue
        full = os.path.join(zapret_dir, name)
        if not os.path.isfile(full):
            continue
        if name in KNOWN_TAGS:
            label, hint = KNOWN_TAGS[name]
        else:
            m = re.search(r"\((.*?)\)", name)
            label = m.group(1) if m else "Стандартный"
            hint = _guess_hint(label)
        profiles.append({"file": name, "path": full, "label": label, "hint": hint})

    def sort_key(p):
        # general.bat всегда первым, дальше по алфавиту/номеру внутри скобок
        if p["file"] == "general.bat":
            return (0, "")
        return (1, natural_key(p["label"]))

    profiles.sort(key=sort_key)
    return profiles


# --------------------------------------------------------------------------
# Управление процессом winws.exe
# --------------------------------------------------------------------------

def start_profile(bat_path: str) -> bool:
    if not IS_WINDOWS:
        raise RuntimeError("Запуск winws2.exe возможен только в Windows.")
    try:
        subprocess.Popen(
            ["cmd.exe", "/c", bat_path],
            cwd=os.path.dirname(bat_path),
            creationflags=CREATE_NO_WINDOW,
        )
        return True
    except Exception as e:
        raise RuntimeError(f"Не удалось запустить: {e}")


def _get_pids_by_name(proc_name: str):
    """Возвращает список PID процессов с данным именем."""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {proc_name}", "/FO", "CSV", "/NH"],
            creationflags=CREATE_NO_WINDOW, capture_output=True, text=True,
        )
        pids = []
        for line in out.stdout.strip().splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[0].lower() == proc_name.lower():
                try:
                    pids.append(int(parts[1]))
                except ValueError:
                    pass
        return pids
    except Exception:
        return []


def hide_console_windows_for_pid(pid: int):
    """Прячет (не сворачивает, а именно скрывает) все окна, принадлежащие
    процессу pid. Нужно, потому что profile-скрипты запускают winws.exe
    через встроенную команду `start /min`, которая сама создаёт для него
    отдельное окно консоли (и значок в панели задач) в обход наших флагов
    подавления окна у обёрточного cmd.exe."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        SW_HIDE = 0
        found = []

        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            wnd_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wnd_pid))
            if wnd_pid.value == pid:
                found.append(hwnd)
            return True

        user32.EnumWindows(EnumWindowsProc(callback), 0)
        for hwnd in found:
            user32.ShowWindow(hwnd, SW_HIDE)
    except Exception:
        pass


def hide_process_console_windows(proc_names=PROCESS_NAMES, attempts: int = 12, delay: float = 0.3):
    """В отдельном потоке несколько раз пытается найти и скрыть окно
    консоли процесса (winws2.exe / winws.exe) — окно может появиться не сразу
    после запуска, поэтому проверяем с небольшими паузами."""
    if isinstance(proc_names, str):
        proc_names = (proc_names,)

    def worker():
        for _ in range(attempts):
            for name in proc_names:
                for pid in _get_pids_by_name(name):
                    hide_console_windows_for_pid(pid)
            time.sleep(delay)
    threading.Thread(target=worker, daemon=True).start()


def stop_all() -> bool:
    if not IS_WINDOWS:
        return True
    try:
        for name in PROCESS_NAMES:
            subprocess.run(
                ["taskkill", "/F", "/IM", name],
                creationflags=CREATE_NO_WINDOW,
                capture_output=True,
            )
        return True
    except Exception:
        return False


def resolve_service_bat(zapret_dir: str) -> str:
    if not IS_WINDOWS:
        raise RuntimeError("service.bat запускается только в Windows.")
    if not zapret_dir:
        raise RuntimeError("Сначала укажите папку zapret.")
    service_bat = os.path.join(zapret_dir, "service.bat")
    if not os.path.isfile(service_bat):
        raise RuntimeError("Файл service.bat не найден в выбранной папке zapret.")
    return service_bat


def is_running() -> bool:
    """Запущен ли обход (winws2.exe из zapret 2.x или winws.exe из 1.x)."""
    if not IS_WINDOWS:
        return False
    return any(_get_pids_by_name(name) for name in PROCESS_NAMES)


def is_service_running() -> bool:
    """Установлена ли и запущена ли служба «zapret» (через service.bat ->
    Install Service). Если да, standalone-профили из general*.bat не
    запускаются — service.bat пишет, что служба уже работает."""
    if not IS_WINDOWS:
        return False
    try:
        out = subprocess.run(
            ["sc", "query", SERVICE_NAME],
            creationflags=CREATE_NO_WINDOW, capture_output=True, text=True,
        )
        return "RUNNING" in out.stdout.upper()
    except Exception:
        return False


def wait_for_process(timeout: float = 10.0, interval: float = 0.4) -> bool:
    """Ждёт появления winws2.exe/winws.exe. zapret2 стартует дольше (грузит
    lua-скрипты), поэтому фиксированной паузы в 1.2 с уже недостаточно."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_running():
            return True
        time.sleep(interval)
    return is_running()


# --------------------------------------------------------------------------
# Обновления с GitHub
# --------------------------------------------------------------------------

def fetch_latest_release_info():
    """Возвращает (version, zip_url, release_name) или бросает исключение."""
    req = urllib.request.Request(GITHUB_API_LATEST, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    tag = data.get("tag_name", "").lstrip("vV")
    zip_url = None
    for asset in data.get("assets", []):
        name = asset.get("name", "")
        if name.lower().endswith(".zip"):
            zip_url = asset.get("browser_download_url")
            break
    if not zip_url:
        # запасной вариант — архив исходников релиза
        zip_url = data.get("zipball_url")
    return tag, zip_url, data.get("name", tag)


def download_file(url: str, dest_path: str, progress_cb=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length", 0) or 0)
        downloaded = 0
        chunk = 1024 * 64
        with open(dest_path, "wb") as out:
            while True:
                buf = resp.read(chunk)
                if not buf:
                    break
                out.write(buf)
                downloaded += len(buf)
                # Всегда сообщаем прогресс, даже если сервер не прислал
                # Content-Length (тогда total будет 0, и колбэк переключит
                # индикатор в "неопределённый" режим вместо процентов).
                if progress_cb:
                    progress_cb(downloaded, total)


def merge_copy_tree(src: str, dst: str):
    """Копирует src -> dst, перезаписывая совпадающие файлы, но НЕ удаляя
    существующие в dst файлы, которых нет в src (чтобы сохранить пользовательские
    списки/настройки)."""
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        target_root = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(target_root, exist_ok=True)
        for fname in files:
            shutil.copy2(os.path.join(root, fname), os.path.join(target_root, fname))


def find_release_root(extracted_dir: str) -> str:
    """Внутри архива обычно один корневой каталог zapret-discord-youtube-X.Y.Z/."""
    entries = [e for e in os.listdir(extracted_dir) if not e.startswith("__MACOSX")]
    if len(entries) == 1 and os.path.isdir(os.path.join(extracted_dir, entries[0])):
        return os.path.join(extracted_dir, entries[0])
    return extracted_dir


def archive_obsolete_strategies(release_root: str, zapret_dir: str):
    """merge_copy_tree ничего не удаляет, поэтому после перехода 1.x -> 2.0
    в папке оставались старые general*.bat (ALT4, ALT11, ALT13 и т.д.), которых
    в новом релизе уже нет и которые рассчитаны на старый winws.exe. Они
    засоряли список профилей и не работали. Переносим такие файлы в подпапку
    _old_strategies (а не удаляем — вдруг это ваши собственные стратегии)."""
    try:
        new_names = {n for n in os.listdir(release_root)
                     if n.lower().startswith("general") and n.lower().endswith(".bat")}
        if not new_names or not os.path.isdir(zapret_dir):
            return
        backup = os.path.join(zapret_dir, "_old_strategies")
        for name in os.listdir(zapret_dir):
            low = name.lower()
            if not (low.startswith("general") and low.endswith(".bat")):
                continue
            if name in new_names:
                continue
            src = os.path.join(zapret_dir, name)
            if not os.path.isfile(src):
                continue
            os.makedirs(backup, exist_ok=True)
            dst = os.path.join(backup, name)
            if os.path.exists(dst):
                os.remove(dst)
            shutil.move(src, dst)
    except Exception:
        pass


def perform_update(zip_url: str, zapret_dir: str, progress_cb=None, stage_cb=None):
    with tempfile.TemporaryDirectory() as tmp:
        zip_path = os.path.join(tmp, "update.zip")
        download_file(zip_url, zip_path, progress_cb)
        if stage_cb:
            stage_cb("extract")
        extract_dir = os.path.join(tmp, "extracted")
        os.makedirs(extract_dir, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)
        release_root = find_release_root(extract_dir)
        os.makedirs(zapret_dir, exist_ok=True)
        if stage_cb:
            stage_cb("install")
        archive_obsolete_strategies(release_root, zapret_dir)
        merge_copy_tree(release_root, zapret_dir)


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class RoundButton(tk.Canvas):
    """Круглая кнопка старт/стоп, как в VPN-клиентах."""

    def __init__(self, master, size=176, command=None, **kwargs):
        super().__init__(master, width=size, height=size, bg=PANEL,
                          highlightthickness=0, **kwargs)
        self.size = size
        self.command = command
        self.state = "stopped"  # stopped | running | busy
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", lambda e: self.config(cursor="hand2"))
        self.draw()

    def _on_click(self, _event=None):
        if self.state == "busy":
            return
        if self.command:
            self.command()

    def set_state(self, state: str):
        self.state = state
        self.draw()

    def draw(self):
        self.delete("all")
        s = self.size
        pad = 6
        if self.state == "running":
            ring = GREEN
            fill = "#173824"
            glyph = "II"
        elif self.state == "busy":
            ring = YELLOW
            fill = "#3a3320"
            glyph = "…"
        else:
            ring = BORDER
            fill = PANEL_ALT
            glyph = "\u23FB"  # power symbol

        self.create_oval(pad, pad, s - pad, s - pad, outline=ring, width=4, fill=fill)
        self.create_oval(pad + 22, pad + 22, s - pad - 22, s - pad - 22,
                          outline=ring, width=2)
        color = GREEN if self.state == "running" else (YELLOW if self.state == "busy" else SUBTEXT)
        self.create_text(s / 2, s / 2, text=glyph, fill=color, font=("Segoe UI", 26, "bold"))


class ServiceConsole(tk.Toplevel):
    """Встроенная консоль для service.bat.

    service.bat — это интерактивное консольное меню (нужно вводить цифры
    пунктов с клавиатуры), поэтому полностью спрятать его нельзя — но можно
    не открывать отдельное окно cmd.exe, а показать его вывод и принимать
    ввод прямо внутри окна программы, как это делают полноценные приложения."""

    def __init__(self, master, service_bat: str, zapret_dir: str):
        super().__init__(master)
        self.title("Меню обслуживания — service.bat")
        self.configure(bg=PANEL)
        self.geometry("760x520")
        self.minsize(560, 380)
        self.transient(master)
        apply_window_icon(self)

        self.text = tk.Text(self, bg="#0c0e13", fg=TEXT, insertbackground=TEXT,
                             font=("Consolas", 10), wrap="word", relief="flat")
        self.text.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        self.text.configure(state="disabled")

        hint = tk.Label(self, text="Введите номер пункта меню и нажмите Enter или «Отправить».",
                         bg=PANEL, fg=SUBTEXT, font=("Segoe UI", 8))
        hint.pack(fill="x", padx=12)

        entry_frame = tk.Frame(self, bg=PANEL)
        entry_frame.pack(fill="x", padx=12, pady=(4, 12))
        self.input_var = tk.StringVar()
        entry = tk.Entry(entry_frame, textvariable=self.input_var, bg=PANEL_ALT, fg=TEXT,
                          insertbackground=TEXT, relief="flat", font=("Consolas", 10))
        entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))
        entry.bind("<Return>", self._send_input)
        entry.focus_set()
        send_btn = tk.Button(entry_frame, text="Отправить", command=self._send_input,
                              bd=0, bg=ACCENT, fg="#fff", activebackground=ACCENT_HOVER,
                              activeforeground="#fff", font=("Segoe UI", 9, "bold"),
                              padx=14, cursor="hand2")
        send_btn.pack(side="right")

        self.proc = None
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._start_process(service_bat, zapret_dir)

    def _start_process(self, service_bat, zapret_dir):
        try:
            # service.bat сам себя переоткрывает в НОВОМ отдельном окне с
            # правами администратора через "powershell Start-Process -Verb
            # RunAs", если не увидит первым аргументом буквально "admin" —
            # именно так он определяет, что уже элевирован. Наше приложение
            # и так требует прав администратора (--uac-admin), поэтому сразу
            # передаём "admin", чтобы service.bat не открывал второе окно.
            self.proc = subprocess.Popen(
                ["cmd.exe", "/c", service_bat, "admin"],
                cwd=zapret_dir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
                text=True,
                encoding="cp866",
                errors="replace",
                bufsize=1,
            )
        except Exception as e:
            self._append(f"[Не удалось запустить service.bat: {e}]\n")
            return
        threading.Thread(target=self._read_output, daemon=True).start()

    def _read_output(self):
        try:
            if self.proc and self.proc.stdout:
                for line in iter(self.proc.stdout.readline, ""):
                    self.after(0, lambda l=line: self._append(l))
                self.proc.stdout.close()
        except Exception:
            pass
        self.after(0, lambda: self._append("\n[Процесс завершён. Можно закрыть окно.]\n"))

    def _append(self, s):
        if not self.text.winfo_exists():
            return
        self.text.configure(state="normal")
        self.text.insert("end", s)
        self.text.see("end")
        self.text.configure(state="disabled")

    def _send_input(self, _event=None):
        val = self.input_var.get()
        self.input_var.set("")
        self._append(f"> {val}\n")
        try:
            if self.proc and self.proc.stdin and self.proc.poll() is None:
                self.proc.stdin.write(val + "\n")
                self.proc.stdin.flush()
        except Exception:
            pass

    def _on_close(self):
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
        except Exception:
            pass
        self.destroy()


class ZapretLauncherApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(WINDOW_TITLE)
        self.geometry("900x620")
        self.minsize(860, 600)
        self.configure(bg=BG)
        apply_window_icon(self)

        self.cfg = load_config()
        self.zapret_dir = resolve_zapret_dir(self.cfg)
        if self.zapret_dir:
            self.cfg["zapret_dir"] = self.zapret_dir
            save_config(self.cfg)
        self.profiles = []
        self.selected_profile = None
        self.connected_since = None
        self.timer_job = None
        self.poll_job = None
        self.latest_version_info = None  # (version, zip_url, name)

        self._build_ui()
        self._refresh_profiles()
        self._sync_running_state(initial=True)
        self._schedule_poll()

        # На некоторых экранах/масштабах контент оказывался чуть выше, чем
        # заданный по умолчанию размер окна, и низ панели обрезался, пока
        # пользователь не растягивал окно вручную. Подгоняем размер под
        # реально нужный содержимому, с запасом.
        self.update_idletasks()
        req_w = max(900, self.winfo_reqwidth() + 24)
        req_h = max(620, self.winfo_reqheight() + 24)
        self.geometry(f"{req_w}x{req_h}")
        self.minsize(req_w, req_h)

        if not self.zapret_dir:
            # Ни сохранённой папки, ни вшитых данных не нашлось (например,
            # это .py-сборка без --add-data) — сразу предложим скачать.
            self.after(400, self._on_download_fresh)
        else:
            # проверяем обновления в фоне при старте
            threading.Thread(target=self._check_updates_bg, daemon=True).start()

    # ---------------------------------------------------------- UI построение

    def _build_ui(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Treeview", background=PANEL_ALT, fieldbackground=PANEL_ALT,
                         foreground=TEXT, borderwidth=0, rowheight=46, font=("Segoe UI", 10))
        style.configure("Treeview.Heading", background=PANEL, foreground=SUBTEXT,
                         borderwidth=0, font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", ACCENT)], foreground=[("selected", "#ffffff")])
        style.layout("Treeview", [('Treeview.treearea', {'sticky': 'nswe'})])

        # ----- update banner (скрыт по умолчанию) -----
        self.update_banner = tk.Frame(self, bg=YELLOW)
        self.update_banner_label = tk.Label(self.update_banner, text="", bg=YELLOW,
                                             fg="#1a1a1a", font=("Segoe UI", 10, "bold"))
        self.update_banner_label.pack(side="left", padx=14, pady=8)
        self.update_banner_btn = tk.Button(self.update_banner, text="Установить обновление",
                                            command=self._on_install_update, bd=0,
                                            bg="#1a1a1a", fg=YELLOW, activebackground="#000000",
                                            activeforeground=YELLOW, font=("Segoe UI", 9, "bold"),
                                            padx=12, pady=4, cursor="hand2")
        self.update_banner_btn.pack(side="right", padx=14, pady=6)
        # не .pack() — покажем при наличии обновления

        # ----- main body -----
        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=16)
        self._body_frame = body
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=2)
        body.rowconfigure(0, weight=1)

        # ------- левая панель: профили -------
        left = tk.Frame(body, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left.rowconfigure(2, weight=1)
        left.columnconfigure(0, weight=1)

        tk.Label(left, text="Профили", bg=PANEL, fg=TEXT,
                 font=("Segoe UI", 13, "bold")).grid(row=0, column=0, sticky="w", padx=16, pady=(16, 6))

        search_frame = tk.Frame(left, bg=PANEL_ALT, highlightbackground=BORDER, highlightthickness=1)
        search_frame.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 10))
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *a: self._refresh_profiles())
        search_entry = tk.Entry(search_frame, textvariable=self.search_var, bg=PANEL_ALT, fg=TEXT,
                                 insertbackground=TEXT, relief="flat", font=("Segoe UI", 10))
        search_entry.pack(fill="x", padx=10, pady=8)

        tree_frame = tk.Frame(left, bg=PANEL)
        tree_frame.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 16))
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(tree_frame, columns=("hint",), show="tree", selectmode="browse")
        self.tree.column("#0", width=220, anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_profile_selected)

        # ------- правая панель: управление -------
        right = tk.Frame(body, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)

        tk.Label(right, text="", bg=PANEL).grid(row=0, column=0, pady=6)

        self.round_btn = RoundButton(right, size=176, command=self._on_toggle)
        self.round_btn.grid(row=1, column=0, pady=(20, 14))

        self.status_label = tk.Label(right, text="ОТКЛЮЧЕНО", bg=PANEL, fg=SUBTEXT,
                                      font=("Segoe UI", 15, "bold"))
        self.status_label.grid(row=2, column=0)

        self.timer_label = tk.Label(right, text="00:00:00", bg=PANEL, fg=SUBTEXT,
                                     font=("Consolas", 11))
        self.timer_label.grid(row=3, column=0, pady=(2, 18))

        profile_box = tk.Frame(right, bg=PANEL_ALT, highlightbackground=BORDER, highlightthickness=1)
        profile_box.grid(row=4, column=0, sticky="ew", padx=24, pady=(0, 10))
        tk.Label(profile_box, text="ПРОФИЛЬ", bg=PANEL_ALT, fg=SUBTEXT,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=12, pady=(8, 0))
        self.profile_name_label = tk.Label(profile_box, text="— не выбран —", bg=PANEL_ALT, fg=TEXT,
                                            font=("Segoe UI", 11, "bold"))
        self.profile_name_label.pack(anchor="w", padx=12, pady=(0, 10))

        # заполнитель, чтобы низ панели прижался к низу
        right.rowconfigure(5, weight=1)

        footer = tk.Frame(right, bg=PANEL)
        footer.grid(row=6, column=0, sticky="ew", padx=16, pady=14)
        footer.columnconfigure(0, weight=1)

        self.version_label = tk.Label(footer, text="Версия: —", bg=PANEL, fg=SUBTEXT,
                                       font=("Segoe UI", 9))
        self.version_label.grid(row=0, column=0, sticky="w")

        check_btn = tk.Button(footer, text="Проверить обновления", command=self._on_check_updates_click,
                               bd=0, bg=PANEL_ALT, fg=TEXT, activebackground=ACCENT,
                               activeforeground="#fff", font=("Segoe UI", 9), padx=10, pady=6,
                               cursor="hand2")
        check_btn.grid(row=1, column=0, sticky="w", pady=(8, 0))

        service_btn = tk.Button(footer, text="Меню обслуживания (service.bat)",
                                 command=self._on_open_service_menu,
                                 bd=0, bg=PANEL_ALT, fg=TEXT, activebackground=ACCENT,
                                 activeforeground="#fff", font=("Segoe UI", 9), padx=10, pady=6,
                                 cursor="hand2")
        service_btn.grid(row=2, column=0, sticky="w", pady=(6, 0))
        tk.Label(footer, text="Установка автозапуска, обновление hosts, диагностика",
                 bg=PANEL, fg=SUBTEXT, font=("Segoe UI", 8)).grid(row=3, column=0, sticky="w", pady=(2, 0))

        reinstall_btn = tk.Button(footer, text="Скачать/переустановить zapret",
                                   command=self._on_download_fresh,
                                   bd=0, bg=PANEL_ALT, fg=TEXT, activebackground=ACCENT,
                                   activeforeground="#fff", font=("Segoe UI", 9), padx=10, pady=6,
                                   cursor="hand2")
        reinstall_btn.grid(row=4, column=0, sticky="w", pady=(6, 0))

        # ----- нижний статус-бар -----
        statusbar = tk.Frame(self, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        statusbar.pack(fill="x", side="bottom")
        self.dir_label = tk.Label(statusbar, text="", bg=PANEL, fg=SUBTEXT,
                                   font=("Segoe UI", 8), anchor="w")
        self.dir_label.pack(side="left", padx=12, pady=6)
        change_dir_btn = tk.Button(statusbar, text="Изменить папку zapret…", command=self._on_change_dir,
                                    bd=0, bg=PANEL, fg=SUBTEXT, activebackground=PANEL_ALT,
                                    activeforeground=TEXT, font=("Segoe UI", 8), cursor="hand2")
        change_dir_btn.pack(side="right", padx=12, pady=4)

        if not is_admin():
            admin_btn = tk.Button(statusbar, text="⚠ Перезапустить от имени администратора",
                                   command=relaunch_as_admin, bd=0, bg=PANEL, fg=RED,
                                   activebackground=PANEL_ALT, activeforeground=RED,
                                   font=("Segoe UI", 8, "bold"), cursor="hand2")
            admin_btn.pack(side="right", padx=12, pady=4)

        self._update_dir_label()

    # ---------------------------------------------------------- профили

    def _update_dir_label(self):
        if self.zapret_dir:
            self.dir_label.config(text=f"Папка zapret: {self.zapret_dir}")
        else:
            self.dir_label.config(text="Папка zapret не найдена — укажите вручную")

    def _refresh_profiles(self):
        self.profiles = list_profiles(self.zapret_dir) if self.zapret_dir else []
        query = self.search_var.get().strip().lower()
        self.tree.delete(*self.tree.get_children())
        for p in self.profiles:
            if query and query not in p["label"].lower() and query not in p["hint"].lower():
                continue
            icon = "\u2B50" if p["file"] == "general.bat" else "\u25C9"
            text = f"{icon}  {p['label']}"
            self.tree.insert("", "end", iid=p["path"], text=text, values=(p["hint"],))

        self.version_label.config(text=f"Версия: {read_local_version(self.zapret_dir) if self.zapret_dir else '—'}")

        if not self.profiles:
            self.profile_name_label.config(text="— профили не найдены —")

        # восстановить выбор, если возможно
        if self.selected_profile:
            match = next((p for p in self.profiles if p["path"] == self.selected_profile["path"]), None)
            if match:
                try:
                    self.tree.selection_set(match["path"])
                except Exception:
                    pass
            else:
                self.selected_profile = None
        elif self.profiles:
            # по умолчанию выбираем первый (general.bat)
            self.selected_profile = self.profiles[0]
            try:
                self.tree.selection_set(self.profiles[0]["path"])
            except Exception:
                pass
        self._update_profile_label()

    def _update_profile_label(self):
        if self.selected_profile:
            self.profile_name_label.config(text=self.selected_profile["label"])
        else:
            self.profile_name_label.config(text="— не выбран —")

    def _on_profile_selected(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        path = sel[0]
        match = next((p for p in self.profiles if p["path"] == path), None)
        if match:
            self.selected_profile = match
            self._update_profile_label()

    def _on_change_dir(self):
        chosen = filedialog.askdirectory(title="Укажите папку zapret-discord-youtube")
        if not chosen:
            return
        if not looks_like_zapret_dir(chosen):
            if not messagebox.askyesno(APP_TITLE,
                    "В этой папке не найден service.bat / bin. Всё равно использовать?"):
                return
        self.zapret_dir = chosen
        self.cfg["zapret_dir"] = chosen
        save_config(self.cfg)
        self.selected_profile = None
        self._refresh_profiles()
        self._update_dir_label()

    # ---------------------------------------------------------- старт/стоп

    def _on_toggle(self):
        if self.round_btn.state == "busy":
            return
        if is_running():
            self._stop()
        else:
            self._start()

    def _start(self):
        if not self.selected_profile:
            messagebox.showwarning(APP_TITLE, "Сначала выберите профиль.")
            return
        if not IS_WINDOWS:
            messagebox.showerror(APP_TITLE, "Запуск winws2.exe поддерживается только в Windows.")
            return
        if not is_admin():
            if messagebox.askyesno(APP_TITLE,
                    "Для работы winws2.exe обычно нужны права администратора.\n"
                    "Перезапустить программу от имени администратора?"):
                relaunch_as_admin()
                return

        self.round_btn.set_state("busy")
        self.status_label.config(text="ПОДКЛЮЧЕНИЕ...", fg=YELLOW)

        def worker():
            try:
                start_profile(self.selected_profile["path"])
                started = wait_for_process()
            except Exception as e:
                self.after(0, lambda: self._on_start_error(str(e)))
                return
            if started:
                hide_process_console_windows()
                self.after(0, self._sync_running_state)
            else:
                if is_service_running():
                    msg = ("Запущена служба «zapret» (установлена через service.bat), "
                           "поэтому профиль вручную не стартует.\n\n"
                           "Откройте «Меню service.bat» и выберите Remove Services, "
                           "либо пользуйтесь службой.")
                else:
                    msg = ("winws2.exe не запустился.\n\nЧастые причины: антивирус удалил "
                           "WinDivert/winws2.exe, нет прав администратора, или папка zapret "
                           "лежит в пути с кириллицей. Проверьте «Run Diagnostics» в "
                           "меню service.bat.")
                self.after(0, lambda: self._on_start_error(msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_start_error(self, msg):
        self.round_btn.set_state("stopped")
        self.status_label.config(text="ОШИБКА", fg=RED)
        messagebox.showerror(APP_TITLE, f"Не удалось запустить профиль:\n{msg}")

    def _stop(self):
        self.round_btn.set_state("busy")
        self.status_label.config(text="ОТКЛЮЧЕНИЕ...", fg=YELLOW)

        def worker():
            stop_all()
            time.sleep(0.6)
            self.after(0, self._sync_running_state)

        threading.Thread(target=worker, daemon=True).start()

    # ---------------------------------------------------------- статус/таймер

    def _sync_running_state(self, initial=False):
        running = is_running()
        if running:
            self.round_btn.set_state("running")
            self.status_label.config(text="ПОДКЛЮЧЕНО", fg=GREEN)
            if self.connected_since is None:
                self.connected_since = time.time()
            self._tick_timer()
        else:
            self.round_btn.set_state("stopped")
            self.status_label.config(text="ОТКЛЮЧЕНО", fg=SUBTEXT)
            self.connected_since = None
            self.timer_label.config(text="00:00:00")
            if self.timer_job:
                self.after_cancel(self.timer_job)
                self.timer_job = None

    def _tick_timer(self):
        if self.connected_since is None:
            return
        elapsed = int(time.time() - self.connected_since)
        h, rem = divmod(elapsed, 3600)
        m, s = divmod(rem, 60)
        self.timer_label.config(text=f"{h:02d}:{m:02d}:{s:02d}")
        self.timer_job = self.after(1000, self._tick_timer)

    def _schedule_poll(self):
        """Периодически сверяем реальное состояние процесса (вдруг остановили вручную)."""
        def poll():
            currently_running = self.round_btn.state == "running"
            actually_running = is_running()
            if currently_running != actually_running and self.round_btn.state != "busy":
                self._sync_running_state()
            self.poll_job = self.after(4000, poll)
        poll()

    def _on_open_service_menu(self):
        if not is_admin():
            if not messagebox.askyesno(
                    APP_TITLE,
                    "Часть пунктов service.bat (например, установка автозапуска) "
                    "требует прав администратора.\n\n"
                    "Открыть меню без прав администратора? "
                    "(Нажмите «Нет», чтобы сначала перезапустить программу от админа.)"):
                return
        try:
            service_bat = resolve_service_bat(self.zapret_dir)
        except Exception as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        ServiceConsole(self, service_bat, self.zapret_dir)

    # ---------------------------------------------------------- обновления

    def _on_check_updates_click(self):
        threading.Thread(target=self._check_updates_bg, args=(True,), daemon=True).start()

    def _check_updates_bg(self, manual=False):
        try:
            version, zip_url, name = fetch_latest_release_info()
        except Exception as e:
            if manual:
                self.after(0, lambda: messagebox.showerror(
                    APP_TITLE, f"Не удалось проверить обновления:\n{e}"))
            return

        local_version = read_local_version(self.zapret_dir) if self.zapret_dir else "0"
        self.latest_version_info = (version, zip_url, name)

        if not zip_url:
            if manual:
                self.after(0, lambda: messagebox.showinfo(APP_TITLE, "Не найден архив релиза."))
            return

        if version and version != local_version:
            self.after(0, lambda: self._show_update_banner(version))
        elif manual:
            self.after(0, lambda: messagebox.showinfo(
                APP_TITLE, f"У вас установлена последняя версия ({local_version})."))

    def _show_update_banner(self, version):
        local_v = read_local_version(self.zapret_dir) if self.zapret_dir else "—"
        self.update_banner_label.config(
            text=f"Доступно обновление zapret: версия {version} (текущая: {local_v})")
        self.update_banner.pack_forget()
        self.update_banner.pack(fill="x", side="top", before=self._body_frame)

    def _on_install_update(self):
        if not self.latest_version_info:
            return
        version, zip_url, name = self.latest_version_info
        if not zip_url:
            messagebox.showerror(APP_TITLE, "Не найдена ссылка на архив обновления.")
            return

        if is_running():
            if not messagebox.askyesno(APP_TITLE, "Перед обновлением zapret будет остановлен. Продолжить?"):
                return
            stop_all()
            self._sync_running_state()

        target_dir = self.zapret_dir or os.path.join(get_persistent_data_dir(), "zapret")
        self._run_download_with_progress(
            version, zip_url, target_dir,
            title="Обновление...",
            loading_text=f"Загрузка версии {version}...",
            done_message=f"Обновлено до версии {version}.",
            on_after_hide_banner=True,
        )

    def _on_download_fresh(self):
        """Первый запуск без вшитых/сохранённых данных (или пользователь нажал
        «Скачать/переустановить») — качаем последний релиз с GitHub с нуля."""
        target_dir = self.zapret_dir or os.path.join(get_persistent_data_dir(), "zapret")

        if self.zapret_dir and is_running():
            if not messagebox.askyesno(APP_TITLE, "Перед переустановкой zapret будет остановлен. Продолжить?"):
                return
            stop_all()
            self._sync_running_state()

        def worker():
            try:
                version, zip_url, name = fetch_latest_release_info()
            except Exception as e:
                self.after(0, lambda: messagebox.showerror(
                    APP_TITLE,
                    "Не удалось получить данные с GitHub. Проверьте подключение к интернету "
                    f"(и работу самого zapret, если GitHub заблокирован):\n{e}"))
                return
            if not zip_url:
                self.after(0, lambda: messagebox.showerror(APP_TITLE, "Не найден архив релиза на GitHub."))
                return
            self.after(0, lambda: self._run_download_with_progress(
                version, zip_url, target_dir,
                title="Установка zapret...",
                loading_text=f"Загрузка zapret {version}...",
                done_message=f"Готово! Установлена версия {version}.",
                on_after_hide_banner=False,
            ))

        threading.Thread(target=worker, daemon=True).start()

    def _run_download_with_progress(self, version, zip_url, target_dir,
                                     title, loading_text, done_message,
                                     on_after_hide_banner):
        progress_win = tk.Toplevel(self)
        progress_win.title(title)
        progress_win.configure(bg=PANEL)
        progress_win.geometry("380x120")
        progress_win.resizable(False, False)
        progress_win.transient(self)
        tk.Label(progress_win, text=loading_text, bg=PANEL, fg=TEXT,
                 font=("Segoe UI", 10)).pack(pady=(16, 8))
        pbar = ttk.Progressbar(progress_win, mode="determinate", length=320, maximum=100)
        pbar.pack(pady=4)
        pct_label = tk.Label(progress_win, text="0%", bg=PANEL, fg=SUBTEXT, font=("Segoe UI", 9))
        pct_label.pack()

        state = {"mode": "determinate"}

        def _human(n):
            if n >= 1024 * 1024:
                return f"{n / (1024 * 1024):.1f} МБ"
            return f"{n / 1024:.0f} КБ"

        def _update(downloaded, total):
            if total > 0:
                if state["mode"] != "determinate":
                    pbar.stop()
                    pbar.configure(mode="determinate")
                    state["mode"] = "determinate"
                frac = downloaded / total
                pbar.configure(value=frac * 100)
                pct_label.configure(text=f"{int(frac * 100)}%  ({_human(downloaded)} / {_human(total)})")
            else:
                # Сервер не прислал размер файла — точный процент посчитать
                # нельзя, показываем "бегущую" полосу и объём скачанного.
                if state["mode"] != "indeterminate":
                    pbar.configure(mode="indeterminate")
                    pbar.start(12)
                    state["mode"] = "indeterminate"
                pct_label.configure(text=f"Загружено {_human(downloaded)}...")

        def progress_cb(downloaded, total):
            self.after(0, lambda: _update(downloaded, total))

        def stage_cb(stage):
            text = {"extract": "Распаковка архива...", "install": "Установка файлов..."}.get(stage, "")
            def apply():
                if state["mode"] != "indeterminate":
                    pbar.configure(mode="indeterminate")
                    pbar.start(12)
                    state["mode"] = "indeterminate"
                pct_label.configure(text=text)
            self.after(0, apply)

        def worker():
            try:
                perform_update(zip_url, target_dir, progress_cb, stage_cb)
            except Exception as e:
                self.after(0, lambda: (progress_win.destroy(),
                                        messagebox.showerror(APP_TITLE, f"Ошибка загрузки:\n{e}")))
                return

            def finish():
                progress_win.destroy()
                self.zapret_dir = target_dir
                self.cfg["zapret_dir"] = target_dir
                save_config(self.cfg)
                self.selected_profile = None
                self._refresh_profiles()
                self._update_dir_label()
                if on_after_hide_banner:
                    self.update_banner.pack_forget()
                messagebox.showinfo(APP_TITLE, done_message)
                # после первой установки сразу проверим, нет ли уже более новой версии
                threading.Thread(target=self._check_updates_bg, daemon=True).start()

            self.after(0, finish)

        threading.Thread(target=worker, daemon=True).start()

    def destroy(self):
        if self.timer_job:
            self.after_cancel(self.timer_job)
        if self.poll_job:
            self.after_cancel(self.poll_job)
        super().destroy()


def release_own_working_directory():
    """Windows держит папку, из которой запущен .exe, заблокированной для
    удаления/перемещения на всё время работы процесса — это не связано с
    zapret/winws.exe, это поведение самого запущенного лаунчера. Уходим
    рабочей директорией в системную temp-папку, чтобы папку с программой
    можно было свободно удалить/переместить, пока сам лаунчер работает."""
    try:
        neutral = tempfile.gettempdir()
        if neutral and os.path.isdir(neutral):
            os.chdir(neutral)
    except Exception:
        pass


def main():
    release_own_working_directory()
    if IS_WINDOWS and not is_admin():
        # Не блокируем запуск — просто покажем кнопку "перезапустить как admin" в статус-баре.
        pass
    app = ZapretLauncherApp()
    app.mainloop()


if __name__ == "__main__":
    main()
