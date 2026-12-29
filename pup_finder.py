#!/usr/bin/env python3
"""Browser PUP Finder and Remover UI for Windows."""

from __future__ import annotations

__version__ = "0.6.4"

import csv
import fnmatch
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from typing import Iterator, Optional

NL = "\n"


# --------------------------------------------------------------------------
# Product definitions
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Product:
    name: str
    folders: tuple[str, ...]
    executables: tuple[str, ...]
    installers: tuple[str, ...]
    registry_patterns: tuple[str, ...]

    def matches_folder(self, name: str) -> bool:
        return name_matches(name, self.folders)

    def matches_executable(self, name: str) -> bool:
        return name_matches(name, self.executables)

    def matches_installer(self, name: str) -> bool:
        return name_matches(name, self.installers)


@dataclass(frozen=True)
class Definitions:
    products: tuple[Product, ...]
    appdata_locations: tuple[str, ...]
    extra_download_dirs: tuple[str, ...]
    skip_walk_dirs: frozenset[str]
    warnings: tuple[str, ...] = ()


# Spaces, dashes, underscores and dots are ignored when matching names, so
# "wavebrowser*" also catches "Wave Browser - 2026.exe" and "wave_browser.msi".
_NAME_SEPARATORS = str.maketrans("", "", " -_.")


def squash_name(text: str) -> str:
    return text.casefold().translate(_NAME_SEPARATORS)


def name_matches(name: str, patterns: tuple[str, ...]) -> bool:
    """Case-insensitive match; patterns may use * and ? wildcards.

    Patterns are squashed when the definitions are parsed.
    """
    squashed = squash_name(name)
    return any(fnmatch.fnmatchcase(squashed, p) for p in patterns)


DEFINITIONS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "pup_definitions.txt"
)

DEFAULT_DEFINITIONS = r"""# PUP definitions -- edit this file, then run a new Scan (no restart needed).
#
# Add a [Product Name] section, then one entry per line as  key: value
#   folder:    folder name to look for in AppData
#   exe:       executable name to look for inside a matched folder
#   installer: file name to look for in Downloads (and one subfolder level)
#   registry:  text to look for in Uninstall registry entries (substring)
#
# Matching is case-insensitive. folder / exe / installer accept * and ?
# wildcards, and ignore spaces, dashes, underscores and dots, so
#   installer: *wavebrowser*   catches "Wave Browser - 2026.exe",
#   "Setup_WaveBrowser (1).exe" and "wave-browser.msi.crdownload".
# A leading * finds the name anywhere in the file name; no extension
# means any file type. Because spaces are ignored, a leading * can match
# across words ("*blazer*" hits "Trailblazer.docx"), so for short or
# common words keep the leading * to .exe/.msi, or anchor at the start.
# Lines starting with # are comments. To add a new item, just append a line.

[Shift Browser]
folder: shift
folder: shiftbrowser*
exe: shift*.exe
installer: shift*.exe
installer: shift*.msi
installer: shift.dmg
installer: shift.pkg
installer: *shiftbrowser*
installer: *shiftsetup*
installer: *shiftinstaller*
registry: shift browser
registry: \shift\
registry: /shift/

[OneStart]
folder: onestart*
exe: onestart*.exe
installer: onestart*
installer: *onestart*.exe
installer: *onestart*.msi
registry: onestart
registry: onestart.ai
registry: onestart ai

[Wave Browser]
folder: wavebrowser*
exe: wavebrowser*.exe
installer: *wavebrowser*
registry: wavebrowser
registry: wave browser

[Pulse Browser]
folder: pulsebrowser*
exe: pulsebrowser*.exe
installer: *pulsebrowser*
registry: pulsebrowser
registry: pulse browser

[Blazer Browser]
folder: blazer*
exe: blazer*.exe
installer: blazer*
installer: *blazerbrowser*
installer: *blazer*.exe
installer: *blazer*.msi
registry: blazerbrowser
registry: blazer browser
registry: blazer

[Wavesor]
folder: wavesor*
exe: wavesor*.exe
installer: *wavesor*
registry: wavesor

[OneLaunch]
folder: onelaunch*
exe: onelaunch*.exe
installer: onelaunch*
installer: *onelaunch*.exe
installer: *onelaunch*.msi
registry: onelaunch
registry: one launch

# Global settings. Optional.
#   appdata:   profile-relative folder to search for product folders
#   scan_dir:  extra profile-relative folder searched for installers
#              (one level deep), e.g. Desktop or Documents
#   skip_dir:  folder name never walked when looking for executables
[settings]
appdata: AppData\Local
appdata: AppData\Local\Programs
appdata: AppData\Roaming
scan_dir: Desktop
scan_dir: Documents
skip_dir: user data
"""

_PRODUCT_KEYS = {
    "folder": "folders", "exe": "executables",
    "installer": "installers", "registry": "registry_patterns",
}


def parse_definitions(text: str) -> Definitions:
    products: dict[str, dict[str, list[str]]] = {}
    settings: dict[str, list[str]] = {"appdata": [], "scan_dir": [], "skip_dir": []}
    warnings: list[str] = []
    section: Optional[dict[str, list[str]]] = None

    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            title = line[1:-1].strip()
            if not title:
                warnings.append(f"Line {number}: empty section name.")
                section = None
            elif title.casefold() == "settings":
                section = settings
            else:
                section = products.setdefault(
                    title, {v: [] for v in _PRODUCT_KEYS.values()}
                )
            continue

        key, sep, value = line.partition(":")
        key, value = key.strip().casefold(), value.strip()
        if not sep or not value:
            warnings.append(f"Line {number}: expected 'key: value', got '{line}'.")
        elif section is None:
            warnings.append(f"Line {number}: entry appears before any [section].")
        elif section is settings and key in settings:
            settings[key].append(value)
        elif section is not settings and key in _PRODUCT_KEYS:
            # Registry patterns stay as written: they are substring matches
            # and rely on spaces and backslashes (e.g. "\shift\").
            field = _PRODUCT_KEYS[key]
            section[field].append(
                value.casefold() if field == "registry_patterns" else squash_name(value)
            )
        else:
            warnings.append(f"Line {number}: unknown key '{key}'.")

    return Definitions(
        products=tuple(
            Product(name, tuple(f["folders"]), tuple(f["executables"]),
                    tuple(f["installers"]), tuple(f["registry_patterns"]))
            for name, f in products.items()
        ),
        appdata_locations=tuple(settings["appdata"]),
        extra_download_dirs=tuple(settings["scan_dir"]),
        skip_walk_dirs=frozenset(s.casefold() for s in settings["skip_dir"]),
        warnings=tuple(warnings),
    )


def load_definitions() -> Definitions:
    """Read the definitions file, creating it from the defaults if missing."""
    if not os.path.exists(DEFINITIONS_FILE):
        with open(DEFINITIONS_FILE, "w", encoding="utf-8") as handle:
            handle.write(DEFAULT_DEFINITIONS)
    with open(DEFINITIONS_FILE, encoding="utf-8-sig") as handle:
        return parse_definitions(handle.read())


# Replaced at the start of every scan so file edits take effect immediately.
DEFS = parse_definitions(DEFAULT_DEFINITIONS)

SKIP_PROFILES = {"all users", "default", "default user", "public"}
MAX_WORKERS = 8

KIND_FOLDER = "Folder"
KIND_EXECUTABLE = "Executable"
KIND_INSTALLER = "DownloadedInstaller"
KIND_REGISTRY = "RegistryEntry"
KIND_SOFTWARE_KEY = "SoftwareKey"
KIND_AUTOSTART = "Autostart"
KIND_TASK = "ScheduledTask"
REGISTRY_KINDS = (KIND_REGISTRY, KIND_SOFTWARE_KEY, KIND_AUTOSTART, KIND_TASK)
KIND_LABELS = {
    KIND_FOLDER: "Folder",
    KIND_EXECUTABLE: "Executable",
    KIND_INSTALLER: "Downloaded installer",
    KIND_REGISTRY: "Registry entry",
    KIND_SOFTWARE_KEY: "Software hive key",
    KIND_AUTOSTART: "Autostart entry",
    KIND_TASK: "Scheduled task",
}


