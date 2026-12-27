"""Duplicate File Finder

Open this file in Thonny and press the green Run button (F5).
Finds files with exactly the same contents, whatever they are called.
Files you delete go to the Windows Recycle Bin.
It never deletes from cloud folders or shared drives.
Needs nothing installed beyond Python itself.
"""

import ctypes
import hashlib
import json
import os
import queue
import re
import stat
import subprocess
import threading
import time
import tkinter as tk
import winreg
from ctypes import wintypes
from tkinter import filedialog, messagebox, ttk

ALWAYS_SKIP = {"$recycle.bin", "system volume information"}
PROJECT_SKIP = {".git", ".godot", ".import", ".svn", "node_modules", "__pycache__", ".venv"}
CLOUD_ONLY = 0x1000 | 0x40000 | 0x400000  # OneDrive etc.: reading would download it
LINK_TAGS = {0xA000000C, 0xA0000003}  # symbolic links and junctions
FIRST_PART = 64 * 1024
MAX_PATH = 260

EMPTY_BOX, TICKED_BOX = "\u2610", "\u2611"


class Cancelled(Exception):
    pass


class FileInfo:
    def __init__(self, path, size, mtime_ns):
        self.path = path
        self.size = size
        self.mtime_ns = mtime_ns
        self.risk = ""  # why deleting it could break something
        self.locked = False  # on a cloud or shared drive: never deleted

    def unchanged(self):
        """True if the file is still there exactly as it was when scanned."""
        try:
            now = os.stat(self.path)
        except OSError:
            return False
        return now.st_size == self.size and now.st_mtime_ns == self.mtime_ns


def human_size(size):
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


# ------------------------------------------------------------- name rule

# Endings added to copies: "song (1)", "song - Copy", "song - Copy (2)"
COPY_ENDING = re.compile(r"(?:\s*\((\d{1,3})\)|\s*-\s*copy)$", re.IGNORECASE)
UUID = re.compile(r"[0-9a-f]{8}(-?[0-9a-f]{4}){3}-?[0-9a-f]{12}", re.IGNORECASE)


def looks_random(name):
    """Guess whether part of a name is random, like 'a8f3k2x9' or 'dQw4w9WgXcQ'."""
    if UUID.search(name):
        return True
    for word in re.findall(r"[A-Za-z0-9]+", name):
        if len(word) < 8:
            continue
        if word.isdigit():
            if len(word) >= 16:  # shorter numbers are often dates and times
                return True
            continue
        # How often it changes between letters and digits
        changes = len(re.findall(r"(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])", word))
        is_hex = re.fullmatch(r"[0-9a-f]+|[0-9A-F]+", word)
        if changes >= 4 or (is_hex and changes >= 2):
            return True
        if word.isalpha() and len(word) >= 10:
            vowels = len(re.findall(r"[aeiouy]", word, re.IGNORECASE))
            capitals_inside = len(re.findall(r"(?<=[a-z])(?=[A-Z])", word))
            if vowels / len(word) < 0.15 or capitals_inside / len(word) >= 0.3:
                return True
    return False