def plural(label: str) -> str:
    return label[:-1] + "ies" if label.endswith("entry") else label + "s"


MACHINE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass(frozen=True)
class Finding:
    product: str
    kind: str
    user: str
    indicator: str
    path: str


# --------------------------------------------------------------------------
# Debug logging (off unless the Debug log box is ticked)
# --------------------------------------------------------------------------

DEBUG_LOG_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "PUPFinder_debug.log"
)
SLOW_READ_SECONDS = 0.5

# Every scan and removal is appended here (one row per finding), so there is
# a running record of what was found where. Plain CSV, a few hundred bytes a row.
HISTORY_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "PUPFinder_history.csv"
)
HISTORY_COLUMNS = (
    "Time", "Computer", "ScannedBy", "Event",
    "Product", "Type", "User", "Indicator", "Path",
)


def append_history(machine: str, event: str, findings=(), note: str = "") -> Optional[str]:
    """Append rows to the history CSV. Returns an error message on failure.

    event is Detected / Clean / Incomplete / ScanFailed / Removed. A complete
    scan with nothing found still gets one Clean row, so every scan run is
    recorded. Incomplete means part of the machine could not be checked.
    """
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    by = os.environ.get("USERNAME", "")
    rows = [
        (stamp, machine, by, event, f.product, KIND_LABELS.get(f.kind, f.kind),
         f.user, f.indicator, f.path)
        for f in findings
    ] or [(stamp, machine, by, event, "", "", "", note, "")]
    try:
        new_file = not os.path.exists(HISTORY_FILE)
        with open(HISTORY_FILE, "a", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            if new_file:
                writer.writerow(HISTORY_COLUMNS)
            writer.writerows(rows)
    except OSError as error:
        log.debug("Could not write history file", exc_info=True)
        return str(error)
    return None

log = logging.getLogger("pupfinder")
log.propagate = False
log.setLevel(logging.WARNING)

# Appended to remote scripts in debug mode so errors hidden by
# -ErrorAction SilentlyContinue come back after the normal output.
DEBUG_MARKER = "<<<PUPFINDER-DEBUG>>>"
DEBUG_TAIL = f"""
Write-Output '{DEBUG_MARKER}'
$Error | Select-Object -First 50 | ForEach-Object {{ Write-Output ([string]$_) }}
"""


def set_debug(enabled: bool) -> None:
    """Start a fresh debug log file, or turn logging off."""
    for handler in list(log.handlers):
        log.removeHandler(handler)
        handler.close()
    if not enabled:
        log.setLevel(logging.WARNING)
        return
    handler = logging.FileHandler(DEBUG_LOG_FILE, mode="w", encoding="utf-8")
    handler.setFormatter(logging.Formatter(
        "%(asctime)s.%(msecs)03d [%(threadName)s] %(message)s", "%H:%M:%S"
    ))
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)


def debugging() -> bool:
    return log.isEnabledFor(logging.DEBUG)


# --------------------------------------------------------------------------
# Scanning (no UI code below this line until the app class)
# --------------------------------------------------------------------------

def normalize_machine(value: str) -> str:
    machine = value.strip().lstrip("\\")
    if not MACHINE_PATTERN.match(machine):
        raise ValueError("Enter only a hostname or IPv4 address.")
    return machine


def ps_quote(text: str) -> str:
    """Escape text for a single-quoted PowerShell string."""
    return text.replace("'", "''")


def run_remote_ps(machine: str, script: str, timeout: int, label: str = "remote"):
    debug = debugging()
    if debug:
        script += DEBUG_TAIL
    command = (
        f"Invoke-Command -ComputerName '{ps_quote(machine)}' "
        f"-ScriptBlock {{{script}}}"
    )
    started = time.monotonic()
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as error:
        log.debug("WinRM %s FAILED after %.1fs (timeout %ss): %r",
                  label, time.monotonic() - started, timeout, error)
        raise
    if not debug:
        return completed

    stdout, _, remote_errors = completed.stdout.partition(DEBUG_MARKER)
    completed.stdout = stdout
    log.debug("WinRM %s finished in %.1fs: exit code %s, %d bytes of output",
              label, time.monotonic() - started, completed.returncode,
              len(stdout.strip()))
    if completed.stderr.strip():
        log.debug("WinRM %s stderr:%s%s", label, NL, completed.stderr.strip())
    errors = [line for line in remote_errors.splitlines() if line.strip()]
    if errors:
        log.debug("WinRM %s remote errors (normally hidden, up to 50):%s%s",
                  label, NL, NL.join(f"    {e}" for e in errors))
    return completed


def is_junction(entry: os.DirEntry) -> bool:
    """True for directory junctions such as the legacy "My Music" link."""
    info = entry.stat(follow_symlinks=False)
    return getattr(info, "st_reparse_tag", 0) == 0xA0000003  # mount point tag


def list_dir(
    root: str, errors: Optional[list[str]] = None
) -> Optional[tuple[list[os.DirEntry], list[os.DirEntry]]]:
    """Return (dirs, files) in one directory read, or None if unreadable.

    A folder that exists but cannot be read is added to errors, so the scan
    can be reported as incomplete. A missing folder is not an error.

    One scandir call replaces separate exists() / is_dir() checks, which
    matters because every check is a network round trip over SMB.
    """
    dirs: list[os.DirEntry] = []
    files: list[os.DirEntry] = []
    started = time.monotonic()
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if not is_junction(entry):
                            dirs.append(entry)
                    elif entry.is_file(follow_symlinks=False):
                        files.append(entry)
                except OSError:
                    continue
    except OSError as error:
        log.debug("Cannot read %s: %s", root, error)
        if errors is not None and not isinstance(error, FileNotFoundError):
            errors.append(f"{root}: {error.strerror or error}")
        return None
    elapsed = time.monotonic() - started
    if elapsed >= SLOW_READ_SECONDS:
        log.debug("Slow read (%.1fs, %d entries): %s",
                  elapsed, len(dirs) + len(files), root)
    return dirs, files


def find_files(
    root: str, product: Product, errors: Optional[list[str]] = None
) -> Iterator[str]:
    """Yield paths under root whose file name matches the product's executables."""
    stack = [root]
    while stack:
        listing = list_dir(stack.pop(), errors)
        if listing is None:
            continue
        dirs, files = listing
        for entry in files:
            if product.matches_executable(entry.name):
                yield entry.path
        stack.extend(
            d.path for d in dirs if d.name.casefold() not in DEFS.skip_walk_dirs
        )


def scan_profile(user: str, profile_path: str):
    """Scan one user profile. Returns (findings, details, locations_scanned)."""
    findings: list[Finding] = []
    details = [f"PROFILE: {user}"]
    errors: list[str] = []
    scanned = 0
    started = time.monotonic()
    log.debug("Profile %s: started", user)

    for relative in DEFS.appdata_locations:
        root = os.path.join(profile_path, relative)
        listing = list_dir(root, errors)
        if listing is None:
            if not errors or not errors[-1].startswith(f"{root}: "):
                details.append(f"  NOT PRESENT: {root}")
            continue
        scanned += 1
        details.append(f"  SCANNED: {root}")

        for folder in listing[0]:
            product = next(
                (p for p in DEFS.products if p.matches_folder(folder.name)), None
            )
            if not product:
                continue
            findings.append(
                Finding(product.name, KIND_FOLDER, user, folder.name, folder.path)
            )
            details.append(f"    FOUND FOLDER: {folder.path}")
            for exe in find_files(folder.path, product, errors):
                findings.append(
                    Finding(product.name, KIND_EXECUTABLE, user,
                            os.path.basename(exe), exe)
                )
                details.append(f"    FOUND EXECUTABLE: {exe}")

    candidate_files: list[os.DirEntry] = []
    for relative in ("Downloads", *DEFS.extra_download_dirs):
        top = os.path.join(profile_path, relative)
        listing = list_dir(top, errors)
        if listing is None:
            if not errors or not errors[-1].startswith(f"{top}: "):
                details.append(f"  NOT PRESENT: {top}")
            continue

        scanned += 1
        details.append(f"  SCANNED: {top}")
        candidate_files.extend(listing[1])
        for subfolder in listing[0]:
            scanned += 1
            details.append(f"  SCANNED ONE LEVEL: {subfolder.path}")
            sub_listing = list_dir(subfolder.path, errors)
            if sub_listing:
                candidate_files.extend(sub_listing[1])

    for entry in candidate_files:
        product = next(
            (p for p in DEFS.products if p.matches_installer(entry.name)), None
        )
        if product:
            findings.append(
                Finding(product.name, KIND_INSTALLER, user, entry.name, entry.path)
            )
            details.append(f"    FOUND INSTALLER: {entry.path}")

    details.extend(f"  NOT SCANNED: {error}" for error in errors)
    log.debug("Profile %s: finished in %.1fs, %d locations, %d findings",
              user, time.monotonic() - started, scanned, len(findings))
    return findings, details, scanned


# One remote call covers the registry, Run keys and scheduled tasks; each
# section is wrapped in try/catch so a failure only loses that section.
# Rows are pre-filtered remotely with the definitions' registry patterns so
# only likely matches cross the network; Python still does the final match.
REMOTE_SCRIPT = r"""
$patterns = @(__PATTERNS__)
function Test-Pup([string]$text) {
    $folded = $text.ToLowerInvariant()
    foreach ($p in $patterns) { if ($folded.Contains($p)) { return $true } }
    return $false
}
function Get-Section([scriptblock]$Collect, [scriptblock]$Text) {
    try {
        $all = @(& $Collect)
        @{ Count = $all.Count; Items = @($all | Where-Object { Test-Pup (& $Text $_) }); Error = '' }
    } catch {
        @{ Count = 0; Items = @(); Error = [string]$_ }
    }
}

# HKEY_USERS only holds hives of users who are logged on, so keys under a
# logged-off user's HKCU\Software (e.g. Wavesor) would be missed. Load each
# missing NTUSER.DAT under a temporary name; they are unloaded at the end.
$hiveUsers = @{}
$mounted = [System.Collections.Generic.List[string]]::new()
$hiveNotes = [System.Collections.Generic.List[string]]::new()
Get-ChildItem 'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList' -ErrorAction SilentlyContinue |
    ForEach-Object {
        $sid = [string]$_.PSChildName
        $profilePath = [string]$_.GetValue('ProfileImagePath')
        if ($sid -notmatch '^S-1-(5-21|12-1)-' -or -not $profilePath) { return }
        $user = Split-Path $profilePath -Leaf
        $hiveUsers[$sid] = $user
        if (Test-Path -LiteralPath "Registry::HKEY_USERS\$sid") {
            $hiveNotes.Add("$user : already loaded (logged on)")
            return
        }
        $hiveFile = Join-Path $profilePath 'NTUSER.DAT'
        if (-not (Test-Path -LiteralPath $hiveFile)) {
            $hiveNotes.Add("$user : no NTUSER.DAT, skipped")
            return
        }
        $mount = "PUPFinder_$sid"
        & reg.exe load "HKU\$mount" "$hiveFile" 2>&1 | Out-Null
        if ($LASTEXITCODE -eq 0) {
            $mounted.Add($mount)
            $hiveUsers[$mount] = $user
            $hiveNotes.Add("$user : loaded for this scan")
        } else {
            $hiveNotes.Add("$user : could not load hive (in use?)")
        }
    }

# User who owns a registry path, plus the path with the temporary mount
# name swapped back to the real SID so it matches what regedit shows.
function Get-HiveInfo([string]$psPath) {
    $path = $psPath -replace '^.*?::', ''
    if ($path -match '^HKEY_USERS\\([^\\]+)') {
        $key = $Matches[1]
        $user = $hiveUsers[$key]
        if (-not $user) { $user = $key }
        $sid = $key -replace '^PUPFinder_', ''
        $path = 'HKEY_USERS\' + $sid + $path.Substring(11 + $key.Length)
        return @{ User = $user; Path = $path }
    }
    @{ User = 'Machine'; Path = $path }
}

$result = [ordered]@{}
$result.Hives = @($hiveNotes)
try {

$result.Uninstall = Get-Section {
    $paths = @(
        'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'Registry::HKEY_USERS\*\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
    )
    foreach ($path in $paths) {
        Get-ItemProperty -Path $path -ErrorAction SilentlyContinue |
            Where-Object { $_.DisplayName } |
            ForEach-Object {
                $hive = Get-HiveInfo ([string]$_.PSPath)
                [PSCustomObject]@{
                    DisplayName = [string]$_.DisplayName
                    Publisher = [string]$_.Publisher
                    InstallLocation = [string]$_.InstallLocation
                    UninstallString = [string]$_.UninstallString
                    RegistryPath = $hive.Path
                    User = $hive.User
                }
            }
    }
} { param($e) "$($e.DisplayName) $($e.Publisher) $($e.InstallLocation) $($e.UninstallString)" }

# Vendor keys written straight into the Software hive (no Uninstall entry).
$result.Software = Get-Section {
    $roots = @(
        'Registry::HKEY_LOCAL_MACHINE\SOFTWARE',
        'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node',
        'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\Clients\StartMenuInternet',
        'Registry::HKEY_USERS\*\SOFTWARE',
        'Registry::HKEY_USERS\*\SOFTWARE\Clients\StartMenuInternet'
    )
    # Get-Item on "<root>\*", not Get-ChildItem on <root>: when the root has a
    # wildcard (HKEY_USERS\*\SOFTWARE) Get-ChildItem returns the SOFTWARE keys
    # themselves rather than the vendor keys inside them.
    foreach ($root in $roots) {
        Get-Item -Path "$root\*" -ErrorAction SilentlyContinue |
            ForEach-Object {
                $hive = Get-HiveInfo ([string]$_.PSPath)
                [PSCustomObject]@{
                    DisplayName = [string]$_.PSChildName
                    RegistryPath = $hive.Path
                    User = $hive.User
                }
            }
    }
} { param($e) "\$($e.DisplayName)\" }

$result.Autostart = Get-Section {
    foreach ($hive in @('HKEY_LOCAL_MACHINE\SOFTWARE', 'HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node', 'HKEY_USERS\*\SOFTWARE')) {
        foreach ($leaf in @('Run', 'RunOnce')) {
            Get-Item -Path "Registry::$hive\Microsoft\Windows\CurrentVersion\$leaf" -ErrorAction SilentlyContinue |
                ForEach-Object {
                    $key = $_
                    $hiveInfo = Get-HiveInfo ([string]$key.PSPath)
                    foreach ($name in $key.GetValueNames()) {
                        [PSCustomObject]@{
                            Name = [string]$name
                            Data = [string]$key.GetValue($name)
                            RegistryPath = $hiveInfo.Path + ' [' + $name + ']'
                            User = $hiveInfo.User
                        }
                    }
                    $key.Close()
                }
        }
    }
} { param($e) "$($e.Name) $($e.Data)" }

$result.Tasks = Get-Section {
    Get-ScheduledTask -ErrorAction SilentlyContinue | ForEach-Object {
        $task = $_
        $actions = ($task.Actions | ForEach-Object { ([string]$_.Execute + ' ' + [string]$_.Arguments).Trim() }) -join ' ; '
        [PSCustomObject]@{
            TaskName = [string]$task.TaskName
            TaskPath = [string]$task.TaskPath
            Actions = [string]$actions
        }
    }
} { param($e) "$($e.TaskName) $($e.TaskPath) $($e.Actions)" }

} finally {
    # A hive left loaded would lock the user's NTUSER.DAT, so release every
    # open key handle and retry the unload a few times.
    $unloadFailed = [System.Collections.Generic.List[string]]::new()
    foreach ($mount in $mounted) {
        for ($try = 0; $try -lt 10; $try++) {
            [GC]::Collect()
            [GC]::WaitForPendingFinalizers()
            & reg.exe unload "HKU\$mount" 2>&1 | Out-Null
            if ($LASTEXITCODE -eq 0) { break }
            Start-Sleep -Milliseconds 500
        }
        if ($LASTEXITCODE -ne 0) { $unloadFailed.Add($hiveUsers[$mount]) }
    }
    $result.UnloadFailed = @($unloadFailed)
}
$result | ConvertTo-Json -Compress -Depth 5
"""
REMOTE_TIMEOUT = 120