def name_badness(path):
    """Sort key: the lowest is the best name to keep.

    Clean names come first, then "(1)" and "- Copy" names, then random ones.
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    copies, number = 0, 0
    while True:
        match = COPY_ENDING.search(stem)
        if not match or match.start() == 0:
            break
        copies += 1
        number = max(number, int(match.group(1) or 0))
        stem = stem[:match.start()]
    return looks_random(stem), copies, number


# ------------------------------------------------------------ risky files

# A file anywhere inside one of these folders is risky.
RISKY_FOLDERS = {
    "my games": "Game files", "saved games": "Game files", "savedata": "Game files",
    "savegames": "Game files", "saves": "Game files", "steamapps": "Game files",
    "wechat files": "App data", "xwechat_files": "App data", "tencent files": "App data",
    "appdata": "App data", "programdata": "App data",
    "program files": "Program", "program files (x86)": "Program", "windows": "Program",
    "_internal": "Program", "site-packages": "Program",
}
RISKY_ENDINGS = {
    ".dll": "Program", ".pyd": "Program", ".sys": "Program", ".ocx": "Program",
    ".db": "App data", ".bakdb": "App data", ".sqlite": "App data", ".sqlite3": "App data",
    ".sav": "Game files", ".ess": "Game files", ".arz": "Game files", ".pak": "Game files",
}
# Games that keep their files straight in Documents. Add your own, in small letters.
GAME_FOLDERS = (
    "command and conquer", "the crew", "american truck simulator", "euro truck simulator",
    "rockstar games", "starcraft", "warcraft", "diablo", "the witcher", "streets of rage",
    "sg5", "electronic arts", "ea games", "ubisoft", "paradox interactive", "larian studios",
)
# The tick-all buttons only touch these everyday types; any other type is risky.
EVERYDAY_ENDINGS = set("""
    .jpg .jpeg .jfif .png .gif .bmp .webp .heic .tif .tiff .svg .psd .raw .cr2 .nef .arw .dng
    .mp4 .mov .mkv .avi .wmv .webm .m4v .mpg .mpeg .3gp .flv
    .mp3 .wav .flac .m4a .aac .ogg .opus .wma .mid
    .pdf .doc .docx .xls .xlsx .csv .ppt .pptx .txt .rtf .odt .ods .odp .md .epub .mobi
    .zip .rar .7z .iso .exe .msi .apk .torrent .srt