def build_remote_script() -> str:
    patterns = sorted({p for product in DEFS.products for p in product.registry_patterns})
    return REMOTE_SCRIPT.replace(
        "__PATTERNS__", ", ".join(f"'{ps_quote(p)}'" for p in patterns)
    )


def product_for_registry_text(text: str) -> Optional[str]:
    normalized = text.casefold()
    for product in DEFS.products:
        if any(pattern in normalized for pattern in product.registry_patterns):
            return product.name
    return None


def as_list(value) -> list[dict]:
    """ConvertTo-Json may send a lone item as an object instead of a list."""
    items = value if isinstance(value, list) else [value] if value else []
    return [item for item in items if isinstance(item, dict)]


def section_rows(section, details: list[str], label: str) -> list[dict]:
    """Return a section's matching rows, recording its count or error."""
    if not isinstance(section, dict):
        details.append(f"  {label}: NOT SCANNED: no data returned.")
        return []
    if section.get("Error"):
        details.append(f"  {label}: NOT SCANNED: {section['Error']}")
        return []
    details.append(f"  {label} inspected: {section.get('Count', 0)}")
    return as_list(section.get("Items"))


def row_user(entry: dict) -> str:
    return str(entry.get("User") or "Machine or loaded user hive")


def parse_registry(result: dict) -> tuple[list[Finding], list[str]]:
    details = ["REGISTRY SEARCH:"]
    findings = []
    hive_notes = [str(n) for n in (result.get("Hives") or []) if n]
    if hive_notes:
        details.append("  User hives:")
        details.extend(
            f"    NOT SCANNED: {note}" if "could not load hive" in note else f"    {note}"
            for note in hive_notes
        )
    for user in result.get("UnloadFailed") or []:
        details.append(
            f"  WARNING: could not unload {user}'s hive (HKU\\PUPFinder_<SID>). "
            "Reboot the machine or run 'reg unload' before that user logs on."
        )
    for entry in section_rows(result.get("Uninstall"), details, "Uninstall entries"):
        get = lambda key: str(entry.get(key) or "")  # noqa: E731
        display_name = get("DisplayName")
        install_location = get("InstallLocation")
        uninstall_string = get("UninstallString")
        registry_path = get("RegistryPath")
        product_name = product_for_registry_text(" ".join(
            (display_name, get("Publisher"), install_location, uninstall_string)
        ))
        if not product_name:
            continue
        findings.append(Finding(
            product_name, KIND_REGISTRY, row_user(entry),
            display_name or "Matched uninstall entry", registry_path,
        ))
        details.append(f"  FOUND REGISTRY: {display_name} | {registry_path}")
        if install_location:
            details.append(f"    Install location: {install_location}")
        if uninstall_string:
            details.append(f"    Uninstall command: {uninstall_string}")

    for entry in section_rows(result.get("Software"), details, "Software hive keys"):
        display_name = str(entry.get("DisplayName") or "")
        registry_path = str(entry.get("RegistryPath") or "")
        # Wrapped in backslashes so patterns like \shift\ can match a key name.
        product_name = product_for_registry_text(f"\\{display_name}\\")
        if not product_name:
            continue
        findings.append(Finding(
            product_name, KIND_SOFTWARE_KEY, row_user(entry),
            display_name, registry_path,
        ))
        details.append(f"  FOUND SOFTWARE KEY: {display_name} | {registry_path}")

    if not findings and not any("NOT SCANNED" in d for d in details):
        details.append("  No matching PUP uninstall entries found.")
    return findings, details


def parse_autostart(result: dict) -> tuple[list[Finding], list[str]]:
    details = ["AUTOSTART (RUN KEYS) SEARCH:"]
    findings = []
    for entry in section_rows(result.get("Autostart"), details, "Run entries"):
        name = str(entry.get("Name") or "")
        data = str(entry.get("Data") or "")
        path = str(entry.get("RegistryPath") or "")
        product_name = product_for_registry_text(f"{name} {data}")
        if not product_name:
            continue
        findings.append(Finding(
            product_name, KIND_AUTOSTART, row_user(entry),
            name or "(Default)", path,
        ))
        details.append(f"  FOUND AUTOSTART: {name} | {path}")
        details.append(f"    Command: {data}")
    if not findings and not any("NOT SCANNED" in d for d in details):
        details.append("  No matching PUP autostart entries found.")
    return findings, details


def parse_tasks(result: dict) -> tuple[list[Finding], list[str]]:
    details = ["SCHEDULED TASK SEARCH:"]
    findings = []
    for entry in section_rows(result.get("Tasks"), details, "Scheduled tasks"):
        name = str(entry.get("TaskName") or "")
        task_path = str(entry.get("TaskPath") or "")
        actions = str(entry.get("Actions") or "")
        product_name = product_for_registry_text(f"{name} {task_path} {actions}")
        if not product_name:
            continue
        full_name = f"{task_path}{name}"
        findings.append(Finding(
            product_name, KIND_TASK, "Machine", name, full_name,
        ))
        details.append(f"  FOUND TASK: {full_name}")
        if actions:
            details.append(f"    Action: {actions}")
    if not findings and not any("NOT SCANNED" in d for d in details):
        details.append("  No matching PUP scheduled tasks found.")
    return findings, details


REMOTE_PARSERS = (parse_registry, parse_autostart, parse_tasks)


def scan_remote(machine: str) -> list[tuple[list[Finding], list[str]]]:
    """Run the combined remote script; returns (findings, details) per parser."""
    def failed(message: str):
        return [
            ([], [title, f"  NOT SCANNED: {message}"])
            for title in ("REGISTRY SEARCH:", "AUTOSTART (RUN KEYS) SEARCH:",
                          "SCHEDULED TASK SEARCH:")
        ]

    try:
        completed = run_remote_ps(
            machine, build_remote_script(), timeout=REMOTE_TIMEOUT, label="combined"
        )
    except subprocess.TimeoutExpired:
        return failed(f"timed out after {REMOTE_TIMEOUT} seconds.")
    except (OSError, subprocess.SubprocessError) as error:
        return failed(str(error))
    if completed.returncode != 0:
        return failed(completed.stderr.strip() or "WinRM command failed.")
    try:
        result = json.loads(completed.stdout.strip() or "null")
    except json.JSONDecodeError as error:
        return failed(f"response could not be parsed: {error}")
    if not isinstance(result, dict):
        return failed("no data returned.")
    return [parse(result) for parse in REMOTE_PARSERS]


def scan_machine(machine: str) -> tuple[list[Finding], list[str]]:
    global DEFS
    started = time.monotonic()
    log.debug("==== Scan of %s ====", machine)
    DEFS = load_definitions()
    log.debug("Definitions: %s (%d products, %d warnings)",
              DEFINITIONS_FILE, len(DEFS.products), len(DEFS.warnings))
    users_root = rf"\\{machine}\c$\Users"
    listing = list_dir(users_root)
    if listing is None:
        raise RuntimeError(
            f"Cannot access {users_root}. Confirm C$ access and permissions."
        )

    details = [f"Machine: {machine}", f"Users root: {users_root}"]
    details.append(
        # File name only: the full path can hold the analyst's user name.
        f"Definitions: {os.path.basename(DEFINITIONS_FILE)} "
        f"({len(DEFS.products)} products)"
    )
    details.extend(f"DEFINITIONS WARNING: {w}" for w in DEFS.warnings)
    details.append("")
    profiles = []
    for entry in sorted(listing[0], key=lambda e: e.name.casefold()):
        if entry.name.casefold() in SKIP_PROFILES:
            details.append(f"SKIPPED PROFILE: {entry.name}")
        else:
            profiles.append(entry)

    results: set[Finding] = set()
    locations_scanned = 0

    # Profiles and the registry query are all network-bound, so run them
    # side by side instead of one after another.
    with ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="scan") as pool:
        remote_future = pool.submit(scan_remote, machine)
        for findings, profile_details, scanned in pool.map(
            lambda e: scan_profile(e.name, e.path), profiles
        ):
            results.update(findings)
            details.extend(profile_details)
            locations_scanned += scanned
        (
            (registry_findings, registry_details),
            (autostart_findings, autostart_details),
            (task_findings, task_details),
        ) = remote_future.result()

    results.update(registry_findings)
    results.update(autostart_findings)
    results.update(task_findings)
    details.append("")
    details.extend(registry_details)
    details.append("")
    details.extend(autostart_details)
    details.append("")
    details.extend(task_details)

    ordered = sorted(results, key=lambda f: (
        f.user.casefold(), f.product.casefold(), f.kind.casefold(),
        f.path.casefold(),
    ))
    details.extend([
        "",
        f"Profiles scanned: {len(profiles)}",
        f"Locations scanned: {locations_scanned}",
        f"Artifacts discovered: {len(ordered)}",
        f"Registry findings: {len(registry_findings)}",
        f"Autostart findings: {len(autostart_findings)}",
        f"Scheduled task findings: {len(task_findings)}",
    ])
    log.debug("Scan of %s finished in %.1fs: %d profiles, %d findings",
              machine, time.monotonic() - started, len(profiles), len(ordered))
    return ordered, details


# --------------------------------------------------------------------------
# Removal
# --------------------------------------------------------------------------

def stop_product_processes(machine: str, unc_folders: list[str]) -> None:
    """Stop any remote process running from the given folders (one WinRM call)."""
    unc_prefix = rf"\\{machine}\c$"
    targets = [
        "C:" + folder[len(unc_prefix):].rstrip("\\") + "\\"
        for folder in unc_folders
        if folder.casefold().startswith(unc_prefix.casefold())
    ]
    if not targets:
        return

    target_list = ",".join(f"'{ps_quote(t)}'" for t in targets)
    script = (
        f"$targets = @({target_list}); "
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
        "Where-Object { $exe = $_.ExecutablePath; $exe -and "
        "($targets | Where-Object { $exe.StartsWith($_, "
        "[System.StringComparison]::OrdinalIgnoreCase) }) } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
        "-ErrorAction SilentlyContinue }"
    )
    try:
        run_remote_ps(machine, script, timeout=30, label="stop processes")
    except (OSError, subprocess.SubprocessError) as error:
        log.debug("Could not stop processes: %r", error)


def remove_tree(path: str) -> None:
    if not os.path.exists(path):
        return

    def clear_readonly(function, current_path, _error) -> None:
        os.chmod(current_path, stat.S_IWRITE)
        function(current_path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=clear_readonly)
    else:
        shutil.rmtree(path, onerror=clear_readonly)


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------

THEMES = {
    "light": {
        "bg": "#f4f5f7",
        "surface": "#ffffff",
        "border": "#d8dce1",
        "text": "#1f2328",
        "muted": "#667080",
        "accent": "#0f62c4",
        "accent_hover": "#0b4f9f",
        "danger": "#c62828",
        "danger_hover": "#a31f1f",
        "disabled_bg": "#c9ced5",
        "disabled_text": "#a0a7b0",
        "on_disabled": "#f4f5f7",
        "heading": "#eceef2",
        "heading_active": "#e1e4e9",
        "button_active": "#eef0f3",
        "log_muted": "#9aa1ab",
        "log_error": "#b26a00",
        "found": "#c62828",
        "tints": {
            KIND_FOLDER: "#fff4e0",
            KIND_EXECUTABLE: "#fdeaea",
            KIND_INSTALLER: "#e9f1ff",
            KIND_REGISTRY: "#eef0f3",
            KIND_SOFTWARE_KEY: "#e8f5ec",
            KIND_AUTOSTART: "#f3e8fb",
            KIND_TASK: "#fff9d6",
        },
    },
    "dark": {
        "bg": "#1b1d21",
        "surface": "#24272c",
        "border": "#3a3f46",
        "text": "#e6e8eb",
        "muted": "#9aa3ae",
        "accent": "#2f6fd0",
        "accent_hover": "#3d7fe0",
        "danger": "#c23b3b",
        "danger_hover": "#d64d4d",
        "disabled_bg": "#3a3f46",
        "disabled_text": "#6b727c",
        "on_disabled": "#8a919b",
        "heading": "#2d3137",
        "heading_active": "#363b42",
        "button_active": "#30343a",
        "log_muted": "#7d8590",
        "log_error": "#e0a040",
        "found": "#f07070",
        "tints": {
            KIND_FOLDER: "#3a2f1c",
            KIND_EXECUTABLE: "#3d2326",
            KIND_INSTALLER: "#1f2c42",
            KIND_REGISTRY: "#2c3036",
            KIND_SOFTWARE_KEY: "#1e3527",
            KIND_AUTOSTART: "#33243f",
            KIND_TASK: "#3a3520",
        },
    },
}

# Remembers the Dark mode choice between runs.
SETTINGS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "PUPFinder_settings.json"
)


def load_settings() -> dict:
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(settings: dict) -> None:
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as handle:
            json.dump(settings, handle, indent=2)
    except OSError:
        pass  # not worth interrupting the user over


def windows_prefers_dark() -> bool:
    """True when Windows is set to dark mode for apps."""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except (ImportError, OSError):
        return False
COLUMNS = (
    ("product", "Product", 150),
    ("kind", "Type", 150),
    ("user", "User", 130),
    ("indicator", "Indicator", 180),
    ("path", "Remote path", 560),
)


class PupFinderApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"Browser PUP Finder and Remover v{__version__}")
        self.geometry("1200x800")
        self.minsize(950, 620)

        self.findings: list[Finding] = []
        self.scanned_machine = ""  # machine the current results belong to
        self.scan_started = 0.0
        self.sort_state: tuple[str, bool] = ("", False)
        self.machine_var = tk.StringVar()
        self.status_var = tk.StringVar(
            value="Enter a remote machine name, then select Scan."
        )
        self.count_vars = {kind: tk.StringVar(value="0") for kind in KIND_LABELS}
        self.debug_var = tk.BooleanVar(value=False)
        self.settings = load_settings()
        dark = self.settings.get("dark_mode")
        if not isinstance(dark, bool):
            dark = windows_prefers_dark()  # first run: follow Windows
        self.dark_var = tk.BooleanVar(value=dark)

        self._setup_fonts()
        self._build_ui()
        self._apply_theme()

    # ----- styling ---------------------------------------------------------

    @property
    def colors(self) -> dict:
        return THEMES["dark" if self.dark_var.get() else "light"]

    def _toggle_dark(self) -> None:
        self.settings["dark_mode"] = self.dark_var.get()
        save_settings(self.settings)
        self._apply_theme()

    def _set_title_bar_dark(self, dark: bool) -> None:
        """Ask Windows 10/11 to draw this window's title bar dark (or light)."""
        try:
            import ctypes
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            value = ctypes.c_int(1 if dark else 0)
            for attribute in (20, 19):  # 19 on Windows 10 builds before 20H1
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)
                ) == 0:
                    break
        except Exception:
            pass

    def _setup_fonts(self) -> None:
        family = "Segoe UI" if os.name == "nt" else "Helvetica"
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            tkfont.nametofont(name).configure(family=family, size=10)
        self.bold_font = tkfont.Font(family=family, size=10, weight="bold")
        self.title_font = tkfont.Font(family=family, size=16, weight="bold")
        self.mono_font = tkfont.Font(
            family="Consolas" if os.name == "nt" else "Menlo", size=9
        )
        ttk.Style(self).theme_use("clam")

    def _apply_theme(self) -> None:
        """Style every widget from the current palette. Safe to call again."""
        c = self.colors
        self.configure(background=c["bg"])
        style = ttk.Style(self)
        style.configure(
            ".", background=c["bg"], foreground=c["text"],
            bordercolor=c["border"], focuscolor=c["accent"],
            troughcolor=c["bg"], selectbackground=c["accent"],
            selectforeground="white", insertcolor=c["text"],
        )
        style.map(".", background=[("disabled", c["bg"]), ("active", c["bg"])],
                  foreground=[("disabled", c["disabled_text"])])
        style.configure(
            "TCheckbutton", background=c["bg"], foreground=c["text"],
            indicatorbackground=c["surface"], indicatorforeground=c["text"],
            upperbordercolor=c["border"], lowerbordercolor=c["border"],
        )
        style.map(
            "TCheckbutton",
            background=[("active", c["bg"])],
            indicatorbackground=[("pressed", c["heading"]), ("active", c["surface"])],
        )
        style.configure("TFrame", background=c["bg"])
        style.configure("Card.TFrame", background=c["surface"])
        style.configure("TLabel", background=c["bg"])
        style.configure("Card.TLabel", background=c["surface"])
        style.configure("Title.TLabel", font=self.title_font)
        style.configure("Muted.TLabel", foreground=c["muted"])
        style.configure(
            "CardMuted.TLabel", background=c["surface"], foreground=c["muted"]
        )
        style.configure(
            "Section.TLabel", background=c["surface"], font=self.bold_font
        )

        flat = dict(lightcolor=c["surface"], darkcolor=c["surface"])
        style.configure(
            "TButton", padding=(14, 6), background=c["surface"],
            bordercolor=c["border"], relief="flat", **flat,
        )
        style.map(
            "TButton",
            background=[("disabled", c["bg"]), ("active", c["button_active"])],
            foreground=[("disabled", c["disabled_text"])],
        )
        for name, color, hover in (
            ("Accent", c["accent"], c["accent_hover"]),
            ("Danger", c["danger"], c["danger_hover"]),
        ):
            style.configure(
                f"{name}.TButton", background=color, foreground="white",
                bordercolor=color, lightcolor=color, darkcolor=color,
                font=self.bold_font,
            )
            states = [("disabled", c["disabled_bg"]), ("active", hover)]
            style.map(
                f"{name}.TButton", background=states, bordercolor=states,
                lightcolor=states, darkcolor=states,
                foreground=[("disabled", c["on_disabled"])],
            )

        style.configure(
            "TEntry", fieldbackground=c["surface"], foreground=c["text"],
            insertcolor=c["text"], padding=6, bordercolor=c["border"], **flat,
        )
        style.map(
            "TEntry",
            bordercolor=[("focus", c["accent"])],
            lightcolor=[("focus", c["accent"])],
        )

        style.configure(
            "Treeview", background=c["surface"], fieldbackground=c["surface"],
            foreground=c["text"], rowheight=26, bordercolor=c["border"], **flat,
        )
        style.map(
            "Treeview",
            background=[("selected", c["accent"])],
            foreground=[("selected", "white")],
        )
        style.configure(
            "Treeview.Heading", background=c["heading"], font=self.bold_font,
            relief="flat", padding=(8, 6), bordercolor=c["border"],
            lightcolor=c["heading"], darkcolor=c["heading"],
        )
        style.map("Treeview.Heading", background=[("active", c["heading_active"])])

        style.configure(
            "Horizontal.TProgressbar", background=c["accent"],
            troughcolor=c["heading"], bordercolor=c["heading"],
            lightcolor=c["accent"], darkcolor=c["accent"], thickness=6,
        )
        style.configure("TPanedwindow", background=c["bg"])
        # Hide the grip marks. Tk 8.6 calls the option gripcount, Tk 9 gripsize.
        no_grip = dict(gripcount=0, gripsize=0)
        style.configure("Sash", sashthickness=8, **no_grip)
        for orient in ("Vertical", "Horizontal"):
            style.configure(
                f"{orient}.TScrollbar", background=c["heading"],
                troughcolor=c["surface"], bordercolor=c["surface"],
                arrowcolor=c["muted"], **no_grip, **flat,
            )
            style.map(
                f"{orient}.TScrollbar",
                background=[("active", c["heading_active"])],
            )

        for kind, tint in c["tints"].items():
            style.configure(
                f"Chip{kind}.TLabel", background=tint, padding=(12, 5)
            )

        # Plain tk widgets and tree row tints are not covered by ttk styles.
        for kind, tint in c["tints"].items():
            self.tree.tag_configure(kind, background=tint, foreground=c["text"])
        self.details.configure(
            background=c["surface"], foreground=c["text"],
            insertbackground=c["text"], selectbackground=c["accent"],
            selectforeground="white",
        )
        self.details.tag_configure("found", foreground=c["found"])
        self.details.tag_configure("muted", foreground=c["log_muted"])
        self.details.tag_configure("error", foreground=c["log_error"])
        self.menu.configure(
            background=c["surface"], foreground=c["text"],
            activebackground=c["accent"], activeforeground="white",
            disabledforeground=c["disabled_text"], relief="flat", borderwidth=1,
        )
        self._set_title_bar_dark(self.dark_var.get())

    # ----- layout ----------------------------------------------------------

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=(18, 14, 18, 12))
        outer.pack(fill=tk.BOTH, expand=True)

        # Header
        ttk.Label(
            outer, text="Browser PUP Finder", style="Title.TLabel"
        ).pack(anchor=tk.W)
        subtitle = ttk.Label(
            outer,
            text=(
                "Searches every user profile, the registry, Run keys and scheduled "
                "tasks for the products listed in pup_definitions.txt. Edit that "
                "file and rescan to change what is found. Every scan is logged to "
                "PUPFinder_history.csv."
            ),
            style="Muted.TLabel",
        )
        subtitle.pack(fill=tk.X, pady=(2, 12))
        # Wrap to the window width instead of running off the edge.
        subtitle.bind(
            "<Configure>", lambda e: subtitle.configure(wraplength=e.width)
        )

        # Toolbar
        toolbar = ttk.Frame(outer)
        toolbar.pack(fill=tk.X)
        ttk.Label(toolbar, text="Remote machine").pack(side=tk.LEFT)
        self.machine_entry = ttk.Entry(
            toolbar, textvariable=self.machine_var, width=32
        )
        self.machine_entry.pack(side=tk.LEFT, padx=8)
        self.machine_entry.bind("<Return>", lambda _e: self.start_scan())

        self.scan_button = ttk.Button(
            toolbar, text="Scan", style="Accent.TButton",
            command=self.start_scan,
        )
        self.scan_button.pack(side=tk.LEFT)
        self.export_button = ttk.Button(
            toolbar, text="Export CSV", command=self.export_csv,
            state=tk.DISABLED,
        )
        self.export_button.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(
            toolbar, text="Open history", command=self.open_history,
        ).pack(side=tk.LEFT, padx=(8, 0))
        self.debug_check = ttk.Checkbutton(
            toolbar, text="Debug log", variable=self.debug_var,
            command=self._toggle_debug,
        )
        self.debug_check.pack(side=tk.LEFT, padx=(12, 0))
        ttk.Checkbutton(
            toolbar, text="Dark mode", variable=self.dark_var,
            command=self._toggle_dark,
        ).pack(side=tk.LEFT, padx=(12, 0))
        self.progress = ttk.Progressbar(
            toolbar, mode="indeterminate", length=180
        )

        # Summary chips
        chips = ttk.Frame(outer)
        chips.pack(fill=tk.X, pady=(12, 10))
        for kind, label in KIND_LABELS.items():
            chip = ttk.Frame(chips, style="Card.TFrame")
            chip.pack(side=tk.LEFT, padx=(0, 8))
            ttk.Label(
                chip, textvariable=self.count_vars[kind],
                style=f"Chip{kind}.TLabel", font=self.bold_font,
            ).pack(side=tk.LEFT)
            ttk.Label(
                chip, text=plural(label), style="Card.TLabel", padding=(8, 5, 12, 5)
            ).pack(side=tk.LEFT)

        # Footer, packed first so the results area can never push it off screen
        footer = ttk.Frame(outer)
        footer.pack(side=tk.BOTTOM, fill=tk.X, pady=(10, 0))
        ttk.Label(
            footer, textvariable=self.status_var, style="Muted.TLabel"
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.remove_button = ttk.Button(
            footer, text="Remove selected", style="Danger.TButton",
            command=self.remove_selected, state=tk.DISABLED,
        )
        self.remove_button.pack(side=tk.RIGHT)

        # Results and log, with a draggable divider
        panes = ttk.Panedwindow(outer, orient=tk.VERTICAL)
        panes.pack(fill=tk.BOTH, expand=True)
        panes.add(self._build_results(panes), weight=3)
        panes.add(self._build_details(panes), weight=1)

        self._build_context_menu()
        self.machine_entry.focus_set()

    def _card(self, parent, title: str, hint: str = "") -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=10)
        header = ttk.Frame(card, style="Card.TFrame")
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Label(header, text=title, style="Section.TLabel").pack(side=tk.LEFT)
        if hint:
            ttk.Label(header, text=hint, style="CardMuted.TLabel").pack(
                side=tk.RIGHT
            )
        card.rowconfigure(1, weight=1)
        card.columnconfigure(0, weight=1)
        return card

    def _build_results(self, parent) -> ttk.Frame:
        card = self._card(
            parent, "Detected artifacts",
            "Click a header to sort · Right-click for options",
        )
        self.tree = ttk.Treeview(
            card, columns=[c[0] for c in COLUMNS], show="headings",
            selectmode="extended",
        )
        for key, heading, width in COLUMNS:
            self.tree.heading(
                key, text=heading, anchor=tk.W,
                command=lambda k=key: self._sort_by(k),
            )
            self.tree.column(key, width=width, minwidth=80, anchor=tk.W)

        vsb = ttk.Scrollbar(card, orient=tk.VERTICAL, command=self.tree.yview)
        hsb = ttk.Scrollbar(card, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=1, column=0, sticky="nsew")
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")

        self.tree.bind("<Control-a>", self._select_all)
        self.tree.bind("<Delete>", lambda _e: self.remove_selected())
        self.tree.bind("<Double-1>", lambda _e: self._copy_paths())
        return card

    def _build_details(self, parent) -> ttk.Frame:
        card = self._card(parent, "Scan log")
        self.details = tk.Text(
            card, height=9, wrap="none", state=tk.DISABLED,
            font=self.mono_font, relief="flat", borderwidth=0,
            highlightthickness=0, padx=6, pady=4,
        )
        self.details.tag_configure(
            "error", font=(self.mono_font.actual("family"), 9, "bold")
        )
        self.details.tag_configure(
            "header", font=(self.mono_font.actual("family"), 9, "bold")
        )
        vsb = ttk.Scrollbar(card, orient=tk.VERTICAL, command=self.details.yview)
        hsb = ttk.Scrollbar(card, orient=tk.HORIZONTAL, command=self.details.xview)
        self.details.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.details.grid(row=1, column=0, sticky="nsew")
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")
        return card

    def _build_context_menu(self) -> None:
        self.menu = tk.Menu(self, tearoff=False)
        self.menu.add_command(label="Copy path(s)", command=self._copy_paths)
        self.menu.add_command(label="Open location", command=self._open_location)
        self.menu.add_separator()
        self.menu.add_command(label="Select all", command=self._select_all)
        self.menu.add_command(label="Remove selected…", command=self.remove_selected)

        def show(event) -> None:
            row = self.tree.identify_row(event.y)
            if row and row not in self.tree.selection():
                self.tree.selection_set(row)
            self.menu.tk_popup(event.x_root, event.y_root)

        self.tree.bind("<Button-3>", show)

    # ----- small helpers ---------------------------------------------------

    def _selected_findings(self) -> list[Finding]:
        return [self.findings[int(i)] for i in self.tree.selection()]

    def _select_all(self, _event=None) -> str:
        self.tree.selection_set(self.tree.get_children())
        return "break"

    def _copy_paths(self) -> None:
        selected = self._selected_findings()
        if selected:
            self.clipboard_clear()
            self.clipboard_append(NL.join(f.path for f in selected))
            self.status_var.set(f"Copied {len(selected)} path(s) to clipboard.")

    def _open_location(self) -> None:
        selected = [f for f in self._selected_findings() if f.kind not in REGISTRY_KINDS]
        if not selected or os.name != "nt":
            return
        finding = selected[0]
        target = finding.path if finding.kind == KIND_FOLDER else os.path.dirname(finding.path)
        try:
            os.startfile(target)  # type: ignore[attr-defined]
        except OSError as error:
            messagebox.showerror("Cannot open location", str(error))

    def _sort_by(self, column: str) -> None:
        reverse = self.sort_state == (column, False)
        self.sort_state = (column, reverse)
        rows = sorted(
            self.tree.get_children(),
            key=lambda iid: self.tree.set(iid, column).casefold(),
            reverse=reverse,
        )
        for index, iid in enumerate(rows):
            self.tree.move(iid, "", index)
        for key, heading, _ in COLUMNS:
            arrow = (" ▼" if reverse else " ▲") if key == column else ""
            self.tree.heading(key, text=heading + arrow)

    def set_details(self, lines: list[str]) -> None:
        args: list[str] = []
        for line in lines:
            args.extend((line + NL, self._line_tag(line)))
        self.details.configure(state=tk.NORMAL)
        self.details.delete("1.0", tk.END)
        if args:
            self.details.insert(tk.END, *args)
        self.details.configure(state=tk.DISABLED)

    @staticmethod
    def _line_tag(line: str) -> str:
        text = line.strip()
        if text.startswith("FOUND"):
            return "found"
        if text.startswith(("NOT PRESENT", "SKIPPED")):
            return "muted"
        if "NOT SCANNED" in text or "COULD NOT" in text or "FAILED" in text or "WARNING" in text:
            return "error"
        if text.startswith(("PROFILE:", "REGISTRY SEARCH", "AUTOSTART", "SCHEDULED TASK", "Machine:")):
            return "header"
        return ""

    def _update_counts(self, findings: list[Finding]) -> None:
        for kind, var in self.count_vars.items():
            var.set(str(sum(1 for f in findings if f.kind == kind)))

    def _set_busy(self, busy: bool) -> None:
        state = tk.DISABLED if busy else tk.NORMAL
        self.machine_entry.configure(state=state)
        self.scan_button.configure(state=state)
        self.configure(cursor="watch" if busy else "")
        if busy:
            self.export_button.configure(state=tk.DISABLED)
            self.remove_button.configure(state=tk.DISABLED)
            self.progress.pack(side=tk.RIGHT)
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.pack_forget()

    def _toggle_debug(self) -> None:
        enabled = self.debug_var.get()
        try:
            set_debug(enabled)
        except OSError as error:
            self.debug_var.set(False)
            messagebox.showerror(
                "Debug log unavailable",
                f"Could not create {DEBUG_LOG_FILE}:" + NL + str(error),
            )
            return
        self.status_var.set(
            f"Debug log on: {DEBUG_LOG_FILE}" if enabled else "Debug log off."
        )

    # ----- scanning --------------------------------------------------------

    def start_scan(self) -> None:
        try:
            machine = normalize_machine(self.machine_var.get())
        except ValueError as error:
            messagebox.showerror("Invalid machine name", str(error))
            return

        self.machine_var.set(machine)
        self.findings = []
        self.scanned_machine = ""
        self.tree.delete(*self.tree.get_children())
        self._update_counts([])
        self.set_details([f"Starting scan of {machine}..."])
        self._set_busy(True)
        self.status_var.set(f"Scanning {machine}...")
        self.scan_started = time.monotonic()
        threading.Thread(
            target=self._scan_worker, args=(machine,), daemon=True
        ).start()

    def _scan_worker(self, machine: str) -> None:
        try:
            findings, details = scan_machine(machine)
            self.after(0, self._scan_complete, machine, findings, details, None)
        except Exception as error:  # report anything to the UI
            log.debug("Scan crashed", exc_info=True)
            self.after(0, self._scan_complete, machine, [], [], str(error))

    def _scan_complete(self, machine, findings, details, error) -> None:
        self._set_busy(False)
        elapsed = time.monotonic() - self.scan_started
        if error:
            self.status_var.set("Scan failed.")
            lines = [f"SCAN FAILED: {error}"]
            if debugging():
                lines.append(f"Full traceback written to {DEBUG_LOG_FILE}")
            self.set_details(lines)
            append_history(machine, "ScanFailed", note=error)
            messagebox.showerror("Scan failed", error)
            return

        self.findings = findings
        self.scanned_machine = machine
        self.sort_state = ("", False)
        for key, heading, _ in COLUMNS:
            self.tree.heading(key, text=heading)
        if debugging():
            details = [*details, "", f"Debug log: {DEBUG_LOG_FILE}"]
        skipped = sum("NOT SCANNED" in line for line in details)
        history_error = None
        if findings:
            history_error = append_history(machine, "Detected", findings)
        if skipped:
            history_error = append_history(
                machine, "Incomplete", note=f"{skipped} item(s) not scanned"
            ) or history_error
        elif not findings:
            history_error = append_history(machine, "Clean")
        if history_error:
            details = [*details, "", f"HISTORY NOT SAVED: {history_error}"]
        self.set_details(details)
        self._update_counts(findings)
        for index, f in enumerate(findings):
            self.tree.insert(
                "", tk.END, iid=str(index), tags=(f.kind,),
                values=(f.product, KIND_LABELS[f.kind], f.user, f.indicator, f.path),
            )

        unload_warnings = [d.strip() for d in details if "could not unload" in d]
        if unload_warnings:
            messagebox.showwarning("User hive still loaded", NL.join(unload_warnings))

        if findings:
            self.status_var.set(
                f"Found {len(findings)} artifact(s) on {machine} in {elapsed:.1f}s."
            )
            self.export_button.configure(state=tk.NORMAL)
            self.remove_button.configure(state=tk.NORMAL)
        else:
            self.status_var.set(
                f"No browser PUP artifacts found on {machine} ({elapsed:.1f}s)."
            )
        if skipped:
            self.status_var.set(
                f"INCOMPLETE SCAN of {machine}: {len(findings)} artifact(s) found, "
                f"but {skipped} item(s) could not be checked. See the lines "
                "marked NOT SCANNED."
            )

    # ----- export ----------------------------------------------------------

    def export_csv(self) -> None:
        if not self.findings:
            return
        machine = self.scanned_machine
        output_path = filedialog.asksaveasfilename(
            title="Save findings locally",
            initialfile=f"{machine}-PUPFindings.csv",
            defaultextension=".csv",
            filetypes=(("CSV files", "*.csv"), ("All files", "*.*")),
        )
        if not output_path:
            return

        try:
            with open(output_path, "w", newline="", encoding="utf-8-sig") as handle:
                writer = csv.writer(handle)
                writer.writerow(
                    ("Computer", "User", "Product", "Type", "Indicator", "RemotePath")
                )
                writer.writerows(
                    (machine, f.user, f.product, f.kind, f.indicator, f.path)
                    for f in self.findings
                )
        except OSError as error:
            messagebox.showerror("Export failed", str(error))
            return
        self.status_var.set(f"CSV saved locally: {output_path}")

    def open_history(self) -> None:
        if not os.path.exists(HISTORY_FILE):
            messagebox.showinfo("No history yet", "Run a scan first.")
            return
        try:
            os.startfile(HISTORY_FILE)  # opens in Excel or the default CSV app
        except OSError as error:
            messagebox.showerror("Could not open history", f"{HISTORY_FILE}{NL}{error}")

    # ----- removal ---------------------------------------------------------

    def remove_selected(self) -> None:
        if str(self.remove_button.cget("state")) == tk.DISABLED:
            return
        selected = self._selected_findings()
        if not selected:
            messagebox.showinfo("Nothing selected", "Select artifacts first.")
            return

        if all(f.kind in REGISTRY_KINDS for f in selected):
            messagebox.showinfo(
                "Registry, autostart and task findings are report-only",
                "Registry, autostart and task entries are not removed by this tool. Review and "
                "remove manually if appropriate:" + NL + NL
                + NL.join(f"- {f.path}" for f in selected),
            )
            return

        # Selecting a folder or an executable removes every detected folder
        # for that product in that user's profile.
        groups = {
            (f.user, f.product) for f in selected
            if f.kind in (KIND_FOLDER, KIND_EXECUTABLE)
        }
        folders = sorted({
            f.path for f in self.findings
            if f.kind == KIND_FOLDER and (f.user, f.product) in groups
        })
        files = sorted({f.path for f in selected if f.kind == KIND_INSTALLER})

        if not folders and not files:
            messagebox.showerror(
                "Nothing removable",
                "Select a detected folder, executable, or downloaded installer. "
                "Registry, autostart and task findings are report-only.",
            )
            return

        machine = self.scanned_machine
        users_prefix = (rf"\\{machine}\c$\Users" + "\\").casefold()
        if any(not p.casefold().startswith(users_prefix) for p in folders + files):
            messagebox.showerror(
                "Safety check failed",
                "A selected path is outside the remote Users location.",
            )
            return

        lines = []
        if folders:
            lines.append("Folders and all contents:")
            lines.extend(f"- {p}" for p in folders)
        if files:
            if lines:
                lines.append("")
            lines.append("Downloaded installer files:")
            lines.extend(f"- {p}" for p in files)

        if not messagebox.askyesno(
            "Confirm removal",
            f"The following artifacts on {machine} will be permanently deleted:"
            + NL + NL + NL.join(lines) + NL + NL
            + "This action cannot be undone. Continue?",
            icon=messagebox.WARNING,
        ):
            return

        self._set_busy(True)
        self.status_var.set("Stopping running processes and removing artifacts...")
        threading.Thread(
            target=self._remove_worker, args=(machine, folders, files),
            daemon=True,
        ).start()

    def _remove_worker(self, machine: str, folders: list[str], files: list[str]) -> None:
        removed: list[str] = []
        errors: list[str] = []
        log.debug("==== Removal on %s: %d folders, %d files ====",
                  machine, len(folders), len(files))

        if folders:
            stop_product_processes(machine, folders)
        for folder in folders:
            try:
                remove_tree(folder)
                removed.append(folder)
                log.debug("Removed folder %s", folder)
            except Exception as error:
                log.debug("Could not remove %s", folder, exc_info=True)
                errors.append(f"{folder}: {error}")
        for file_path in files:
            try:
                os.remove(file_path)
                removed.append(file_path)
                log.debug("Removed file %s", file_path)
            except Exception as error:
                log.debug("Could not remove %s", file_path, exc_info=True)
                errors.append(f"{file_path}: {error}")

        self.after(0, self._remove_complete, removed, errors)

    def _remove_complete(self, removed: list[str], errors: list[str]) -> None:
        self._set_busy(False)
        if removed:
            removed_set = set(removed)
            append_history(self.scanned_machine, "Removed", [
                f for f in self.findings
                if f.path in removed_set
                or (f.kind == KIND_EXECUTABLE and any(
                    f.path.startswith(folder + "\\") for folder in removed_set))
            ])
        if errors:
            messagebox.showwarning(
                "Removal finished with problems",
                (f"Removed {len(removed)} item(s)." + NL + NL if removed else "")
                + "Could not remove:" + NL + NL + NL.join(errors),
            )
        elif removed:
            messagebox.showinfo(
                "Removal complete", "Removed:" + NL + NL + NL.join(removed)
            )
        self.machine_var.set(self.scanned_machine)
        self.start_scan()


def enable_high_dpi() -> None:
    """Make text crisp on high-DPI Windows displays."""
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def main() -> None:
    if os.name != "nt":
        raise SystemExit("This program requires Windows.")
    enable_high_dpi()
    PupFinderApp().mainloop()


if __name__ == "__main__":
    main()