""".split())
# A folder holding one of these is a project or program, with everything inside it.
RISKY_CONTENTS = {
    "project.godot": "Project", ".git": "Project", "package.json": "Project",
    "pyproject.toml": "Project", "manifest.json": "Project",
    "unins000.exe": "Program", "UnityPlayer.dll": "Game files",
    "steam_api.dll": "Game files", "steam_api64.dll": "Game files",
}
# These hold all sorts of things, so one of the above proves nothing here.
MIXED_FOLDERS = ("download", "desktop", "documents", "onedrive")
HOME = os.path.normcase(os.path.expanduser("~"))


def is_mixed(folder):
    """True for Downloads and the like, your user folder, and all above it."""
    if os.path.basename(folder).lower().startswith(MIXED_FOLDERS):
        return True
    return (HOME + os.sep).startswith(os.path.normcase(folder).rstrip(os.sep) + os.sep)


def risky_folder(folder, known):
    """Why files in this folder are risky, or "". Answers are saved in known."""
    if folder not in known:
        parent, name = os.path.split(folder)
        reason = RISKY_FOLDERS.get(name.lower(), "")
        if name.lower().startswith(GAME_FOLDERS):
            reason = "Game files"
        if not reason and name and not is_mixed(folder):
            reason = next((why for item, why in RISKY_CONTENTS.items()
                           if os.path.exists(os.path.join(folder, item))), "")
        if not reason and parent != folder:
            reason = risky_folder(parent, known)
        known[folder] = reason
    return known[folder]


def risk_of(path, known):
    ending = os.path.splitext(path)[1].lower()
    return (RISKY_ENDINGS.get(ending) or risky_folder(os.path.dirname(path), known)
            or ("" if ending in EVERYDAY_ENDINGS else "Unusual type"))


# ------------------------------------------------- cloud and shared drives

CLOUD, SHARED = "Cloud drive", "Shared drive"
CLOUD_NAMES = ("onedrive", "dropbox", "google drive", "googledrive", "icloud", "pcloud",
               "nextcloud", "owncloud", "synologydrive", "synology drive", "box sync")
CLOUD_EXACT = {"my drive", "shared drives", "box", "mega", "megasync", "proton drive"}
LOCAL_SYSTEMS = {"NTFS", "REFS", "EXFAT", "FAT32", "FAT", "UDF", "CDFS"}
ALWAYS_LOCAL_OR_FREE = 0x80000 | 0x100000  # marks that only cloud files carry


def tidy(path):
    """One way of writing each path, so two can be compared."""
    path = os.path.normcase(os.path.abspath(path))
    if path.startswith("\\\\?\\unc\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\") and path[5:6] == ":":
        path = path[4:]
    return path.rstrip("\\") + "\\"


def registry_tree(root, path):
    """Yield (key name, value) for all text values in a registry branch."""
    try:
        key = winreg.OpenKey(root, path)
    except OSError:
        return
    with key:
        subkeys, values, _ = winreg.QueryInfoKey(key)
        for i in range(values):
            try:
                value = winreg.EnumValue(key, i)[1]
            except OSError:
                continue
            if isinstance(value, str) and value:
                yield path.rsplit("\\", 1)[-1], value
        names = []
        for i in range(subkeys):
            try:
                names.append(winreg.EnumKey(key, i))
            except OSError:
                pass
    for name in names:
        yield from registry_tree(root, path + "\\" + name)


class DriveGuard:
    """Decides whether a path is on a cloud or shared drive.

    When it can't tell what kind of drive something is, it says shared, so that
    nothing is deleted there. Make a new one for each check: answers are saved.
    """

    def __init__(self):
        self.known = {}
        found = [os.environ.get(name) for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
        # Windows' own list of synced folders, whichever service they belong to
        found += [value for key, value in registry_tree(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\SyncRootManager")
            if key.lower() == "usersyncroots"]
        # OneDrive accounts, and SharePoint libraries synced through them
        found += [value for _, value in registry_tree(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\OneDrive\Accounts")
            if re.match(r"[A-Za-z]:\\[^\\]", value) and os.path.isdir(value)]
        for base in ("LOCALAPPDATA", "APPDATA"):
            try:
                with open(os.path.join(os.environ[base], "Dropbox", "info.json"), encoding="utf-8") as f:
                    found += [account.get("path") for account in json.load(f).values()]
            except (KeyError, OSError, ValueError, AttributeError):
                pass
        self.cloud_roots = {tidy(path) for path in found if path}
        # A program's own folder is not a synced one
        programs = tuple(tidy(os.environ[n]) for n in ("LOCALAPPDATA", "APPDATA", "ProgramFiles")
                         if os.environ.get(n))
        self.cloud_roots = {r for r in self.cloud_roots if not r.startswith(programs)}

    def check(self, path):
        """CLOUD, SHARED or "" for a file."""
        try:
            if os.lstat(path).st_file_attributes & (CLOUD_ONLY | ALWAYS_LOCAL_OR_FREE):
                return CLOUD
        except OSError:
            pass
        return self.check_folder(os.path.dirname(os.path.abspath(path)))

    def check_folder(self, folder):
        if folder not in self.known:
            # Look at the path as given and at where it really leads, because a
            # mapped drive, link or junction can look like an ordinary folder.
            real = os.path.realpath(folder)
            self.known[folder] = self.judge(folder) or self.judge(real)
        return self.known[folder]

    def judge(self, folder):
        path = tidy(folder)
        if path.startswith(tuple(self.cloud_roots)):
            return CLOUD
        for part in path.split("\\"):
            if part in CLOUD_EXACT or part.startswith(CLOUD_NAMES):
                return CLOUD
        if path.startswith("\\\\"):
            return SHARED
        return self.judge_drive(folder)

    def judge_drive(self, folder):
        kernel = ctypes.windll.kernel32
        mount = ctypes.create_unicode_buffer(1024)
        if not kernel.GetVolumePathNameW(ctypes.c_wchar_p(folder), mount, 1024):
            return SHARED
        if kernel.GetDriveTypeW(mount) not in (2, 3, 5, 6):  # USB, disk, disc, memory
            return SHARED
        label = ctypes.create_unicode_buffer(261)
        system = ctypes.create_unicode_buffer(261)
        if not kernel.GetVolumeInformationW(mount, label, 261, None, None, None, system, 261):
            return SHARED
        name = label.value.lower()
        if name in CLOUD_EXACT or name.startswith(CLOUD_NAMES):
            return CLOUD
        return "" if system.value.upper() in LOCAL_SYSTEMS else SHARED


# ---------------------------------------------------------------- scanning

def list_files(folder, subfolders, skip_project, min_size, cancel, problems):
    pending = [folder]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            problems.append(current)
            continue
        for entry in entries:
            if cancel.is_set():
                raise Cancelled
            try:
                info = entry.stat(follow_symlinks=False)
                if entry.is_symlink() or info.st_reparse_tag in LINK_TAGS:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    name = entry.name.lower()
                    if (subfolders and name not in ALWAYS_SKIP
                            and not (skip_project and name in PROJECT_SKIP)):
                        pending.append(entry.path)
                elif stat.S_ISREG(info.st_mode):
                    if info.st_file_attributes & CLOUD_ONLY:
                        continue
                    if entry.name.endswith((".", " ")):
                        continue  # Windows can mistake these for another file
                    if info.st_size >= max(1, min_size):
                        yield entry.path, info.st_size
            except OSError:
                problems.append(entry.path)


def hash_file(path, cancel, limit=None, on_read=None):
    digest = hashlib.blake2b()
    left = limit
    with open(path, "rb") as f:
        while left is None or left > 0:
            if cancel.is_set():
                raise Cancelled
            data = f.read(1024 * 1024 if left is None else left)
            if not data:
                break
            digest.update(data)
            if left is not None:
                left -= len(data)
            if on_read:
                on_read(len(data))
    return digest.digest()


def split_by(files, key, problems):
    """Split files into groups sharing a key; groups of one are dropped."""
    groups = {}
    for file in files:
        try:
            groups.setdefault(key(file), []).append(file)
        except OSError:
            problems.append(file.path)
    return [g for g in groups.values() if len(g) > 1]


def find_duplicates(folder, subfolders, skip_project, min_size, cancel, report):
    """Return (groups of identical files, paths that could not be read)."""
    problems = []
    last = [0.0]

    def say(text):
        if time.monotonic() - last[0] > 0.1:
            last[0] = time.monotonic()
            report(text)

    # 1. Only files of equal size can be equal.
    by_size = {}
    count = 0
    for path, size in list_files(folder, subfolders, skip_project, min_size, cancel, problems):
        by_size.setdefault(size, []).append(path)
        count += 1
        say(f"Looking through folders: {count:,} files so far")

    # Two names for one file on disk (hard links) free no space, so list one.
    same_size = []
    for paths in by_size.values():
        if len(paths) < 2:
            continue
        seen, group = set(), []
        for path in paths:
            if cancel.is_set():
                raise Cancelled
            try:
                info = os.stat(path)
            except OSError:
                problems.append(path)
                continue
            identity = (info.st_dev, info.st_ino)
            if info.st_ino and identity in seen:
                continue
            seen.add(identity)
            group.append(FileInfo(path, info.st_size, info.st_mtime_ns))
        same_size += split_by(group, lambda f: f.size, problems)

    # 2. Compare the first part of each, which rules most out quickly.
    total = sum(map(len, same_size))
    done = [0]

    def first_part(file):
        done[0] += 1
        say(f"Quick check: {done[0]:,} of {total:,} files")
        return hash_file(file.path, cancel, FIRST_PART)

    likely = []
    for group in same_size:
        likely += split_by(group, first_part, problems)

    # 3. Read the likely ones completely, to be certain.
    results = [g for g in likely if g[0].size <= FIRST_PART]
    large = [g for g in likely if g[0].size > FIRST_PART]
    total_bytes = sum(f.size for g in large for f in g)
    read = [0]

    def on_read(amount):
        read[0] += amount
        say(f"Full check: {human_size(read[0])} of {human_size(total_bytes)}")

    for group in large:
        results += split_by(group, lambda f: hash_file(f.path, cancel, on_read=on_read), problems)

    known, guard = {}, DriveGuard()
    for group in results:
        for file in group:
            drive = guard.check(file.path)
            file.locked = bool(drive)
            file.risk = drive or risk_of(file.path, known)
        group.sort(key=lambda f: f.path.lower())
    results.sort(key=lambda g: g[0].size * (len(g) - 1), reverse=True)
    return results, problems


# ------------------------------------------------------------- recycle bin

class SHFILEOPSTRUCTW(ctypes.Structure):
    if ctypes.sizeof(ctypes.c_void_p) == 4:
        _pack_ = 1
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", ctypes.c_void_p),
        ("pTo", ctypes.c_void_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def send_to_recycle_bin(paths, hwnd=None):
    """Recycle files. Windows itself asks first if one cannot be recycled.

    Refuses the whole batch if anything in it is on a cloud or shared drive.
    """
    guard = DriveGuard()
    if any(guard.check(path) for path in paths):
        raise PermissionError("Files on cloud or shared drives are never deleted.")
    names = ctypes.create_unicode_buffer("\0".join(map(os.path.abspath, paths)) + "\0")
    operation = SHFILEOPSTRUCTW()
    operation.hwnd = hwnd
    operation.wFunc = 3  # delete
    operation.pFrom = ctypes.addressof(names)
    # allow undo | no routine confirmation | but warn before a permanent delete
    operation.fFlags = 0x0040 | 0x0010 | 0x4000
    ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))


# ------------------------------------------------------------------ window

class App:
    def __init__(self, root):
        self.root = root
        self.messages = queue.Queue()
        self.cancel = threading.Event()
        self.scanning = False
        self.files = {}    # row id -> FileInfo
        self.ticked = set()

        root.title("Duplicate File Finder")
        scale = root.winfo_fpixels("1i") / 96
        root.geometry(f"{int(1000 * scale)}x{int(650 * scale)}")
        root.minsize(int(840 * scale), int(400 * scale))
        ttk.Style().configure("Treeview", rowheight=int(24 * scale))

        self.folder = tk.StringVar()
        self.subfolders = tk.BooleanVar(value=True)
        self.skip_project = tk.BooleanVar(value=True)
        self.tick_unusual = tk.BooleanVar(value=False)
        self.min_kb = tk.StringVar(value="1")
        self.status = tk.StringVar(value="Choose a folder, then press Scan.")
        self.summary = tk.StringVar(value="Nothing ticked")

        top = ttk.Frame(root, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Folder:").pack(side="left")
        ttk.Entry(top, textvariable=self.folder).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(top, text="Browse...", command=self.browse).pack(side="left")
        self.scan_button = ttk.Button(top, text="Scan", command=self.scan_or_stop)
        self.scan_button.pack(side="left", padx=(6, 0))

        options = ttk.Frame(root, padding=(10, 0, 10, 6))
        options.pack(fill="x")
        ttk.Checkbutton(options, text="Include subfolders", variable=self.subfolders).pack(side="left")
        ttk.Checkbutton(options, text="Skip .git, .godot and similar folders",
                        variable=self.skip_project).pack(side="left", padx=14)
        ttk.Label(options, text="Ignore files smaller than").pack(side="left")
        ttk.Entry(options, textvariable=self.min_kb, width=7).pack(side="left", padx=4)
        ttk.Label(options, text="KB").pack(side="left")

        bottom = ttk.Frame(root, padding=(10, 4, 10, 10))
        bottom.pack(side="bottom", fill="x")
        ttk.Label(bottom, textvariable=self.status).pack(side="left", fill="x", expand=True)
        self.delete_button = ttk.Button(bottom, text="Move ticked to Recycle Bin",
                                        command=self.delete_ticked)
        self.delete_button.pack(side="right")
        ttk.Label(bottom, textvariable=self.summary).pack(side="right", padx=12)

        tools = ttk.Frame(root, padding=(10, 4, 10, 0))
        tools.pack(side="bottom", fill="x")
        ttk.Label(tools, text="Tick all except the:").pack(side="left")
        # Equally good names: the oldest stays.
        ttk.Button(tools, text="Best name", command=lambda: self.tick_except(
            lambda f: (name_badness(f.path), f.mtime_ns))).pack(side="left", padx=(6, 4))
        ttk.Button(tools, text="Newest", command=lambda: self.tick_except(
            lambda f: -f.mtime_ns)).pack(side="left")
        ttk.Button(tools, text="Oldest", command=lambda: self.tick_except(
            lambda f: f.mtime_ns)).pack(side="left", padx=4)
        ttk.Checkbutton(tools, text="Include unusual types", variable=self.tick_unusual,
                        command=self.unusual_changed).pack(side="left", padx=(10, 0))
        ttk.Button(tools, text="Untick all", command=self.untick_all).pack(side="left", padx=10)
        ttk.Button(tools, text="Show in Explorer", command=self.show_in_explorer).pack(side="right")
        ttk.Button(tools, text="Open file", command=self.open_file).pack(side="right", padx=4)

        middle = ttk.Frame(root, padding=(10, 0))
        middle.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(middle, columns=("folder", "risk", "size", "modified"), selectmode="extended")
        for column, title, width, stretch in (("#0", "File", 330, True), ("folder", "Folder", 340, True),
                                              ("risk", "Risky?", 90, False),
                                              ("size", "Size", 85, False), ("modified", "Modified", 130, False)):
            self.tree.heading(column, text=title, anchor="w")
            self.tree.column(column, width=int(width * scale), stretch=stretch,
                             anchor="e" if column == "size" else "w")
        self.tree.tag_configure("group", background="#e4eaf2", foreground="#1c2b3d")
        self.tree.tag_configure("risky", foreground="#8a5a00")
        self.tree.tag_configure("ticked", foreground="#b3261e")
        bar = ttk.Scrollbar(middle, command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<ButtonRelease-1>", self.on_click)
        self.tree.bind("<space>", self.on_space)
        self.tree.bind("<Double-1>", self.on_double_click)

        root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()

    # scanning
    def browse(self):
        chosen = filedialog.askdirectory(initialdir=self.folder.get() or None)
        if chosen:
            self.folder.set(os.path.normpath(chosen))

    def scan_or_stop(self):
        if self.scanning:
            self.cancel.set()
            self.status.set("Stopping...")
            return
        folder = self.folder.get().strip().strip('"')
        if not os.path.isdir(folder):
            messagebox.showwarning("Folder not found", "Please choose a folder that exists.")
            return
        try:
            min_size = int(float(self.min_kb.get() or 0) * 1024)
        except (ValueError, OverflowError):
            messagebox.showwarning("Not a number", "The smallest file size must be a number.")
            return
        drive = DriveGuard().check_folder(os.path.abspath(folder))
        if drive and not messagebox.askokcancel(
                drive, f"This folder is on a {drive.lower()}, so nothing in it can be deleted "
                "with this app.\n\nScan it anyway, just to look?"):
            return
        self.clear_results()
        self.scanned = os.path.abspath(folder)
        self.cancel.clear()
        self.scanning = True
        self.scan_button.configure(text="Stop")
        self.delete_button.state(["disabled"])
        arguments = (os.path.abspath(folder), self.subfolders.get(), self.skip_project.get(), min_size)
        threading.Thread(target=self.work, args=arguments, daemon=True).start()

    def work(self, *arguments):
        try:
            result = find_duplicates(*arguments, self.cancel,
                                     lambda text: self.messages.put(("status", text)))
            self.messages.put(("done", result))
        except Cancelled:
            self.messages.put(("stopped", "Scan stopped."))
        except Exception as error:
            self.messages.put(("stopped", f"Scan failed: {error}"))

    def poll(self):
        while True:
            try:
                kind, value = self.messages.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                if not self.cancel.is_set():
                    self.status.set(value)
                continue
            self.scanning = False
            self.scan_button.configure(text="Scan")
            self.delete_button.state(["!disabled"])
            if kind == "stopped":
                self.status.set(value)
            else:
                self.show_results(*value)
        self.root.after(100, self.poll)

    def clear_results(self):
        self.tree.delete(*self.tree.get_children())
        self.files.clear()
        self.ticked.clear()
        self.update_summary()

    def show_results(self, groups, problems):
        for group in groups:
            parent = self.tree.insert("", "end", open=True, tags=("group",))
            for file in group:
                modified = time.strftime("%Y-%m-%d %H:%M", time.localtime(file.mtime_ns / 1e9))
                row = self.tree.insert(
                    parent, "end", text=f"{EMPTY_BOX}  {os.path.basename(file.path)}",
                    values=(self.short_folder(file.path), file.risk, human_size(file.size), modified),
                    tags=("risky",) if file.risk else ())
                self.files[row] = file
            self.label_group(parent)
        extra = sum(g[0].size * (len(g) - 1) for g in groups)
        text = (f"{len(groups):,} sets of duplicates, {human_size(extra)} could be freed."
                if groups else "No duplicates found.")
        locked = sum(f.locked for g in groups for f in g)
        if locked:
            text += f" {locked:,} files are on a cloud or shared drive and can't be deleted."
        if problems:
            text += f" {len(problems):,} items could not be read."
        self.status.set(text)

    def short_folder(self, path):
        """The file's folder, written from the scanned folder onwards."""
        inside = os.path.relpath(os.path.dirname(path), self.scanned)
        return "(scanned folder)" if inside == "." else inside

    def label_group(self, parent):
        rows = self.tree.get_children(parent)
        size = self.files[rows[0]].size
        self.tree.item(parent, text=f"{len(rows)} identical files",
                       values=(f"{human_size(size * (len(rows) - 1))} could be freed", "", "", ""))

    # ticking
    def set_tick(self, row, on):
        """Tick or untick one file. Refuses to tick the last copy in a set."""
        if on and self.files[row].locked:
            self.status.set(f"{self.files[row].risk}: this file can't be ticked, "
                            "because this app never deletes from there.")
            self.root.bell()
            return
        if on and row not in self.ticked:
            siblings = self.tree.get_children(self.tree.parent(row))
            if all(r in self.ticked for r in siblings if r != row):
                self.status.set("One copy in each set always stays, so the last one can't be ticked.")
                self.root.bell()
                return
            self.ticked.add(row)
        elif not on:
            self.ticked.discard(row)
        ticked = row in self.ticked
        box = TICKED_BOX if ticked else EMPTY_BOX
        self.tree.item(row, text=f"{box}  {os.path.basename(self.files[row].path)}",
                       tags=("ticked",) if ticked else ("risky",) if self.files[row].risk else ())

    def on_click(self, event):
        # Only the box itself toggles, so clicking a name just highlights it.
        row = self.tree.identify_row(event.y)
        if row not in self.files or self.tree.identify_column(event.x) != "#0":
            return
        area = self.tree.bbox(row, "#0")
        if area and event.x <= area[0] + area[3] * 1.8:
            self.set_tick(row, row not in self.ticked)
            self.update_summary()

    def on_space(self, _event):
        rows = [r for r in self.tree.selection() if r in self.files]
        turn_on = any(r not in self.ticked for r in rows)
        for row in rows:
            self.set_tick(row, turn_on)
        self.update_summary()
        return "break"

    def tick_except(self, keep_first):
        """Tick all but the best file in each set, leaving risky ones alone.

        "Unusual type" files are ticked too if the user has switched that on.
        """
        if not self.files:
            return
        self.untick_all()
        allowed = {"", "Unusual type"} if self.tick_unusual.get() else {""}
        for parent in self.tree.get_children():
            rows = self.tree.get_children(parent)
            # Keep one on this computer, not only a cloud or shared copy.
            local = [r for r in rows if not self.files[r].locked]
            keep = min(local or rows, key=lambda r: keep_first(self.files[r]))
            for row in rows:
                if row != keep and self.files[row].risk in allowed:
                    self.set_tick(row, True)
        self.update_summary()
        risky = sum(1 for f in self.files.values() if f.risk not in allowed)
        text = "Red files will go, the rest will stay."
        if risky:
            text += f" {risky:,} risky files were left unticked."
        self.status.set(text)

    def unusual_changed(self):
        if self.files:
            self.status.set("Now press Best name, Newest or Oldest to update the ticks.")

    def untick_all(self):
        for row in list(self.ticked):
            self.set_tick(row, False)
        self.update_summary()

    def update_summary(self):
        size = sum(self.files[r].size for r in self.ticked)
        self.summary.set(f"{len(self.ticked):,} ticked, {human_size(size)}"
                         if self.ticked else "Nothing ticked")

    # opening
    def current_file(self):
        row = self.tree.focus()
        if row in self.files:
            return self.files[row].path
        self.status.set("Click a file in the list first.")
        return None

    def open_file(self):
        path = self.current_file()
        if path:
            try:
                os.startfile(path)
            except OSError as error:
                messagebox.showerror("Could not open", str(error))

    def on_double_click(self, event):
        row = self.tree.identify_row(event.y)
        if row in self.files:
            area = self.tree.bbox(row, "#0")
            if area and event.x > area[0] + area[3] * 1.8:
                self.show_in_explorer()
            return "break"

    def show_in_explorer(self):
        path = self.current_file()
        if path:
            subprocess.Popen(f'explorer /select,"{path}"')

    # deleting
    def delete_ticked(self):
        if self.scanning:
            return
        if not self.ticked:
            messagebox.showinfo("Nothing ticked", "Tick the files you want to delete first.")
            return
        size = sum(self.files[r].size for r in self.ticked)
        risky = sum(1 for r in self.ticked if self.files[r].risk)
        warning = (f"\n\nCAREFUL: {risky:,} of them are marked risky. A game, app or project "
                   "may stop working without them." if risky else "")
        if not messagebox.askyesno(
                "Move to Recycle Bin?",
                f"Move {len(self.ticked):,} files ({human_size(size)}) to the Recycle Bin?\n\n"
                "One copy of each stays where it is." + warning, icon="warning", default="no"):
            return

        # Check again: both the file and a copy being kept must be unchanged.
        ready, skipped = [], []
        guard = DriveGuard()
        for parent in self.tree.get_children():
            rows = self.tree.get_children(parent)
            chosen = [r for r in rows if r in self.ticked]
            if not chosen:
                continue
            kept_ok = any(self.files[r].unchanged() for r in rows if r not in self.ticked)
            for row in chosen:
                file = self.files[row]
                if (kept_ok and len(file.path) < MAX_PATH and file.unchanged()
                        and not file.locked and not guard.check(file.path)):
                    ready.append(row)
                else:
                    skipped.append(row)
        if ready:
            self.status.set("Moving files to the Recycle Bin...")
            self.root.update_idletasks()
            send_to_recycle_bin([self.files[r].path for r in ready], self.root.winfo_id())

        removed, freed = 0, 0
        parents = set()
        for row in ready:
            if os.path.lexists(self.files[row].path):
                skipped.append(row)
                continue
            removed += 1
            freed += self.files[row].size
            parents.add(self.tree.parent(row))
            self.ticked.discard(row)
            del self.files[row]
            self.tree.delete(row)
        for parent in parents:
            rows = self.tree.get_children(parent)
            if len(rows) > 1:
                self.label_group(parent)
            else:
                for row in rows:
                    self.ticked.discard(row)
                    del self.files[row]
                self.tree.delete(parent)
        self.update_summary()
        self.status.set(f"Removed {removed:,} files ({human_size(freed)}).")
        if skipped:
            names = "\n".join(self.files[r].path for r in skipped[:10] if r in self.files)
            messagebox.showwarning(
                "Some files were left alone",
                f"{len(skipped):,} files were not removed. They may be in use, changed since "
                f"the scan, be on a cloud or shared drive, or have a very long path. Scan again to refresh the list.\n\n{names}")

    def close(self):
        self.cancel.set()
        self.root.destroy()


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on scaled screens
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
