#!/usr/bihn/env python3
"""
Telegram PRoot VPS bot (premium UI, coloured buttons, force-join, referrals, admin panel)
Requires: Python 3.11.4+, Linux x86_64 host, python-telegram-bot >= 22.7

IMPORTANT:
- PRoot is not a security boundary or a real virtual machine.
- RAM/CPU values are allocation policy only unless host cgroups are configured.
- Disk values are not hard filesystem quotas.
- Do not expose this bot to untrusted users on a production host.
"""

import asyncio
import copy
import csv
import html
import io
import json
import logging
import logging.handlers
import os
import platform
import posixpath
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import quote

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


# ---------------------------------------------------------------------------
# CONFIG (was config.py) - keep this file private, never upload the token
# ---------------------------------------------------------------------------
class config:
    # Telegram VPS Bot Configuration
    # Keep this file private. Never upload your bot token to GitHub.

    # Get this from @BotFather on Telegram (or set the TELEGRAM_BOT_TOKEN env var).
    BOT_TOKEN = "9135948057:AAHWBV14_hw3nA_76l58gfiaITNxuzrHjO4"

    # Telegram numeric user IDs allowed to use /adminlist and /adminmanage.
    # Get your ID from @userinfobot.
    ADMIN_IDS = [
        8609127164
    ]

    # ONE fixed resource allocation for EVERY user's VPS.
    VPS_RESOURCES = {
        "ram_gb": 1,
        "cpu": 1, 
        "disk_gb": 10,
    }

    # Optional: premium custom-emoji icons on buttons.
    # Only render if the bot OWNER has Telegram Premium (or the bot has a Fragment username).
    # Coloured buttons (blue/green/red) work for everyone and need nothing here.
    # Keys used by the bot: deploy, info, terminal, manage.  Value = custom emoji ID.
    CUSTOM_EMOJI_IDS = {
        # "deploy": "5368324170671202286",
    }

    # IMPORTANT:
    # PRoot records/displays these allocations but does NOT enforce RAM/CPU limits
    # or a hard disk quota.


# ---------------------------------------------------------------------------
# DATABASE (was db.py) - SQLite storage for users, referrals, channels, settings
# ---------------------------------------------------------------------------
DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    user_id INTEGER PRIMARY KEY, name TEXT, username TEXT, referrer_id INTEGER,
    verified INTEGER DEFAULT 0, banned INTEGER DEFAULT 0, bonus INTEGER DEFAULT 0,
    joined_at TEXT);
CREATE TABLE IF NOT EXISTS channels(
    chat_id INTEGER PRIMARY KEY, title TEXT, username TEXT, link TEXT,
    mode TEXT DEFAULT 'normal', added_at TEXT);
CREATE TABLE IF NOT EXISTS join_requests(
    user_id INTEGER, chat_id INTEGER, ts TEXT, PRIMARY KEY(user_id, chat_id));
CREATE TABLE IF NOT EXISTS referrals(
    referred_id INTEGER PRIMARY KEY, referrer_id INTEGER, active INTEGER DEFAULT 1,
    created TEXT);
CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY, added_at TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""

DB_DEFAULTS = {
    "ref_needed": "5",      # verified referrals needed for a VPS
    "referral_on": "1",     # referral requirement for deploying
    "force_join": "1",      # force-join gate
    "auto_approve": "0",    # auto-approve join requests for request-mode channels
    "stop_on_leave": "1",   # stop a user's own VPS if they leave a required channel
    "maintenance": "0",     # only admins can use the bot
    "welcome_text": "",     # custom welcome text (empty = default)
    "banner_file_id": "",   # welcome banner photo file_id
    "vps_days": "0",        # default VPS lifetime in days for NEW VPS (0 = never expires)
    "auto_backup": "0",     # daily backup zip sent to admins
    "last_backup": "0",     # unix time of the last auto backup
}


def db_now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Database:
    def __init__(self, path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(DB_SCHEMA)
            self.conn.commit()

    def q(self, sql, args=(), one=False):
        with self.lock:
            cur = self.conn.execute(sql, args)
            rows = cur.fetchall()
            self.conn.commit()
        if one:
            return rows[0] if rows else None
        return rows

    # ---- settings
    def get_setting(self, key):
        row = self.q("SELECT value FROM settings WHERE key=?", (key,), one=True)
        return row["value"] if row else DB_DEFAULTS[key]

    def set_setting(self, key, value):
        self.q("INSERT INTO settings(key,value) VALUES(?,?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    # ---- users
    def upsert_user(self, uid, name, username, referrer=None):
        """Returns True if the user was newly created."""
        row = self.get_user(uid)
        if row:
            self.q("UPDATE users SET name=?, username=? WHERE user_id=?", (name, username, uid))
            return False
        if referrer is not None and (referrer == uid or not self.get_user(referrer)):
            referrer = None
        self.q("INSERT INTO users(user_id,name,username,referrer_id,joined_at) VALUES(?,?,?,?,?)",
               (uid, name, username, referrer, db_now()))
        return True

    def get_user(self, uid):
        return self.q("SELECT * FROM users WHERE user_id=?", (uid,), one=True)

    def find_user(self, text):
        text = text.strip().lstrip("@")
        if text.isdigit():
            return self.get_user(int(text))
        return self.q("SELECT * FROM users WHERE lower(username)=lower(?)", (text,), one=True)

    def set_verified(self, uid):
        self.q("UPDATE users SET verified=1 WHERE user_id=?", (uid,))

    def set_banned(self, uid, banned):
        self.q("UPDATE users SET banned=? WHERE user_id=?", (1 if banned else 0, uid))

    def add_bonus(self, uid, delta):
        self.q("UPDATE users SET bonus=MAX(0, bonus+?) WHERE user_id=?", (delta, uid))

    def all_user_ids(self):
        return [r["user_id"] for r in self.q("SELECT user_id FROM users WHERE banned=0")]

    # ---- referrals
    def get_referral(self, referred):
        return self.q("SELECT * FROM referrals WHERE referred_id=?", (referred,), one=True)

    def create_referral(self, referred, referrer):
        self.q("INSERT OR IGNORE INTO referrals(referred_id,referrer_id,active,created) VALUES(?,?,1,?)",
               (referred, referrer, db_now()))

    def set_referral_active(self, referred, active):
        self.q("UPDATE referrals SET active=? WHERE referred_id=?", (1 if active else 0, referred))

    def ref_count(self, uid):
        row = self.q("SELECT COUNT(*) c FROM referrals WHERE referrer_id=? AND active=1", (uid,), one=True)
        user = self.get_user(uid)
        return row["c"] + (user["bonus"] if user else 0)

    def list_referrals(self, referrer, limit=8):
        return self.q(
            "SELECT r.referred_id, r.active, u.name FROM referrals r "
            "LEFT JOIN users u ON u.user_id=r.referred_id "
            "WHERE r.referrer_id=? ORDER BY r.created DESC LIMIT ?", (referrer, limit))

    def top_referrers(self, limit=10):
        return self.q(
            "SELECT u.user_id, u.name, "
            "(SELECT COUNT(*) FROM referrals r WHERE r.referrer_id=u.user_id AND r.active=1) AS c "
            "FROM users u ORDER BY c DESC LIMIT ?", (limit,))

    # ---- channels
    def get_channels(self):
        return self.q("SELECT * FROM channels ORDER BY added_at")

    def get_channel(self, chat_id):
        return self.q("SELECT * FROM channels WHERE chat_id=?", (chat_id,), one=True)

    def add_channel(self, chat_id, title, username, link, mode="normal"):
        self.q("INSERT INTO channels(chat_id,title,username,link,mode,added_at) VALUES(?,?,?,?,?,?) "
               "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, username=excluded.username, "
               "link=excluded.link, mode=excluded.mode", (chat_id, title, username, link, mode, db_now()))

    def update_channel(self, chat_id, mode, link):
        self.q("UPDATE channels SET mode=?, link=? WHERE chat_id=?", (mode, link, chat_id))

    def remove_channel(self, chat_id):
        self.q("DELETE FROM channels WHERE chat_id=?", (chat_id,))
        self.q("DELETE FROM join_requests WHERE chat_id=?", (chat_id,))

    # ---- join requests
    def add_join_request(self, uid, chat_id):
        self.q("INSERT OR REPLACE INTO join_requests(user_id,chat_id,ts) VALUES(?,?,?)",
               (uid, chat_id, db_now()))

    def has_join_request(self, uid, chat_id):
        return self.q("SELECT 1 FROM join_requests WHERE user_id=? AND chat_id=?",
                      (uid, chat_id), one=True) is not None

    def remove_join_request(self, uid, chat_id):
        self.q("DELETE FROM join_requests WHERE user_id=? AND chat_id=?", (uid, chat_id))

    # ---- panel admins (owners stay in config.ADMIN_IDS)
    def add_admin(self, uid):
        self.q("INSERT OR IGNORE INTO admins(user_id,added_at) VALUES(?,?)", (uid, db_now()))

    def remove_admin(self, uid):
        self.q("DELETE FROM admins WHERE user_id=?", (uid,))

    def list_admins(self):
        return self.q("SELECT * FROM admins ORDER BY added_at")

    # ---- user deletion
    def delete_user(self, uid):
        self.q("DELETE FROM referrals WHERE referred_id=? OR referrer_id=?", (uid, uid))
        self.q("UPDATE users SET referrer_id=NULL WHERE referrer_id=?", (uid,))
        self.q("DELETE FROM join_requests WHERE user_id=?", (uid,))
        self.q("DELETE FROM users WHERE user_id=?", (uid,))

    # ---- stats
    def stats(self):
        def c(sql):
            return self.q(sql, one=True)[0]
        return {
            "users": c("SELECT COUNT(*) FROM users"),
            "verified": c("SELECT COUNT(*) FROM users WHERE verified=1"),
            "banned": c("SELECT COUNT(*) FROM users WHERE banned=1"),
            "referrals": c("SELECT COUNT(*) FROM referrals WHERE active=1"),
            "lost": c("SELECT COUNT(*) FROM referrals WHERE active=0"),
            "channels": c("SELECT COUNT(*) FROM channels"),
            "requests": c("SELECT COUNT(*) FROM join_requests"),
        }


# ---------------------------------------------------------------------------
# BOT (was bot.py)
# ---------------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("vps-bot")

VERSION = "3.1.0"
HOME = Path(__file__).resolve().parent
BIN_DIR = HOME / "bin"
VPS_DIR = HOME / "vps"
DOWNLOAD_DIR = HOME / "downloads"
CONFIG_FILE = HOME / "vps-data.json"
DB_FILE = HOME / "bot.db"
LOG_FILE = HOME / "bot.log"
try:  # rotating file log, shown in the admin panel (Logs)
    _fh = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
    logging.getLogger().addHandler(_fh)
except OSError:
    pass  # read-only folder: the Logs screen just says there is no file
PROOT = BIN_DIR / "proot"
ARCH = platform.machine().lower()
PROOT_URL = "https://proot.gitlab.io/proot/bin/proot"

OS_LIST = {
    "ubuntu-24.04": {
        "name": "Ubuntu 24.04 LTS",
        "url": "https://cloud-images.ubuntu.com/releases/server/server/24.04/release/ubuntu-24.04-server-cloudimg-amd64-root.tar.xz",
        "compression": "xz",
    },
    "ubuntu-22.04": {
        "name": "Ubuntu 22.04 LTS",
        "url": "https://cloud-images.ubuntu.com/releases/releases/22.04/release/ubuntu-22.04-server-cloudimg-amd64-root.tar.xz",
        "compression": "xz",
    },
    "debian-12": {
        "name": "Debian 12 Bookworm",
        "url": "https://github.com/debuerreotype/docker-debian-artifacts/raw/dist-amd64/bookworm/rootfs.tar.xz",
        "compression": "xz",
    },
    "debian-13": {
        "name": "Debian 13 Trixie",
        "url": "https://github.com/debuerreotype/docker-debian-artifacts/raw/dist-amd64/trixie/rootfs.tar.xz",
        "compression": "xz",
    },
    "alpine": {
        "name": "Alpine Linux",
        "url": "https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/x86_64/alpine-minirootfs-latest-x86_64.tar.gz",
        "compression": "gz",
    },
}
OS_EMOJI = {
    "ubuntu-24.04": "🟠", "ubuntu-22.04": "🟠",
    "debian-12": "🔴", "debian-13": "🔴", "alpine": "🏔",
}

DEFAULT_RESOLV = "nameserver 1.1.1.1\nnameserver 8.8.8.8\nnameserver 8.8.4.4\n"
DEPLOY_LOCK = asyncio.Lock()
TERMINAL_PROCESSES = {}  # vps_id -> asyncio.subprocess.Process
TERMINAL_URLS = {}       # vps_id -> sshx URL
TERMINAL_READERS = {}    # vps_id -> reader task
VPS_STATES = {}          # vps_id -> "running" | "stopped" | "installing"


DB = Database(DB_FILE)
EXTRA_ADMINS = {r["user_id"] for r in DB.list_admins()}  # admins added from the panel
BOT_START = time.time()
BG_TASKS = set()                 # background loops (expiry, auto backup)
RESTART = {"requested": False}   # set by the Restart button, handled in main()
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SSHX_URL_RE = re.compile(r"https://sshx\.io/s/[A-Za-z0-9]+(?:#[A-Za-z0-9_\-]+)?")
VALID_ID_RE = re.compile(r"^[0-9]{1,6}$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def initialize():
    for directory in (BIN_DIR, VPS_DIR, DOWNLOAD_DIR):
        directory.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        save_data({"version": VERSION, "instances": {}})
    if not PROOT.exists():
        try:
            install_proot()
        except Exception as exc:
            print(f"Warning: could not install PRoot at startup: {exc}")


def load_data():
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("instances"), dict):
            raise ValueError("Invalid VPS data file")
        return data
    except (OSError, json.JSONDecodeError, ValueError):
        return {"version": VERSION, "instances": {}}


def save_data(data):
    data["version"] = VERSION
    temp = CONFIG_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temp.replace(CONFIG_FILE)


def get_user_vps(user_id):
    instances = load_data()["instances"]
    for vps_id, info in instances.items():
        if str(info.get("owner_id")) == str(user_id):
            return vps_id, info
    return None, None


def get_vps(vps_id):
    instances = load_data()["instances"]
    return instances.get(str(vps_id))


def is_owner(user_id) -> bool:
    """Owners = config.ADMIN_IDS. Only they can manage admins, run commands, restart the bot."""
    return str(user_id) in {str(x) for x in getattr(config, "ADMIN_IDS", [])}


def is_admin(user_id) -> bool:
    if is_owner(user_id):
        return True
    try:
        return int(user_id) in EXTRA_ADMINS
    except (TypeError, ValueError):
        return False


def refresh_admins():
    EXTRA_ADMINS.clear()
    EXTRA_ADMINS.update(r["user_id"] for r in DB.list_admins())


def all_admin_ids():
    ids = set(EXTRA_ADMINS)
    for x in getattr(config, "ADMIN_IDS", []):
        try:
            ids.add(int(x))
        except (TypeError, ValueError):
            pass
    return sorted(ids)


def can_manage(user, vps_info) -> bool:
    """Admins can manage any VPS; users can only manage their own."""
    if is_admin(user.id):
        return True
    return vps_info and str(vps_info.get("owner_id")) == str(user.id)


def next_vps_id():
    used = []
    for item in VPS_DIR.iterdir():
        if item.is_dir() and item.name.isdigit():
            used.append(int(item.name))
    return str(max(used, default=0) + 1)


def clean_sshx_url(text: str) -> str | None:
    """Strip ANSI escapes and find a valid sshx.io session URL."""
    stripped = ANSI_RE.sub("", text)
    match = SSHX_URL_RE.search(stripped)
    return match.group(0) if match else None


def get_fixed_resources():
    """Return the one resource allocation configured for every VPS."""
    resources = getattr(config, "VPS_RESOURCES", None)
    if not isinstance(resources, dict):
        raise RuntimeError("VPS_RESOURCES is missing in the config class")
    result = {
        "ram_gb": int(resources["ram_gb"]),
        "cpu": int(resources["cpu"]),
        "disk_gb": int(resources["disk_gb"]),
    }
    if min(result.values()) <= 0:
        raise ValueError("RAM, CPU and Disk values must be positive.")
    return result


def download_file(url, destination):
    destination = Path(destination)
    temporary = destination.with_name(destination.name + ".part")
    request = urllib.request.Request(
        url, headers={"User-Agent": "Telegram-PRoot-VPS-Bot/2.1"}
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            with temporary.open("wb") as output:
                shutil.copyfileobj(response, output, length=1024 * 1024)
        if not temporary.exists() or temporary.stat().st_size == 0:
            raise RuntimeError("Downloaded root filesystem is empty.")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def install_proot():
    if ARCH not in ("x86_64", "amd64"):
        raise RuntimeError(f"Unsupported host architecture: {ARCH}")
    if PROOT.exists():
        try:
            PROOT.chmod(0o755)
            result = subprocess.run(
                [str(PROOT), "--version"],
                capture_output=True, text=True, timeout=15,
                env={**os.environ, "PROOT_NO_SECCOMP": "1"},
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
        PROOT.unlink(missing_ok=True)

    download_file(PROOT_URL, PROOT)
    PROOT.chmod(0o755)
    result = subprocess.run(
        [str(PROOT), "--version"],
        capture_output=True, text=True, timeout=15,
        env={**os.environ, "PROOT_NO_SECCOMP": "1"},
    )
    if result.returncode != 0:
        PROOT.unlink(missing_ok=True)
        raise RuntimeError("Downloaded PRoot binary failed verification.")


def safe_extract_rootfs(archive, destination, compression):
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("Python 3.11.4+ is required for safe tar extraction.")
    mode = "r:xz" if compression == "xz" else "r:gz"
    destination = Path(destination).resolve()

    def safe_filter(member, extraction_path):
        name = member.name
        if name.startswith("/"):
            raise tarfile.FilterError(f"Unsafe absolute archive path: {name}")
        normalized = posixpath.normpath(name)
        if normalized == ".." or normalized.startswith("../"):
            raise tarfile.FilterError(f"Path traversal in archive: {name}")
        if member.isdev() or member.isfifo():
            return None
        member = copy.copy(member)
        if member.issym() and member.linkname.startswith("/"):
            target = member.linkname.lstrip("/")
            parent = posixpath.dirname(member.name) or "."
            member.linkname = posixpath.relpath(target, parent)
        if member.islnk() and member.linkname.startswith("/"):
            member.linkname = member.linkname.lstrip("/")
        return tarfile.data_filter(member, str(destination))

    with tarfile.open(archive, mode) as tar:
        tar.extractall(path=destination, filter=safe_filter)


def write_resolv(rootfs):
    resolv = Path(rootfs) / "etc" / "resolv.conf"
    resolv.parent.mkdir(parents=True, exist_ok=True)
    if resolv.is_symlink():
        resolv.unlink()
    elif resolv.exists():
        resolv.chmod(0o644)
    resolv.write_text(DEFAULT_RESOLV, encoding="utf-8")


def create_vps_sync(vps_id, owner_id, os_key, resources, expires=None):
    os_info = OS_LIST[os_key]
    if expires is None:  # default lifetime from the admin panel (0 = never)
        days = vps_days()
        expires = int(time.time()) + days * 86400 if days > 0 else 0
    destination = VPS_DIR / vps_id
    archive = DOWNLOAD_DIR / f"{vps_id}.rootfs.tar"

    if destination.exists():
        raise RuntimeError("VPS directory already exists.")

    try:
        download_file(os_info["url"], archive)
        destination.mkdir(parents=True, exist_ok=False)
        safe_extract_rootfs(archive, destination, os_info["compression"])

        for directory in ("root", "tmp", "dev", "proc", "sys", "run", "etc"):
            (destination / directory).mkdir(parents=True, exist_ok=True)
        (destination / "tmp").chmod(0o1777)
        write_resolv(destination)

        metadata = {
            "id": vps_id,
            "owner_id": str(owner_id),
            "os": os_info["name"],
            "os_key": os_key,
            "resources": resources,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "expires": int(expires),
            "state": "installed",
        }
        (destination / ".vps-info.json").write_text(
            json.dumps(metadata, indent=2), encoding="utf-8"
        )
        data = load_data()
        data["instances"][vps_id] = metadata
        save_data(data)
        return metadata
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    finally:
        archive.unlink(missing_ok=True)


def rootfs_shell(vps_id):
    rootfs = VPS_DIR / vps_id
    if not rootfs.is_dir():
        raise RuntimeError("VPS files are missing.")
    shell = "/bin/bash" if (rootfs / "bin/bash").exists() else "/bin/sh"
    if not (rootfs / shell.lstrip("/")).exists():
        raise RuntimeError("No supported shell exists in this VPS.")
    return rootfs, shell


def proot_base_args(vps_id):
    rootfs, shell = rootfs_shell(vps_id)
    write_resolv(rootfs)
    args = [
        str(PROOT), "-0", "-r", str(rootfs),
        "-b", "/dev", "-b", "/proc", "-b", "/sys",
        "-b", "/etc/resolv.conf:/etc/resolv.conf",
        "-w", "/root",
    ]
    return args, shell


# ---------------------------------------------------------------------------
# Terminal lifecycle
# ---------------------------------------------------------------------------
def kill_vps_processes(vps_id, root_pid=None):
    """Kill the terminal's whole process tree AND any daemonised leftovers
    (they inherit the VPSBOT_VPS_ID marker from the environment)."""
    try:
        import psutil
    except ImportError:
        if root_pid:
            try:
                os.killpg(root_pid, signal.SIGKILL)
            except OSError:
                pass
        return 0
    victims = {}
    if root_pid:
        try:
            parent = psutil.Process(root_pid)
            for proc in parent.children(recursive=True) + [parent]:
                victims[proc.pid] = proc
        except psutil.NoSuchProcess:
            pass
    me = os.getpid()
    for proc in psutil.process_iter():
        if proc.pid == me:
            continue
        try:
            if proc.environ().get("VPSBOT_VPS_ID") == str(vps_id):
                victims[proc.pid] = proc
        except (psutil.Error, OSError):
            continue
    for proc in victims.values():
        try:
            proc.kill()
        except psutil.Error:
            pass
    return len(victims)


async def stop_terminal(vps_id):
    process = TERMINAL_PROCESSES.pop(vps_id, None)
    TERMINAL_URLS.pop(vps_id, None)
    reader = TERMINAL_READERS.pop(vps_id, None)
    await asyncio.to_thread(kill_vps_processes, vps_id, process.pid if process else None)
    if process and process.returncode is None:
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass
    if reader and not reader.done():
        reader.cancel()
    VPS_STATES[vps_id] = "stopped"


async def terminal_reader(vps_id, process):
    try:
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace")
            url = clean_sshx_url(text)
            if url:
                TERMINAL_URLS[vps_id] = url
    except asyncio.CancelledError:
        pass


async def start_terminal(vps_id):
    existing = TERMINAL_PROCESSES.get(vps_id)
    if existing and existing.returncode is None and TERMINAL_URLS.get(vps_id):
        VPS_STATES[vps_id] = "running"
        return TERMINAL_URLS[vps_id]

    await stop_terminal(vps_id)
    args, shell = proot_base_args(vps_id)
    command = "curl -sSf https://sshx.io/get | sh -s run"
    env = os.environ.copy()
    env.update({
        "HOME": "/root", "USER": "root", "LOGNAME": "root",
        "SHELL": shell, "TERM": "xterm-256color", "PROOT_NO_SECCOMP": "1",
        "VPSBOT_VPS_ID": str(vps_id),
    })
    process = await asyncio.create_subprocess_exec(
        *args, shell, "-lc", command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )
    TERMINAL_PROCESSES[vps_id] = process
    reader = asyncio.create_task(terminal_reader(vps_id, process))
    TERMINAL_READERS[vps_id] = reader
    VPS_STATES[vps_id] = "installing"

    for _ in range(180):
        await asyncio.sleep(0.5)
        url = TERMINAL_URLS.get(vps_id)
        if url:
            VPS_STATES[vps_id] = "running"
            return url
        if process.returncode is not None:
            break

    await stop_terminal(vps_id)
    raise RuntimeError(
        "SSHX did not return a session URL. Check that curl is installed in the guest "
        "and that the VPS has outbound internet access."
    )


# ---------------------------------------------------------------------------
# Premium UI helpers (coloured buttons via Bot API 9.4+ `style`)
# ---------------------------------------------------------------------------
PRIMARY, SUCCESS, DANGER = "primary", "success", "danger"  # blue / green / red
LINE = "━━━━━━━━━━━━━━━━━━"


def esc(value) -> str:
    return html.escape(str(value))


def mention(uid, name) -> str:
    return f'<a href="tg://user?id={uid}">{esc(name or uid)}</a>'


def btn(text, data=None, style=None, icon=None, url=None):
    """Coloured button. `icon` is an optional key in config.CUSTOM_EMOJI_IDS
    (custom-emoji icons only render if the bot owner has Telegram Premium)."""
    kwargs = {}
    if style:
        kwargs["style"] = style
    icon_id = (getattr(config, "CUSTOM_EMOJI_IDS", {}) or {}).get(icon)
    if icon_id:
        kwargs["icon_custom_emoji_id"] = str(icon_id)
    if url:
        return InlineKeyboardButton(text, url=url, **kwargs)
    return InlineKeyboardButton(text, callback_data=data, **kwargs)


def kb(rows):
    return InlineKeyboardMarkup(rows)


def panel(icon, title, body=""):
    text = f"{icon} <b>{esc(title)}</b>\n{LINE}"
    if body:
        text += f"\n{body}"
    return text


def S(key):
    return DB.get_setting(key)


def flag(key) -> bool:
    return S(key) == "1"


def need() -> int:
    try:
        return max(1, int(S("ref_needed")))
    except ValueError:
        return 5


def bar(n, k, width=10):
    filled = round(width * min(n, k) / k) if k else 0
    return "▰" * filled + "▱" * (width - filled)


def on_off(value) -> str:
    return "🟢 ON" if value else "🔴 OFF"


def state_badge(state):
    return {"running": "🟢 Running", "installing": "🟡 Installing"}.get(state, "🔴 Stopped")


def vps_locked(owner_id) -> bool:
    """A VPS is locked when its owner no longer has enough referral credits."""
    if is_admin(owner_id) or not flag("referral_on"):
        return False
    return DB.ref_count(owner_id) < need()


def vps_days() -> int:
    try:
        return max(0, int(S("vps_days")))
    except ValueError:
        return 0


def fmt_dur(sec) -> str:
    sec = int(max(0, sec))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h {m}m"
    return f"{h}h {m}m" if h else f"{m}m"


def expiry_line(info) -> str:
    exp = int(info.get("expires") or 0)
    if not exp:
        return ""
    left = exp - time.time()
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))
    return f"\n⏳ <b>Expires:</b> {when} ({fmt_dur(left) + ' left' if left > 0 else 'expired'})"


def vps_overview(vps_id, info, state):
    r = info.get("resources", {})
    owner = info.get("owner_id")
    if vps_locked(owner):
        status = f"🔒 Suspended (needs {need()} referrals)"
    else:
        status = state_badge(state)
    term = "🟢 Online" if TERMINAL_URLS.get(vps_id) else "⚫ Offline"
    return (
        f"🆔 <b>VPS ID:</b> <code>{esc(vps_id)}</code>\n"
        f"💿 <b>OS:</b> {esc(info.get('os', 'Unknown'))}\n"
        f"📅 <b>Created:</b> {esc(info.get('created', 'Unknown'))}\n"
        f"{LINE}\n"
        f"🧠 <b>RAM:</b> {esc(r.get('ram_gb', '?'))} GB\n"
        f"⚡ <b>CPU:</b> {esc(r.get('cpu', '?'))} cores\n"
        f"💾 <b>Disk:</b> {esc(r.get('disk_gb', '?'))} GB\n"
        f"{LINE}\n"
        f"📡 <b>Status:</b> {status}\n"
        f"🖥 <b>Terminal:</b> {term}"
        + expiry_line(info)
    )


# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------
def main_menu(user_id=None):
    rows = [
        [btn("🚀 Deploy VPS", "m:deploy", SUCCESS, "deploy")],
        [btn("📊 My VPS", "m:info", PRIMARY, "info"),
         btn("🖥 Terminal", "m:term", PRIMARY, "terminal")],
        [btn("⚙️ Manage", "m:manage", PRIMARY, "manage"),
         btn("🎁 Referral", "m:ref", PRIMARY, "referral")],
    ]
    if user_id is not None and is_admin(user_id):
        rows.append([btn("👑 Admin Panel", "A:home", PRIMARY)])
    return kb(rows)


def os_menu():
    rows, row = [], []
    for key, meta in OS_LIST.items():
        row.append(btn(f"{OS_EMOJI[key]} {meta['name']}", f"d:{key}", PRIMARY))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("⬅️ Back", "m:home", DANGER)])
    return kb(rows)


def manage_menu(vps_id, admin=False, owner=False):
    rows = [
        [btn("▶️ Start", f"v:start:{vps_id}", SUCCESS),
         btn("⏹ Stop", f"v:stop:{vps_id}", DANGER)],
        [btn("🔄 Restart", f"v:restart:{vps_id}", PRIMARY),
         btn("🔗 Terminal URL", f"v:url:{vps_id}", PRIMARY)],
        [btn("ℹ️ Info", f"v:info:{vps_id}", PRIMARY),
         btn("💿 Reinstall", f"c:reinstall:{vps_id}", DANGER)],
        [btn("🗑 Delete VPS", f"c:delete:{vps_id}", DANGER)],
        [btn("⬅️ Back", "m:home", PRIMARY)],
    ]
    if admin:  # admin-only extras sit above the Back button
        rows.insert(-1, [btn("⏳ +7d", f"A:xe:{vps_id}:7", SUCCESS),
                         btn("⏳ +30d", f"A:xe:{vps_id}:30", SUCCESS),
                         btn("♾ Never", f"A:xe:{vps_id}:0", PRIMARY)])
        if owner:
            rows.insert(-1, [btn("💻 Run command", f"A:rc:{vps_id}", PRIMARY)])
    return kb(rows)


def confirm_menu(action, vps_id):
    return kb([[
        btn("✅ Yes, confirm", f"y:{action}:{vps_id}", DANGER),
        btn("❌ Cancel", f"v:menu:{vps_id}", SUCCESS),
    ]])


def terminal_menu(vps_id, url):
    rows = []
    if url:
        rows.append([btn("🖥 Open Terminal", url=url, style=SUCCESS)])
    rows.append([btn("⚙️ Manage", f"v:menu:{vps_id}", PRIMARY),
                 btn("🏠 Home", "m:home", PRIMARY)])
    return kb(rows)


def back_home():
    return kb([[btn("🏠 Home", "m:home", PRIMARY)]])


# ---------------------------------------------------------------------------
# Message plumbing
# ---------------------------------------------------------------------------
async def show(update: Update, text, markup=None):
    """Edit the clicked message (button press) or send a new one (command)."""
    query = update.callback_query
    try:
        if query and query.message and query.message.photo:
            # Banner messages are photos and cannot be edited into text: replace them.
            try:
                await query.message.delete()
            except TelegramError:
                pass
            await query.message.chat.send_message(
                text, parse_mode=ParseMode.HTML, reply_markup=markup,
                disable_web_page_preview=True,
            )
        elif query and query.message:
            await query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup,
                disable_web_page_preview=True,
            )
        else:
            await update.effective_message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup,
                disable_web_page_preview=True,
            )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def notify(bot, user_id, text, markup=None):
    """Send a DM to a user; silently ignore users who blocked the bot."""
    try:
        await bot.send_message(user_id, text, parse_mode=ParseMode.HTML,
                               reply_markup=markup, disable_web_page_preview=True)
        return True
    except (Forbidden, BadRequest) as exc:
        log.info("could not notify %s: %s", user_id, exc)
    except TelegramError as exc:
        log.warning("notify failed for %s: %s", user_id, exc)
    return False


def private_only(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type == ChatType.PRIVATE)


async def deny_group(update: Update):
    msg = update.effective_message
    if msg:
        await msg.reply_text("🔒 Please use this bot in a private chat.")


# ---------------------------------------------------------------------------
# Force-join: membership checks
# ---------------------------------------------------------------------------
MEMBER_OK = {"creator", "administrator", "member"}
MEMBER_CACHE = {}  # user_id -> (timestamp, [missing channel dicts])
CACHE_TTL = 15


def member_status_ok(member) -> bool:
    if member.status in MEMBER_OK:
        return True
    return member.status == "restricted" and bool(getattr(member, "is_member", False))


async def in_channel(bot, ch, uid) -> bool:
    try:
        member = await bot.get_chat_member(ch["chat_id"], uid)
        if member_status_ok(member):
            return True
    except TelegramError as exc:
        # Fail open: a broken channel (bot removed, etc.) must not lock everyone out.
        log.warning("membership check failed for channel %s: %s", ch["chat_id"], exc)
        return True
    if ch["mode"] == "request" and DB.has_join_request(uid, ch["chat_id"]):
        return True
    return False


async def missing_channels(bot, uid, force=False):
    now = time.time()
    cached = MEMBER_CACHE.get(uid)
    if cached and not force and now - cached[0] < CACHE_TTL:
        return cached[1]
    channels = DB.get_channels()
    results = await asyncio.gather(*[in_channel(bot, ch, uid) for ch in channels])
    missing = [dict(ch) for ch, ok in zip(channels, results) if not ok]
    MEMBER_CACHE[uid] = (now, missing)
    return missing


def join_screen(missing):
    all_channels = DB.get_channels()
    missing_ids = {m["chat_id"] for m in missing}
    lines = []
    for ch in all_channels:
        mark = "❌" if ch["chat_id"] in missing_ids else "✅"
        tag = " <i>(request)</i>" if ch["mode"] == "request" else ""
        lines.append(f"{mark} {esc(ch['title'])}{tag}")
    text = panel("🔐", "Join required",
                 "Join all channels below to use this bot, then tap <b>Verify</b>.\n\n"
                 + "\n".join(lines))
    rows = []
    for ch in missing:
        icon = "🔒" if ch["mode"] == "request" else "📢"
        if ch.get("link"):
            rows.append([btn(f"{icon} Join {ch['title'][:28]}", url=ch["link"], style=PRIMARY)])
    rows.append([btn("✅ Verify", "verify", SUCCESS)])
    return text, kb(rows)


# ---------------------------------------------------------------------------
# Referrals: qualify, leave handling, VPS lock enforcement
# ---------------------------------------------------------------------------
def referral_link(bot, uid) -> str:
    return f"https://t.me/{bot.username}?start=ref_{uid}"


async def qualify(bot, uid):
    """User passed the force-join gate: count (or restore) their referral."""
    user = DB.get_user(uid)
    if not user:
        return
    if not user["verified"]:
        DB.set_verified(uid)
    referrer = user["referrer_id"]
    if not referrer:
        return
    ref = DB.get_referral(uid)
    if ref is None:
        DB.create_referral(uid, referrer)
        event = "new"
    elif not ref["active"]:
        DB.set_referral_active(uid, True)
        event = "restored"
    else:
        return
    n, k = DB.ref_count(referrer), need()
    head = ("🎉 <b>New referral!</b>" if event == "new" else "🔁 <b>Referral restored!</b>")
    text = (f"{head}\n{LINE}\n👤 {mention(uid, user['name'])} "
            f"{'joined through your link' if event == 'new' else 'rejoined the channels'}.\n\n"
            f"🎁 Referrals: <b>{n}/{k}</b>\n{bar(n, k)}")
    if n >= k and flag("referral_on") and not get_user_vps(referrer)[0]:
        text += "\n\n🚀 <b>You unlocked your VPS!</b> Tap Deploy."
    await notify(bot, referrer, text, kb([[btn("🎁 Referral", "m:ref", PRIMARY)]]))


async def enforce_lock(bot, owner_id, reason):
    """If the owner is below the referral requirement: kill their VPS and tell them."""
    if not flag("referral_on") or not vps_locked(owner_id):
        return
    vps_id, info = get_user_vps(owner_id)
    if not info:
        return
    was_active = vps_id in TERMINAL_PROCESSES or VPS_STATES.get(vps_id) in ("running", "installing")
    await stop_terminal(vps_id)
    n, k = DB.ref_count(owner_id), need()
    text = (f"🔴 <b>Your VPS #{esc(vps_id)} was stopped</b>\n{LINE}\n{reason}\n\n"
            f"🎁 Referrals: <b>{n}/{k}</b>\n{bar(n, k)}\n\n"
            + ("⚠️ Everything running inside it was killed.\n" if was_active else "")
            + f"Get <b>{k - n}</b> more referral(s) to unlock it again. Your files are safe.")
    await notify(bot, owner_id, text, kb([[btn("🎁 Referral", "m:ref", SUCCESS)]]))


async def handle_leave(context, user, ch):
    bot = context.bot
    uid = user.id
    record = DB.get_user(uid)
    if not record or is_admin(uid):
        return
    name = record["name"] or user.full_name

    # 1) referrer loses one credit
    ref = DB.get_referral(uid)
    if ref and ref["active"]:
        DB.set_referral_active(uid, False)
        referrer = ref["referrer_id"]
        n, k = DB.ref_count(referrer), need()
        await notify(bot, referrer,
                     f"⚠️ <b>Referral lost (-1)</b>\n{LINE}\n"
                     f"👤 {mention(uid, name)} left <b>{esc(ch['title'])}</b>.\n\n"
                     f"🎁 Referrals: <b>{n}/{k}</b>\n{bar(n, k)}")
        await enforce_lock(bot, referrer,
                           f"{mention(uid, name)} left <b>{esc(ch['title'])}</b>, "
                           "so your referral count dropped below the requirement.")

    # 2) the leaver themselves must rejoin
    note = ""
    if flag("stop_on_leave"):
        vps_id, info = get_user_vps(uid)
        if info:
            await stop_terminal(vps_id)
            note = f"\n\n🔴 Your VPS #{esc(vps_id)} was stopped. Rejoin and tap Start to run it again."
    missing = await missing_channels(bot, uid, force=True)
    text, markup = join_screen(missing or [ch])
    await notify(bot, uid, f"⚠️ You left <b>{esc(ch['title'])}</b>.{note}\n\n" + text, markup)


async def handle_rejoin(context, user):
    uid = user.id
    if not DB.get_user(uid) or is_admin(uid):
        return
    if not await missing_channels(context.bot, uid, force=True):
        await qualify(context.bot, uid)


# ---------------------------------------------------------------------------
# Gate: ban check + registration + force-join (runs before every user action)
# ---------------------------------------------------------------------------
async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE, referrer=None) -> bool:
    user = update.effective_user
    DB.upsert_user(user.id, user.full_name, user.username, referrer)
    record = DB.get_user(user.id)
    if record and record["banned"] and not is_admin(user.id):
        await show(update, panel("🚫", "Access denied", "You have been banned from using this bot."))
        return False
    if flag("maintenance") and not is_admin(user.id):
        await show(update, panel("🛠", "Under maintenance",
                                 "We are upgrading the bot. Please try again in a little while."))
        return False
    if is_admin(user.id):
        return True
    if not flag("force_join") or not DB.get_channels():
        await qualify(context.bot, user.id)
        return True
    missing = await missing_channels(context.bot, user.id)
    if missing:
        text, markup = join_screen(missing)
        await show(update, text, markup)
        return False
    await qualify(context.bot, user.id)
    return True


# ---------------------------------------------------------------------------
# User screens
# ---------------------------------------------------------------------------
def welcome_text(name=""):
    custom = S("welcome_text").strip()
    if custom:
        body = esc(custom).replace("{need}", str(need())).replace("{name}", esc(name))
        return panel("✨", "VPS Control Center", body)
    return panel("✨", "VPS Control Center",
                 "Deploy and manage your own Linux VPS right from Telegram.\n\n"
                 f"🎁 Invite <b>{need()}</b> friends to unlock your VPS.\n\n"
                 "Pick an option below 👇")


async def screen_home(update: Update):
    user = update.effective_user
    text = welcome_text(user.first_name or "")
    markup = main_menu(user.id)
    banner = S("banner_file_id")
    if banner:
        try:
            await update.effective_chat.send_photo(
                banner, caption=text[:1024], parse_mode=ParseMode.HTML, reply_markup=markup)
            query = update.callback_query
            if query and query.message:
                try:
                    await query.message.delete()
                except TelegramError:
                    pass
            return
        except TelegramError as exc:
            log.warning("banner failed, falling back to text: %s", exc)
    await show(update, text, markup)


def share_button(bot, uid):
    link = referral_link(bot, uid)
    text = "🚀 Get your own free Linux VPS on Telegram!"
    return btn("📤 Share link", url=f"https://t.me/share/url?url={quote(link)}&text={quote(text)}",
               style=SUCCESS)


async def screen_referral(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    n, k = DB.ref_count(uid), need()
    refs = DB.list_referrals(uid, 8)
    recent = "\n".join(
        f"{'✅' if r['active'] else '❌'} {esc(r['name'] or r['referred_id'])}" for r in refs
    ) or "<i>No referrals yet.</i>"
    body = (f"Invite <b>{k}</b> friends to unlock your VPS.\n\n"
            f"{bar(n, k)}  <b>{n}/{k}</b>\n\n"
            f"🔗 <code>{esc(referral_link(context.bot, uid))}</code>\n\n"
            f"<b>Recent referrals</b>\n{recent}\n\n"
            "⚠️ A referral counts only while your friend stays in every required channel. "
            "If they leave, you lose that credit and your VPS stops.")
    rows = [[share_button(context.bot, uid)]]
    if n >= k and not get_user_vps(uid)[0]:
        rows.append([btn("🚀 Deploy VPS", "m:deploy", SUCCESS)])
    rows.append([btn("🏠 Home", "m:home", PRIMARY)])
    await show(update, panel("🎁", "Referral Program", body), kb(rows))


async def locked_screen(update: Update, context: ContextTypes.DEFAULT_TYPE, what="deploy a VPS"):
    uid = update.effective_user.id
    n, k = DB.ref_count(uid), need()
    await show(update, panel("🔒", "Locked",
                             f"You need <b>{k}</b> referrals to {what}.\n\n"
                             f"{bar(n, k)}  <b>{n}/{k}</b>\n\n"
                             f"Invite <b>{k - n}</b> more friend(s) 👇"),
               kb([[share_button(context.bot, uid)],
                   [btn("🎁 My referral link", "m:ref", PRIMARY)],
                   [btn("🏠 Home", "m:home", PRIMARY)]]))


async def screen_os_picker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    vps_id, _ = get_user_vps(uid)
    if vps_id:
        await show(update, panel("⚠️", "Already deployed",
                                 f"You already have VPS <b>#{esc(vps_id)}</b>.\n"
                                 "Only one VPS per account is allowed."),
                   kb([[btn("⚙️ Manage", f"v:menu:{vps_id}", PRIMARY)],
                       [btn("🏠 Home", "m:home", PRIMARY)]]))
        return
    if vps_locked(uid):
        await locked_screen(update, context)
        return
    await show(update, panel("🚀", "Deploy your VPS", "Choose a Linux distribution 👇"), os_menu())


async def screen_info(update: Update):
    vps_id, info = get_user_vps(update.effective_user.id)
    if not info:
        await show(update, panel("📭", "No VPS yet", "You do not have a VPS. Tap Deploy to create one."),
                   kb([[btn("🚀 Deploy VPS", "m:deploy", SUCCESS)]]))
        return
    state = VPS_STATES.get(vps_id, "stopped")
    await show(update, panel("📊", "Your VPS", vps_overview(vps_id, info, state)),
               kb([[btn("⚙️ Manage", f"v:menu:{vps_id}", PRIMARY),
                    btn("🖥 Terminal", "m:term", PRIMARY)],
                   [btn("🏠 Home", "m:home", PRIMARY)]]))


async def screen_manage(update: Update, vps_id=None):
    user = update.effective_user
    if vps_id is None:
        vps_id, info = get_user_vps(user.id)
    else:
        info = get_vps(vps_id)
    if not info:
        await show(update, panel("📭", "No VPS yet", "You do not have a VPS. Tap Deploy to create one."),
                   kb([[btn("🚀 Deploy VPS", "m:deploy", SUCCESS)]]))
        return
    if not can_manage(user, info):
        await show(update, "⛔ You are not allowed to manage this VPS.", back_home())
        return
    state = VPS_STATES.get(vps_id, "stopped")
    await show(update, panel("⚙️", f"Manage VPS #{vps_id}", vps_overview(vps_id, info, state)),
               manage_menu(vps_id, is_admin(user.id), is_owner(user.id)))


async def screen_terminal(update: Update, context: ContextTypes.DEFAULT_TYPE,
                          vps_id=None, title="Terminal ready"):
    user = update.effective_user
    if vps_id is None:
        vps_id, info = get_user_vps(user.id)
    else:
        info = get_vps(vps_id)
    if not info:
        await show(update, panel("📭", "No VPS yet", "You do not have a VPS. Tap Deploy to create one."),
                   kb([[btn("🚀 Deploy VPS", "m:deploy", SUCCESS)]]))
        return
    if not can_manage(user, info):
        await show(update, "⛔ You are not allowed to manage this VPS.", back_home())
        return
    if not is_admin(user.id) and vps_locked(info.get("owner_id")):
        await locked_screen(update, context, "run your VPS")
        return
    await show(update, panel("⏳", "Starting terminal", "Connecting to SSHX, please wait…"))
    try:
        url = await start_terminal(vps_id)
    except Exception as exc:
        await show(update, panel("❌", "Could not start SSHX", f"<code>{esc(exc)}</code>"),
                   terminal_menu(vps_id, None))
        return
    await show(update, panel("🖥", title,
                             f"🆔 VPS <b>#{esc(vps_id)}</b>\n\n"
                             f"🔗 <code>{esc(url)}</code>\n\n"
                             "🔐 Keep this URL private. Anyone with it can access your terminal."),
               terminal_menu(vps_id, url))


# ---------------------------------------------------------------------------
# Deploy
# ---------------------------------------------------------------------------
async def do_deploy(update: Update, context: ContextTypes.DEFAULT_TYPE, os_key: str):
    user = update.effective_user
    if os_key not in OS_LIST:
        await show(update, "Unknown OS.", back_home())
        return
    if vps_locked(user.id):
        await locked_screen(update, context)
        return
    try:
        allocation = get_fixed_resources()
    except Exception as exc:
        await show(update, panel("❌", "Invalid resource profile", f"<code>{esc(exc)}</code>"), back_home())
        return

    async with DEPLOY_LOCK:
        old_id, _ = get_user_vps(user.id)
        if old_id:
            await show(update, panel("⚠️", "Already deployed",
                                     f"You already have VPS <b>#{esc(old_id)}</b>.\n"
                                     "Only one VPS per account is allowed."),
                       kb([[btn("⚙️ Manage", f"v:menu:{old_id}", PRIMARY)]]))
            return

        vps_id = next_vps_id()
        os_name = OS_LIST[os_key]["name"]
        await show(update, panel(
            "⏳", "Deploying your VPS",
            f"🆔 <b>VPS ID:</b> <code>{esc(vps_id)}</code>\n"
            f"💿 <b>OS:</b> {esc(os_name)}\n"
            f"🧠 {allocation['ram_gb']} GB  •  ⚡ {allocation['cpu']} cores  •  💾 {allocation['disk_gb']} GB\n\n"
            "Downloading and extracting the filesystem.\nThis may take a few minutes…"))
        try:
            await asyncio.to_thread(create_vps_sync, vps_id, user.id, os_key, allocation)
            await asyncio.to_thread(install_proot)
            url = await start_terminal(vps_id)
            await show(update, panel(
                "✅", "VPS deployed successfully",
                f"🆔 <b>VPS ID:</b> <code>{esc(vps_id)}</code>\n"
                f"💿 <b>OS:</b> {esc(os_name)}\n"
                f"🧠 {allocation['ram_gb']} GB  •  ⚡ {allocation['cpu']} cores  •  💾 {allocation['disk_gb']} GB\n\n"
                f"🔗 <code>{esc(url)}</code>\n\n"
                "🔐 Keep this URL private."),
                terminal_menu(vps_id, url))
        except Exception as exc:
            log.exception("deploy failed")
            data = load_data()
            data["instances"].pop(vps_id, None)
            save_data(data)
            shutil.rmtree(VPS_DIR / vps_id, ignore_errors=True)
            await show(update, panel("❌", "Deployment failed",
                                     f"<code>{esc(type(exc).__name__)}: {esc(exc)}</code>"),
                       kb([[btn("🔁 Try again", "m:deploy", SUCCESS)],
                           [btn("🏠 Home", "m:home", PRIMARY)]]))


# ---------------------------------------------------------------------------
# VPS actions
# ---------------------------------------------------------------------------
async def handle_action(update: Update, context: ContextTypes.DEFAULT_TYPE, vps_id: str, action: str):
    user = update.effective_user
    info = get_vps(vps_id)
    if not info:
        await show(update, f"VPS <b>#{esc(vps_id)}</b> no longer exists.", back_home())
        return
    if not can_manage(user, info):
        await show(update, "⛔ You are not allowed to manage this VPS.\nOnly the owner or an admin can.",
                   back_home())
        return
    if (action in ("start", "restart", "url", "reinstall") and not is_admin(user.id)
            and vps_locked(info.get("owner_id"))):
        await locked_screen(update, context, "run your VPS")
        return

    back = kb([[btn("⚙️ Manage", f"v:menu:{vps_id}", PRIMARY),
                btn("🏠 Home", "m:home", PRIMARY)]])
    try:
        if action == "menu":
            await screen_manage(update, vps_id)

        elif action == "info":
            state = VPS_STATES.get(vps_id, "stopped")
            await show(update, panel("ℹ️", f"VPS #{vps_id}", vps_overview(vps_id, info, state)), back)

        elif action == "start":
            await screen_terminal(update, context, vps_id, "VPS started")

        elif action == "stop":
            await stop_terminal(vps_id)
            await show(update, panel("⏹", "VPS stopped", f"VPS <b>#{esc(vps_id)}</b> has been stopped."), back)

        elif action == "restart":
            await show(update, panel("🔄", "Restarting…", "Please wait."))
            await stop_terminal(vps_id)
            await screen_terminal(update, context, vps_id, "VPS restarted")

        elif action == "url":
            url = TERMINAL_URLS.get(vps_id)
            if url:
                await show(update, panel("🔗", "Terminal URL", f"<code>{esc(url)}</code>"),
                           terminal_menu(vps_id, url))
            else:
                await show(update, panel("⚫", "No terminal running", "Tap Start to launch it."),
                           kb([[btn("▶️ Start", f"v:start:{vps_id}", SUCCESS)],
                               [btn("⬅️ Back", f"v:menu:{vps_id}", PRIMARY)]]))

        elif action == "reinstall":
            os_key = info.get("os_key")
            if not os_key or os_key not in OS_LIST:
                await show(update, "Stored OS is not recognised. Cannot reinstall.", back)
                return
            await show(update, panel("💿", "Reinstalling…", "Wiping the filesystem and installing a fresh OS."))
            await stop_terminal(vps_id)
            resources = info.get("resources") or get_fixed_resources()
            shutil.rmtree(VPS_DIR / vps_id, ignore_errors=True)
            data = load_data()
            data["instances"].pop(vps_id, None)
            save_data(data)
            await asyncio.to_thread(create_vps_sync, vps_id, info["owner_id"], os_key, resources,
                                    info.get("expires", 0))  # reinstall must not reset the timer
            await screen_terminal(update, context, vps_id, "Reinstall complete")

        elif action == "delete":
            await stop_terminal(vps_id)
            shutil.rmtree(VPS_DIR / vps_id, ignore_errors=True)
            data = load_data()
            data["instances"].pop(vps_id, None)
            save_data(data)
            await show(update, panel("🗑", "VPS deleted", f"VPS <b>#{esc(vps_id)}</b> and its files were removed."),
                       kb([[btn("🚀 Deploy new VPS", "m:deploy", SUCCESS)]]))
        else:
            await show(update, "Unknown action.", back)
    except Exception as exc:
        log.exception("action failed")
        await show(update, panel("❌", "Action failed",
                                 f"<code>{esc(type(exc).__name__)}: {esc(exc)}</code>"), back)

# ---------------------------------------------------------------------------
# Admin panel
# ---------------------------------------------------------------------------
def admin_only(update: Update) -> bool:
    return is_admin(update.effective_user.id)


def adm_back(target="A:home"):
    return [btn("⬅️ Back", target, DANGER)]


async def adm_home(update: Update):
    st = DB.stats()
    running = sum(1 for v in VPS_STATES.values() if v == "running")
    body = (f"👥 Users: <b>{st['users']}</b>  •  🎁 Referrals: <b>{st['referrals']}</b>\n"
            f"📢 Channels: <b>{st['channels']}</b>  •  🖥 Running VPS: <b>{running}</b>\n"
            f"🛠 Maintenance: {on_off(flag('maintenance'))}")
    rows = [
        [btn("📢 Channels", "A:ch", PRIMARY), btn("👥 Users", "A:us", PRIMARY)],
        [btn("🎁 Referral", "A:rf", PRIMARY), btn("📊 Stats", "A:st", PRIMARY)],
        [btn("📣 Broadcast", "A:bc", SUCCESS), btn("🖥 VPS List", "a:list", PRIMARY)],
        [btn("🎨 Customize", "A:cu", PRIMARY), btn("💾 Export", "A:ex", PRIMARY)],
        [btn("⚙️ Settings", "A:se", PRIMARY), btn("⏳ Expiry", "A:ep", PRIMARY)],
        [btn("🖥 Host", "A:hs", PRIMARY), btn("📜 Logs", "A:lg", PRIMARY)],
    ]
    if is_owner(update.effective_user.id):
        rows.append([btn("🛡 Admins", "A:ad", PRIMARY), btn("🔄 Restart bot", "A:rs", DANGER)])
    rows.append([btn("🏠 Home", "m:home", PRIMARY)])
    await show(update, panel("👑", "Admin Panel", body), kb(rows))


async def adm_channels(update: Update):
    channels = DB.get_channels()
    rows = []
    for ch in channels:
        icon = "🔒" if ch["mode"] == "request" else "📢"
        rows.append([btn(f"{icon} {ch['title'][:30]}", f"A:chv:{ch['chat_id']}", PRIMARY)])
    rows.append([btn("➕ Add channel", "A:chadd", SUCCESS)])
    rows.append(adm_back())
    body = (f"{len(channels)} channel(s) configured.\n📢 = normal join   🔒 = join request"
            if channels else "No channels yet. Tap ➕ to add one.")
    await show(update, panel("📢", "Force-join channels", body), kb(rows))


async def adm_channel_view(update: Update, chat_id: int):
    ch = DB.get_channel(chat_id)
    if not ch:
        await adm_channels(update)
        return
    mode = "🔒 Join request" if ch["mode"] == "request" else "📢 Normal join"
    pending = DB.q("SELECT COUNT(*) c FROM join_requests WHERE chat_id=?", (chat_id,), one=True)["c"]
    body = (f"<b>{esc(ch['title'])}</b>\n🆔 <code>{ch['chat_id']}</code>\n"
            f"Mode: {mode}\n🔗 {esc(ch['link'] or '-')}\n"
            f"📨 Tracked requests: <b>{pending}</b>")
    await show(update, panel("📢", "Channel", body), kb([
        [btn("🔄 Switch mode", f"A:chm:{chat_id}", PRIMARY)],
        [btn("🗑 Remove", f"A:chd:{chat_id}", DANGER)],
        adm_back("A:ch"),
    ]))


async def make_link(bot, chat, mode):
    if mode == "request":
        inv = await bot.create_chat_invite_link(chat.id, name="ForceJoin", creates_join_request=True)
        return inv.invite_link
    if chat.username:
        return f"https://t.me/{chat.username}"
    inv = await bot.create_chat_invite_link(chat.id, name="ForceJoin")
    return inv.invite_link


async def adm_toggle_mode(update: Update, context, chat_id: int):
    ch = DB.get_channel(chat_id)
    if not ch:
        return await adm_channels(update)
    new_mode = "normal" if ch["mode"] == "request" else "request"
    try:
        chat = await context.bot.get_chat(chat_id)
        link = await make_link(context.bot, chat, new_mode)
    except TelegramError as exc:
        await show(update, panel("❌", "Could not switch mode", f"<code>{esc(exc)}</code>\n\n"
                                 "The bot needs the <b>Invite users</b> admin right."),
                   kb([adm_back(f"A:chv:{chat_id}")]))
        return
    DB.update_channel(chat_id, new_mode, link)
    MEMBER_CACHE.clear()
    await adm_channel_view(update, chat_id)


async def adm_users(update: Update):
    await show(update, panel("👥", "Users", "Find a user, manage credits, ban or unban."), kb([
        [btn("🔎 Find user", "A:usf", SUCCESS), btn("🏆 Top referrers", "A:top", PRIMARY)],
        adm_back(),
    ]))


async def adm_top(update: Update):
    rows = DB.top_referrers(10)
    lines = [f"{i}. {esc(r['name'] or r['user_id'])} — <b>{r['c']}</b>" for i, r in enumerate(rows, 1) if r["c"]]
    await show(update, panel("🏆", "Top referrers", "\n".join(lines) or "No referrals yet."),
               kb([adm_back("A:us")]))


async def adm_user_view(update: Update, uid: int):
    u = DB.get_user(uid)
    if not u:
        await show(update, "User not found.", kb([adm_back("A:us")]))
        return
    vps_id, info = get_user_vps(uid)
    vps_line = f"#{vps_id} ({state_badge(VPS_STATES.get(vps_id, 'stopped'))})" if info else "None"
    refs = DB.q("SELECT COUNT(*) c FROM referrals WHERE referrer_id=? AND active=1", (uid,), one=True)["c"]
    body = (f"{mention(uid, u['name'])}  <code>{uid}</code>\n"
            f"@{esc(u['username'] or '-')}\n"
            f"Referred by: <code>{esc(u['referrer_id'] or '-')}</code>\n"
            f"{LINE}\n"
            f"🎁 Active referrals: <b>{refs}</b>  •  Bonus: <b>{u['bonus']}</b>\n"
            f"Total credits: <b>{DB.ref_count(uid)}/{need()}</b>\n"
            f"🖥 VPS: {vps_line}\n"
            f"🚫 Banned: {'yes' if u['banned'] else 'no'}")
    rows = [[btn("➕ Bonus +1", f"A:bp:{uid}", SUCCESS), btn("➖ Bonus -1", f"A:bm:{uid}", DANGER)],
            [btn("✏️ Custom bonus", f"A:bn:{uid}", PRIMARY), btn("✉️ Message user", f"A:dm:{uid}", PRIMARY)],
            [btn("✅ Unban" if u["banned"] else "🚫 Ban", f"A:ub:{uid}", SUCCESS if u["banned"] else DANGER),
             btn("🗑 Delete user", f"A:du:{uid}", DANGER)]]
    if info:
        rows.append([btn("🖥 Manage VPS", f"v:menu:{vps_id}", PRIMARY)])
    rows.append(adm_back("A:us"))
    await show(update, panel("👤", "User", body), kb(rows))


async def adm_referral(update: Update):
    body = (f"Required referrals: <b>{need()}</b>\n"
            f"Requirement: {on_off(flag('referral_on'))}")
    await show(update, panel("🎁", "Referral settings", body), kb([
        [btn("➖", "A:rn:-", DANGER), btn(f"{need()} referrals", "A:noop", PRIMARY), btn("➕", "A:rn:+", SUCCESS)],
        [btn("🔁 Toggle requirement", "A:rt", PRIMARY)],
        adm_back(),
    ]))


async def adm_stats(update: Update):
    st = DB.stats()
    data = load_data()["instances"]
    running = sum(1 for s in VPS_STATES.values() if s == "running")
    body = (f"👥 Users: <b>{st['users']}</b> (verified {st['verified']}, banned {st['banned']})\n"
            f"🎁 Active referrals: <b>{st['referrals']}</b>  •  Lost: <b>{st['lost']}</b>\n"
            f"📢 Channels: <b>{st['channels']}</b>  •  📨 Join requests: <b>{st['requests']}</b>\n"
            f"🖥 VPS: <b>{len(data)}</b> total, <b>{running}</b> running")
    await show(update, panel("📊", "Statistics", body), kb([adm_back()]))


SETTING_LABELS = {
    "force_join": "Force join",
    "auto_approve": "Auto-approve join requests",
    "stop_on_leave": "Stop VPS when user leaves a channel",
    "referral_on": "Referral requirement",
    "maintenance": "Maintenance mode",
    "auto_backup": "Daily auto backup to admins",
}


async def adm_settings(update: Update):
    lines = [f"{label}: {on_off(flag(key))}" for key, label in SETTING_LABELS.items()]
    rows = [[btn(f"{'🟢' if flag(key) else '🔴'} {label}", f"A:sx:{key}", PRIMARY)]
            for key, label in SETTING_LABELS.items()]
    rows.append(adm_back())
    await show(update, panel("⚙️", "Settings", "\n".join(lines)), kb(rows))


async def adm_customize(update: Update):
    custom = bool(S("welcome_text").strip())
    banner = bool(S("banner_file_id"))
    body = (f"Welcome text: <b>{'custom' if custom else 'default'}</b>\n"
            f"Banner image: <b>{'set' if banner else 'none'}</b>\n\n"
            "Placeholders: <code>{need}</code> referrals needed, <code>{name}</code> user's first name.")
    await show(update, panel("🎨", "Customize", body), kb([
        [btn("✏️ Edit welcome text", "A:cw", SUCCESS), btn("🖼 Set banner", "A:cb", SUCCESS)],
        [btn("♻️ Reset text", "A:cr", DANGER), btn("🗑 Remove banner", "A:cx", DANGER)],
        [btn("👁 Preview", "A:cp", PRIMARY)],
        adm_back(),
    ]))


async def adm_export_menu(update: Update):
    await show(update, panel("💾", "Export & backup",
                             "Download data as files.\nBackup contains the database and VPS records "
                             "(not the VPS filesystems, not your token)."), kb([
        [btn("👥 Users CSV", "A:exu", PRIMARY), btn("🎁 Referrals CSV", "A:exr", PRIMARY)],
        [btn("🗄 Full backup (.zip)", "A:exb", SUCCESS)],
        adm_back(),
    ]))


def csv_bytes(header, rows) -> io.BytesIO:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    out = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    return out


def users_csv() -> io.BytesIO:
    rows = []
    for u in DB.q("SELECT * FROM users ORDER BY joined_at"):
        vps_id, _ = get_user_vps(u["user_id"])
        rows.append([u["user_id"], u["name"], u["username"], u["referrer_id"], u["verified"],
                     u["banned"], u["bonus"], DB.ref_count(u["user_id"]), vps_id or "", u["joined_at"]])
    return csv_bytes(["user_id", "name", "username", "referrer_id", "verified", "banned",
                      "bonus", "credits", "vps_id", "joined_at"], rows)


def referrals_csv() -> io.BytesIO:
    rows = [[r["referred_id"], r["referrer_id"], r["active"], r["created"]]
            for r in DB.q("SELECT * FROM referrals ORDER BY created")]
    return csv_bytes(["referred_id", "referrer_id", "active", "created"], rows)


def backup_zip() -> io.BytesIO:
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "bot.db"
        with DB.lock:
            target = sqlite3.connect(str(dest))
            DB.conn.backup(target)
            target.close()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(dest, "bot.db")
            if CONFIG_FILE.exists():
                zf.write(CONFIG_FILE, "vps-data.json")
    buf.seek(0)
    return buf


async def send_export(context, chat_id, kind):
    stamp = time.strftime("%Y%m%d-%H%M")
    if kind == "exu":
        doc, name = users_csv(), f"users-{stamp}.csv"
    elif kind == "exr":
        doc, name = referrals_csv(), f"referrals-{stamp}.csv"
    else:
        doc, name = await asyncio.to_thread(backup_zip), f"backup-{stamp}.zip"
    await context.bot.send_document(chat_id, document=doc, filename=name)


async def run_broadcast(app, admin_id, from_chat, message_id, ids=None):
    ok = fail = 0
    for uid in (ids if ids is not None else DB.all_user_ids()):
        try:
            await app.bot.copy_message(uid, from_chat, message_id)
            ok += 1
        except RetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
            try:
                await app.bot.copy_message(uid, from_chat, message_id)
                ok += 1
            except TelegramError:
                fail += 1
        except TelegramError:
            fail += 1
        await asyncio.sleep(0.05)
    await notify(app.bot, admin_id, panel("📣", "Broadcast finished", f"✅ Sent: <b>{ok}</b>\n❌ Failed: <b>{fail}</b>"))


# ---------------------------------------------------------------------------
# Extra admin tools: audience broadcast, host stats, logs, expiry, panel admins,
# bulk VPS actions, run-command, auto backup, restart
# ---------------------------------------------------------------------------
OWNER_ACTIONS = {"ad", "ada", "adr", "rc", "rs", "rsy"}  # owners (config.ADMIN_IDS) only
AUDIENCES = {"all": "👥 All", "ver": "✅ Verified", "unv": "⏳ Unverified",
             "vps": "🖥 With VPS", "nov": "📭 No VPS"}


def audience_ids(aud):
    if aud in ("ver", "unv"):
        rows = DB.q("SELECT user_id FROM users WHERE banned=0 AND verified=?", (1 if aud == "ver" else 0,))
        return [r["user_id"] for r in rows]
    ids = DB.all_user_ids()
    if aud in ("vps", "nov"):
        owners = {str(i.get("owner_id")) for i in load_data()["instances"].values()}
        want = aud == "vps"
        return [u for u in ids if (str(u) in owners) == want]
    return ids


def bc_confirm_view(context):
    aud = context.user_data.get("bc_aud", "all")
    if aud not in AUDIENCES:
        aud = "all"
    rows, row = [], []
    for key, label in AUDIENCES.items():
        row.append(btn(("🔘 " if key == aud else "") + label, f"A:bca:{key}",
                       SUCCESS if key == aud else PRIMARY))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("✅ Send", "A:bcy", SUCCESS), btn("❌ Cancel", "A:bcn", DANGER)])
    text = panel("📣", "Confirm broadcast",
                 f"Audience: <b>{esc(AUDIENCES[aud])}</b>\nWill be sent to <b>{len(audience_ids(aud))}</b> users.")
    return text, kb(rows)


# ---- host stats
def host_stats_text():
    try:
        import psutil
    except ImportError:
        return "psutil is not installed (pip install psutil)."
    cpu = psutil.cpu_percent(interval=0.5)
    vm = psutil.virtual_memory()
    du = psutil.disk_usage(str(HOME))
    gb = 1024 ** 3
    try:
        loadavg = " / ".join(f"{x:.2f}" for x in os.getloadavg())
    except OSError:
        loadavg = "-"
    running = sum(1 for s in VPS_STATES.values() if s == "running")
    return (f"⚡ CPU: <b>{cpu:.0f}%</b> ({psutil.cpu_count()} cores)\n{bar(cpu, 100)}\n"
            f"🧠 RAM: <b>{vm.used / gb:.1f}/{vm.total / gb:.1f} GB</b> ({vm.percent:.0f}%)\n{bar(vm.percent, 100)}\n"
            f"💾 Disk: <b>{du.used / gb:.1f}/{du.total / gb:.1f} GB</b> ({du.percent:.0f}%)\n{bar(du.percent, 100)}\n"
            f"📈 Load: <code>{loadavg}</code>\n{LINE}\n"
            f"⏱ Host uptime: <b>{fmt_dur(time.time() - psutil.boot_time())}</b>\n"
            f"🤖 Bot uptime: <b>{fmt_dur(time.time() - BOT_START)}</b>  •  "
            f"{psutil.Process().memory_info().rss / 1048576:.0f} MB RSS\n"
            f"🖥 VPS running: <b>{running}</b> / {len(load_data()['instances'])}\n"
            f"🐍 Python {platform.python_version()}  •  bot v{VERSION}")


async def adm_host(update: Update):
    text = await asyncio.to_thread(host_stats_text)
    await show(update, panel("🖥", "Host", text), kb([[btn("🔄 Refresh", "A:hs", PRIMARY)], adm_back()]))


# ---- logs
def tail_log(lines=40, limit=3300):
    try:
        with open(LOG_FILE, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 60000))
            data = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return "(no log file yet)"
    return "\n".join(data.splitlines()[-lines:])[-limit:] or "(log is empty)"


async def adm_logs(update: Update):
    await show(update, panel("📜", "Bot logs", f"<pre>{esc(tail_log())}</pre>"), kb([
        [btn("🔄 Refresh", "A:lg", PRIMARY), btn("📄 Download", "A:lgd", SUCCESS)],
        adm_back(),
    ]))


# ---- VPS expiry
async def destroy_vps(vps_id):
    if not VALID_ID_RE.match(str(vps_id)):
        raise ValueError("bad VPS id")
    vps_id = str(vps_id)
    await stop_terminal(vps_id)
    await asyncio.to_thread(shutil.rmtree, VPS_DIR / vps_id, True)
    data = load_data()
    data["instances"].pop(vps_id, None)
    save_data(data)
    VPS_STATES.pop(vps_id, None)


def extend_vps(vps_id, days) -> bool:
    data = load_data()
    info = data["instances"].get(str(vps_id))
    if not info:
        return False
    if days <= 0:
        info["expires"] = 0
    else:
        info["expires"] = max(int(info.get("expires") or 0), int(time.time())) + days * 86400
    info.pop("warned", None)
    save_data(data)
    return True


def apply_expiry_all() -> int:
    days = vps_days()
    stamp = int(time.time())
    data = load_data()
    for info in data["instances"].values():
        info["expires"] = stamp + days * 86400 if days > 0 else 0
        info.pop("warned", None)
    save_data(data)
    return len(data["instances"])


async def adm_expiry(update: Update, note=""):
    d = vps_days()
    timed = sum(1 for i in load_data()["instances"].values() if int(i.get("expires") or 0))
    label = f"{d} days" if d else "never"
    body = (f"Default lifetime for <b>new</b> VPS: <b>{label}</b>\n"
            f"VPS with a timer right now: <b>{timed}</b>\n"
            "Expired VPS are stopped and deleted. Owners get a warning 24h before.\n"
            "Per-VPS: open a VPS from the VPS List and use ⏳ +7d / +30d / ♾ Never."
            + (f"\n\n{note}" if note else ""))
    await show(update, panel("⏳", "VPS expiry", body), kb([
        [btn("➖7", "A:xd:-7", DANGER), btn("➖1", "A:xd:-1", DANGER), btn(label, "A:noop", PRIMARY),
         btn("➕1", "A:xd:1", SUCCESS), btn("➕7", "A:xd:7", SUCCESS)],
        [btn("✏️ Custom days", "A:xdc", SUCCESS)],
        [btn("📌 Apply to all existing VPS", "A:xda", PRIMARY)],
        adm_back(),
    ]))


async def expiry_sweep(bot):
    now_ = time.time()
    for vps_id, info in list(load_data()["instances"].items()):
        exp = int(info.get("expires") or 0)
        if not exp:
            continue
        owner = info.get("owner_id")
        owner = int(owner) if str(owner).isdigit() else owner
        if now_ >= exp:
            if VPS_STATES.get(vps_id) == "installing":
                continue
            await destroy_vps(vps_id)
            log.info("VPS %s expired and was deleted", vps_id)
            await notify(bot, owner, panel("⌛", "VPS expired",
                                           f"VPS <b>#{esc(vps_id)}</b> reached its time limit and was deleted.\n"
                                           "You can deploy a new one any time."),
                         kb([[btn("🚀 Deploy VPS", "m:deploy", SUCCESS)]]))
        elif exp - now_ < 86400 and not info.get("warned"):
            await notify(bot, owner, panel("⏳", "VPS expires soon",
                                           f"VPS <b>#{esc(vps_id)}</b> will be deleted in "
                                           f"<b>{fmt_dur(exp - now_)}</b>.\nBack up anything you need."))
            fresh = load_data()
            inst = fresh["instances"].get(vps_id)
            if inst is not None:
                inst["warned"] = True
                save_data(fresh)


async def expiry_loop(app):
    while True:
        try:
            await expiry_sweep(app.bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("expiry sweep failed")
        await asyncio.sleep(300)


# ---- daily auto backup
async def backup_loop(app):
    while True:
        try:
            if flag("auto_backup"):
                try:
                    last = float(S("last_backup"))
                except ValueError:
                    last = 0.0
                if time.time() - last >= 86400:
                    data = (await asyncio.to_thread(backup_zip)).getvalue()
                    name = f"backup-{time.strftime('%Y%m%d-%H%M')}.zip"
                    sent = 0
                    for aid in all_admin_ids():
                        try:
                            await app.bot.send_document(aid, document=data, filename=name,
                                                        caption="🗄 Daily auto backup")
                            sent += 1
                        except TelegramError as exc:
                            log.warning("auto backup to %s failed: %s", aid, exc)
                    if sent:
                        DB.set_setting("last_backup", str(int(time.time())))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("auto backup failed")
        await asyncio.sleep(600)


# ---- panel admins (owner only)
async def adm_admins(update: Update):
    lines, rows = [], []
    for oid in getattr(config, "ADMIN_IDS", []):
        lines.append(f"👑 <code>{esc(oid)}</code> (owner)")
    for r in DB.list_admins():
        u = DB.get_user(r["user_id"])
        name = (u["name"] if u else None) or str(r["user_id"])
        lines.append(f"🛡 {mention(r['user_id'], name)}  <code>{r['user_id']}</code>")
        rows.append([btn(f"➖ Remove {name[:22]}", f"A:adr:{r['user_id']}", DANGER)])
    rows.append([btn("➕ Add admin", "A:ada", SUCCESS)])
    rows.append(adm_back())
    body = ("\n".join(lines) + "\n\n👑 Owners are set in the config class. 🛡 Admins get the whole panel "
            "except this screen, Run command and Restart.")
    await show(update, panel("🛡", "Admins", body), kb(rows))


# ---- bulk VPS actions
async def run_bulk(app, admin_id, kind):
    ok = fail = skipped = 0
    for vps_id, info in sorted(load_data()["instances"].items(), key=lambda kv: int(kv[0])):
        try:
            if kind == "stop":
                await stop_terminal(vps_id)  # also kills leftover processes of that VPS
                ok += 1
                continue
            owner = info.get("owner_id")
            rec = DB.get_user(int(owner)) if str(owner).isdigit() else None
            if (vps_locked(owner) or (rec and rec["banned"])
                    or VPS_STATES.get(vps_id) in ("running", "installing")):
                skipped += 1
                continue
            await start_terminal(vps_id)
            ok += 1
        except Exception as exc:
            fail += 1
            log.warning("bulk %s failed for VPS %s: %s", kind, vps_id, exc)
    word = "stopped" if kind == "stop" else "started"
    await notify(app.bot, admin_id, panel("🖥", f"Bulk {kind} finished",
                                          f"✅ {word.title()}: <b>{ok}</b>\n⏭ Skipped: <b>{skipped}</b>\n"
                                          f"❌ Failed: <b>{fail}</b>"))


# ---- run a command inside a VPS (owner only)
async def run_in_vps(vps_id, command, timeout=60):
    args, shell = proot_base_args(vps_id)
    env = os.environ.copy()
    env.update({"HOME": "/root", "USER": "root", "LOGNAME": "root", "SHELL": shell,
                "TERM": "dumb", "PROOT_NO_SECCOMP": "1"})
    proc = await asyncio.create_subprocess_exec(
        *args, shell, "-lc", command,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=env, start_new_session=True)
    timed_out = False
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # own session only: never touches the VPS terminal
        except OSError:
            pass
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 5)
        except asyncio.TimeoutError:
            out = b""
    return proc.returncode, ANSI_RE.sub("", out.decode("utf-8", errors="replace")), timed_out


async def on_admin_button(update: Update, context: ContextTypes.DEFAULT_TYPE, parts):
    if not admin_only(update):
        await show(update, "⛔ You are not authorized.", back_home())
        return
    context.user_data.pop("await", None)
    action = parts[1]
    arg = parts[2] if len(parts) > 2 else None
    extra = parts[3] if len(parts) > 3 else None
    if action in OWNER_ACTIONS and not is_owner(update.effective_user.id):
        await show(update, "⛔ Owner only.", kb([adm_back()]))
        return

    if action == "home":
        await adm_home(update)
    elif action == "noop":
        pass
    elif action == "ch":
        await adm_channels(update)
    elif action == "chadd":
        context.user_data["await"] = "channel"
        await show(update, panel("➕", "Add channel",
                                 "Make the bot an <b>admin</b> in the channel first (with <i>Invite users</i> right).\n\n"
                                 "Then send the channel <code>@username</code> / <code>-100…</code> ID, "
                                 "or <b>forward any post</b> from it."), kb([adm_back("A:ch")]))
    elif action == "chv":
        await adm_channel_view(update, int(arg))
    elif action == "chm":
        await adm_toggle_mode(update, context, int(arg))
    elif action == "chd":
        await show(update, panel("⚠️", "Remove channel?", "Users will no longer be forced to join it."),
                   kb([[btn("✅ Yes, remove", f"A:chy:{arg}", DANGER), btn("❌ Cancel", f"A:chv:{arg}", SUCCESS)]]))
    elif action == "chy":
        DB.remove_channel(int(arg))
        MEMBER_CACHE.clear()
        await adm_channels(update)
    elif action == "us":
        await adm_users(update)
    elif action == "usf":
        context.user_data["await"] = "user"
        await show(update, panel("🔎", "Find user", "Send a Telegram user ID or @username."),
                   kb([adm_back("A:us")]))
    elif action == "top":
        await adm_top(update)
    elif action == "u":
        await adm_user_view(update, int(arg))
    elif action in ("bp", "bm"):
        uid = int(arg)
        DB.add_bonus(uid, 1 if action == "bp" else -1)
        await adm_user_view(update, uid)
        if action == "bm":
            await enforce_lock(context.bot, uid, "An admin adjusted your referral credits.")
    elif action == "ub":
        uid = int(arg)
        u = DB.get_user(uid)
        if u:
            banning = not u["banned"]
            DB.set_banned(uid, banning)
            if banning:
                vps_id, info = get_user_vps(uid)
                if info:
                    await stop_terminal(vps_id)
        await adm_user_view(update, uid)
    elif action == "rf":
        await adm_referral(update)
    elif action == "rn":
        value = need() + (1 if arg == "+" else -1)
        DB.set_setting("ref_needed", max(1, value))
        await adm_referral(update)
    elif action == "st":
        await adm_stats(update)
    elif action == "se":
        await adm_settings(update)
    elif action == "sx":
        if arg in SETTING_LABELS:
            DB.set_setting(arg, "0" if flag(arg) else "1")
            MEMBER_CACHE.clear()
        await adm_settings(update)
    elif action == "rt":
        DB.set_setting("referral_on", "0" if flag("referral_on") else "1")
        await adm_referral(update)
    elif action == "cu":
        await adm_customize(update)
    elif action == "cw":
        context.user_data["await"] = "welcome"
        await show(update, panel("✏️", "Welcome text",
                                 "Send the new welcome text (max 700 characters).\n"
                                 "Use <code>{need}</code> and <code>{name}</code> if you like."),
                   kb([adm_back("A:cu")]))
    elif action == "cb":
        context.user_data["await"] = "banner"
        await show(update, panel("🖼", "Banner", "Send a photo to use as the welcome banner."),
                   kb([adm_back("A:cu")]))
    elif action == "cr":
        DB.set_setting("welcome_text", "")
        await adm_customize(update)
    elif action == "cx":
        DB.set_setting("banner_file_id", "")
        await adm_customize(update)
    elif action == "cp":
        await screen_home(update)
    elif action == "ex":
        await adm_export_menu(update)
    elif action in ("exu", "exr", "exb"):
        try:
            await send_export(context, update.effective_chat.id, action)
        except Exception as exc:
            log.exception("export failed")
            await update.effective_chat.send_message(f"❌ Export failed: {exc}")
    elif action == "dm":
        context.user_data["await"] = "dm"
        context.user_data["dm_to"] = int(arg)
        await show(update, panel("✉️", "Message user",
                                 f"Send the message for <code>{esc(arg)}</code> (text or media)."),
                   kb([adm_back(f"A:u:{arg}")]))
    elif action == "hs":
        await adm_host(update)
    elif action == "lg":
        await adm_logs(update)
    elif action == "lgd":
        try:
            await context.bot.send_document(update.effective_chat.id, document=LOG_FILE.read_bytes(),
                                            filename="bot.log")
        except (OSError, TelegramError) as exc:
            await update.effective_chat.send_message(f"❌ Could not send the log: {exc}")
    elif action == "bn":
        context.user_data["await"] = "bonus"
        context.user_data["bonus_to"] = int(arg)
        await show(update, panel("✏️", "Custom bonus",
                                 f"Send a whole number for <code>{esc(arg)}</code> "
                                 "(e.g. <code>5</code> or <code>-3</code>)."),
                   kb([adm_back(f"A:u:{arg}")]))
    elif action == "du":
        uid = int(arg)
        u = DB.get_user(uid)
        if not u:
            await adm_users(update)
        elif is_admin(uid):
            await show(update, "⛔ Admins can't be deleted. Remove their admin rights first.",
                       kb([adm_back(f"A:u:{uid}")]))
        else:
            warn = "\n⚠️ This user is banned; deleting them also clears the ban." if u["banned"] else ""
            await show(update, panel("⚠️", "Delete user?",
                                     f"{mention(uid, u['name'])} <code>{uid}</code>\n"
                                     "Removes the user record, referral links and their VPS (files included). "
                                     "They can /start again as a new user." + warn),
                       kb([[btn("✅ Yes, delete", f"A:duy:{uid}", DANGER), btn("❌ Cancel", f"A:u:{uid}", SUCCESS)]]))
    elif action == "duy":
        uid = int(arg)
        if is_admin(uid) or not DB.get_user(uid):
            await adm_users(update)
            return
        vps_id, info = get_user_vps(uid)
        if info:
            await destroy_vps(vps_id)
        DB.delete_user(uid)
        MEMBER_CACHE.pop(uid, None)
        await show(update, panel("🗑", "User deleted", f"<code>{uid}</code> and their data were removed."),
                   kb([adm_back("A:us")]))
    elif action == "ep":
        await adm_expiry(update)
    elif action == "xd":
        DB.set_setting("vps_days", max(0, min(3650, vps_days() + int(arg))))
        await adm_expiry(update)
    elif action == "xdc":
        context.user_data["await"] = "days"
        await show(update, panel("✏️", "Default VPS lifetime",
                                 "Send the number of days for <b>new</b> VPS (<code>0</code> = never expires)."),
                   kb([adm_back("A:ep")]))
    elif action == "xda":
        n = apply_expiry_all()
        d = vps_days()
        await adm_expiry(update, f"✅ Timer set on <b>{n}</b> VPS ("
                                 + (f"{d} days from now" if d else "no expiry") + ").")
    elif action == "xe":
        if arg and VALID_ID_RE.match(arg) and extra in ("0", "7", "30") and extend_vps(arg, int(extra)):
            await screen_manage(update, arg)
        else:
            await adm_expiry(update)
    elif action == "ad":
        await adm_admins(update)
    elif action == "ada":
        context.user_data["await"] = "admin"
        await show(update, panel("➕", "Add admin",
                                 "Send the Telegram ID, or the @username of someone who has started the bot."),
                   kb([adm_back("A:ad")]))
    elif action == "adr":
        DB.remove_admin(int(arg))
        refresh_admins()
        await adm_admins(update)
    elif action == "rc":
        info = get_vps(arg) if arg and VALID_ID_RE.match(arg) else None
        if not info:
            await adm_home(update)
            return
        context.user_data["await"] = "exec"
        context.user_data["exec_vps"] = arg
        await show(update, panel("💻", f"Run command on VPS #{arg}",
                                 "Send ONE shell command. It runs as root inside the VPS, 60s timeout, "
                                 "output is trimmed to the last 3000 characters."),
                   kb([adm_back(f"v:menu:{arg}")]))
    elif action == "bk":
        if arg in ("start", "stop"):
            what = ("Start the terminal of every VPS (skips locked / banned / already running)"
                    if arg == "start" else "Stop every VPS and kill everything running inside")
            await show(update, panel("⚠️", f"{arg.title()} all VPS?", what + "."),
                       kb([[btn("✅ Yes", f"A:bky:{arg}", DANGER), btn("❌ Cancel", "a:list", SUCCESS)]]))
    elif action == "bky":
        if arg in ("start", "stop"):
            context.application.create_task(run_bulk(context.application, update.effective_user.id, arg))
            await show(update, panel("🖥", f"Bulk {arg} started", "You'll get a report when it finishes."),
                       kb([adm_back("a:list")]))
    elif action == "bca":
        if context.user_data.get("bc") and arg in AUDIENCES:
            context.user_data["bc_aud"] = arg
            await show(update, *bc_confirm_view(context))
        else:
            await adm_home(update)
    elif action == "rs":
        await show(update, panel("⚠️", "Restart the bot?",
                                 "All running VPS terminals are stopped first (their processes are killed). "
                                 "The bot is back in a few seconds."),
                   kb([[btn("✅ Restart", "A:rsy", DANGER), btn("❌ Cancel", "A:home", SUCCESS)]]))
    elif action == "rsy":
        await show(update, panel("🔄", "Restarting…", "Send /admin again in ~10 seconds."))
        for vps_id in list(load_data()["instances"]):
            try:
                await stop_terminal(vps_id)
            except Exception:
                log.exception("stop before restart failed for %s", vps_id)
        RESTART["requested"] = True
        os.kill(os.getpid(), signal.SIGINT)  # graceful stop -> main() re-execs afterwards
    elif action == "bc":
        context.user_data["await"] = "broadcast"
        await show(update, panel("📣", "Broadcast",
                                 f"Send the message to broadcast to <b>{len(DB.all_user_ids())}</b> users "
                                 "(text, photo or any media)."), kb([adm_back()]))
    elif action == "bcy":
        pending = context.user_data.pop("bc", None)
        if not pending:
            await adm_home(update)
            return
        ids = audience_ids(context.user_data.pop("bc_aud", "all"))
        context.application.create_task(
            run_broadcast(context.application, update.effective_user.id, *pending, ids))
        await show(update, panel("📣", "Broadcast started", "You'll get a report when it finishes."),
                   kb([adm_back()]))
    elif action == "bcn":
        context.user_data.pop("bc", None)
        context.user_data.pop("bc_aud", None)
        await adm_home(update)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin text input for add-channel / find-user / broadcast flows."""
    if not private_only(update) or not admin_only(update):
        return
    mode = context.user_data.get("await")
    msg = update.effective_message
    if not mode or not msg:
        return

    if mode == "channel":
        origin = getattr(msg, "forward_origin", None)
        chat_ref = None
        if origin is not None and getattr(origin, "chat", None) is not None:
            chat_ref = origin.chat.id
        else:
            text = (msg.text or "").strip()
            m = re.search(r"(?:t\.me/|@)([A-Za-z0-9_]{4,})", text)
            if re.fullmatch(r"-?\d{5,}", text):
                chat_ref = int(text)
            elif m:
                chat_ref = "@" + m.group(1)
        if chat_ref is None:
            await msg.reply_text("Send a @username, a numeric ID, or forward a post from the channel.")
            return
        try:
            chat = await context.bot.get_chat(chat_ref)
            me = await context.bot.get_chat_member(chat.id, context.bot.id)
            if me.status not in ("administrator", "creator"):
                raise ValueError("The bot is not an admin in that chat.")
            link = await make_link(context.bot, chat, "normal")
        except Exception as exc:
            await msg.reply_text(f"❌ Could not add channel:\n{exc}\n\n"
                                 "Make the bot an admin (with Invite users right) and try again.")
            return
        DB.add_channel(chat.id, chat.title or str(chat.id), chat.username, link, "normal")
        MEMBER_CACHE.clear()
        context.user_data.pop("await", None)
        await msg.reply_text(
            panel("✅", "Channel added", f"<b>{esc(chat.title)}</b>\nMode: 📢 Normal join"),
            parse_mode=ParseMode.HTML,
            reply_markup=kb([[btn("🔄 Switch to request mode", f"A:chm:{chat.id}", PRIMARY)],
                             [btn("📢 Channels", "A:ch", SUCCESS)]]))

    elif mode == "user":
        found = DB.find_user(msg.text or "")
        context.user_data.pop("await", None)
        if not found:
            await msg.reply_text("User not found. They must have started the bot.",
                                 reply_markup=kb([adm_back("A:us")]))
            return
        await msg.reply_text(f"Open user {found['user_id']}:",
                             reply_markup=kb([[btn("👤 Open", f"A:u:{found['user_id']}", SUCCESS)]]))

    elif mode == "welcome":
        text = (msg.text or "").strip()
        if not text or len(text) > 700:
            await msg.reply_text("Please send plain text up to 700 characters.")
            return
        DB.set_setting("welcome_text", text)
        context.user_data.pop("await", None)
        await msg.reply_text("✅ Welcome text saved.",
                             reply_markup=kb([[btn("🎨 Customize", "A:cu", SUCCESS), btn("👁 Preview", "A:cp", PRIMARY)]]))

    elif mode == "banner":
        if not msg.photo:
            await msg.reply_text("Please send a photo.")
            return
        DB.set_setting("banner_file_id", msg.photo[-1].file_id)
        context.user_data.pop("await", None)
        await msg.reply_text("✅ Banner saved.",
                             reply_markup=kb([[btn("🎨 Customize", "A:cu", SUCCESS), btn("👁 Preview", "A:cp", PRIMARY)]]))

    elif mode == "dm":
        target = context.user_data.pop("dm_to", None)
        context.user_data.pop("await", None)
        if not target:
            return
        sent = await notify(context.bot, target, panel("📩", "Message from Admin"))
        if sent:
            try:
                await context.bot.copy_message(target, msg.chat_id, msg.message_id)
            except TelegramError as exc:
                sent = False
                log.warning("dm copy failed: %s", exc)
        await msg.reply_text("✅ Delivered." if sent else "❌ Could not deliver (user blocked the bot?).",
                             reply_markup=kb([[btn("👤 Back to user", f"A:u:{target}", PRIMARY)]]))

    elif mode == "bonus":
        target = context.user_data.get("bonus_to")
        try:
            delta = int((msg.text or "").strip())
        except ValueError:
            delta = None
        if delta is None or abs(delta) > 10000:
            await msg.reply_text("Send a whole number like 5 or -3.")
            return
        context.user_data.pop("await", None)
        context.user_data.pop("bonus_to", None)
        if not target or not DB.get_user(target):
            await msg.reply_text("User not found.", reply_markup=kb([adm_back("A:us")]))
            return
        DB.add_bonus(target, delta)
        if delta < 0:
            await enforce_lock(context.bot, target, "An admin adjusted your referral credits.")
        await msg.reply_text(f"✅ Bonus {delta:+d} applied. Credits now {DB.ref_count(target)}/{need()}.",
                             reply_markup=kb([[btn("👤 Back to user", f"A:u:{target}", PRIMARY)]]))

    elif mode == "days":
        try:
            days = int((msg.text or "").strip())
        except ValueError:
            days = -1
        if not 0 <= days <= 3650:
            await msg.reply_text("Send a whole number of days from 0 (never) to 3650.")
            return
        DB.set_setting("vps_days", days)
        context.user_data.pop("await", None)
        await msg.reply_text(f"✅ New VPS will live {days} days." if days else "✅ New VPS will never expire.",
                             reply_markup=kb([[btn("⏳ Expiry", "A:ep", SUCCESS)]]))

    elif mode == "admin":
        if not is_owner(update.effective_user.id):
            context.user_data.pop("await", None)
            return
        text = (msg.text or "").strip()
        uid = int(text) if re.fullmatch(r"\d{5,}", text) else None
        if uid is None:
            found = DB.find_user(text)
            uid = found["user_id"] if found else None
        if uid is None:
            await msg.reply_text("Send a numeric Telegram ID, or the @username of someone who started the bot.")
            return
        context.user_data.pop("await", None)
        if is_owner(uid):
            await msg.reply_text("That user is already an owner.", reply_markup=kb([adm_back("A:ad")]))
            return
        DB.add_admin(uid)
        refresh_admins()
        await notify(context.bot, uid, panel("🛡", "You are now an admin", "Send /admin to open the panel."))
        await msg.reply_text(f"✅ {uid} is now an admin.", reply_markup=kb([[btn("🛡 Admins", "A:ad", SUCCESS)]]))

    elif mode == "exec":
        context.user_data.pop("await", None)
        vps_id = context.user_data.pop("exec_vps", None)
        if not is_owner(update.effective_user.id):
            return
        command = (msg.text or "").strip()
        if not vps_id or not command or not get_vps(vps_id):
            await msg.reply_text("Nothing to run (send the command as text).")
            return
        note = await msg.reply_text(f"⏳ Running on VPS #{vps_id}…")
        try:
            code, out, timed_out = await run_in_vps(vps_id, command)
        except Exception as exc:
            await note.edit_text(f"❌ {type(exc).__name__}: {exc}")
            return
        head = f"💻 <b>VPS #{esc(vps_id)}</b>  •  exit <b>{code}</b>" + ("  •  ⏱ timed out (60s)" if timed_out else "")
        await note.edit_text(f"{head}\n<pre>{esc(out[-3000:] or '(no output)')}</pre>",
                             parse_mode=ParseMode.HTML,
                             reply_markup=kb([[btn("🔁 Run another", f"A:rc:{vps_id}", SUCCESS),
                                               btn("⬅️ Back", f"v:menu:{vps_id}", PRIMARY)]]))

    elif mode == "broadcast":
        context.user_data.pop("await", None)
        context.user_data["bc"] = (msg.chat_id, msg.message_id)
        context.user_data["bc_aud"] = "all"
        text, markup = bc_confirm_view(context)
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


# ---------------------------------------------------------------------------
# Existing admin VPS list (kept)
# ---------------------------------------------------------------------------
async def screen_admin_list(update: Update):
    if not admin_only(update):
        await show(update, "⛔ You are not authorized.", back_home())
        return
    instances = load_data()["instances"]
    if not instances:
        await show(update, panel("📭", "No VPS instances"), kb([adm_back()]))
        return
    lines = []
    for vps_id, info in sorted(instances.items(), key=lambda kv: int(kv[0])):
        state = VPS_STATES.get(vps_id, "stopped")
        lines.append(f"<code>{esc(vps_id)}</code> • <code>{esc(info.get('owner_id'))}</code> • "
                     f"{esc(info.get('os', 'Unknown'))} • {state_badge(state)}")
    body = "\n".join(lines)
    if len(body) > 3500:
        body = body[:3500] + "\n…"
    await show(update, panel("👑", "All VPS instances", body),
               kb([[btn("🛠 Manage a VPS", "a:pick", PRIMARY)],
                [btn("▶️ Start all", "A:bk:start", SUCCESS), btn("⏹ Stop all", "A:bk:stop", DANGER)],
                adm_back()]))


async def screen_admin_pick(update: Update):
    if not admin_only(update):
        await show(update, "⛔ You are not authorized.", back_home())
        return
    instances = load_data()["instances"]
    if not instances:
        await show(update, panel("📭", "No VPS instances"), kb([adm_back()]))
        return
    rows, row = [], []
    for vps_id in sorted(instances, key=int)[:48]:
        row.append(btn(f"#{vps_id}", f"v:menu:{vps_id}", PRIMARY))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(adm_back("a:list"))
    await show(update, panel("👑", "Admin manage", "Select a VPS 👇"), kb(rows))


# ---------------------------------------------------------------------------
# Channel events: leave / rejoin / join request
# ---------------------------------------------------------------------------
async def on_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    if not cm:
        return
    ch = DB.get_channel(cm.chat.id)
    if not ch:
        return
    user = cm.new_chat_member.user
    if user.is_bot:
        return
    was, now_ = member_status_ok(cm.old_chat_member), member_status_ok(cm.new_chat_member)
    MEMBER_CACHE.pop(user.id, None)
    if was and not now_:
        DB.remove_join_request(user.id, cm.chat.id)
        await handle_leave(context, user, dict(ch))
    elif now_ and not was:
        DB.remove_join_request(user.id, cm.chat.id)
        await handle_rejoin(context, user)


async def on_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    if not req or not DB.get_channel(req.chat.id):
        return
    uid = req.from_user.id
    DB.add_join_request(uid, req.chat.id)
    MEMBER_CACHE.pop(uid, None)
    if flag("auto_approve"):
        try:
            await req.approve()
        except TelegramError as exc:
            log.warning("auto-approve failed: %s", exc)
    await handle_rejoin(context, req.from_user)


# ---------------------------------------------------------------------------
# Commands & buttons
# ---------------------------------------------------------------------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not private_only(update):
        return await deny_group(update)
    referrer = None
    if context.args and context.args[0].startswith("ref_"):
        try:
            referrer = int(context.args[0][4:])
        except ValueError:
            pass
    if await gate(update, context, referrer):
        await screen_home(update)


def command(handler_fn):
    """Private-chat + force-join gate wrapper for plain commands."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not private_only(update):
            return await deny_group(update)
        if not await gate(update, context):
            return
        await handler_fn(update, context)
    return wrapper


async def cmd_deploy(update, context):
    await screen_os_picker(update, context)


async def cmd_vps(update, context):
    await screen_info(update)


async def cmd_terminal(update, context):
    await screen_terminal(update, context)


async def cmd_manage(update, context):
    await screen_manage(update)


async def cmd_referral(update, context):
    await screen_referral(update, context)


async def cmd_delete(update, context):
    vps_id, info = get_user_vps(update.effective_user.id)
    if not info:
        await show(update, panel("📭", "No VPS yet", "You do not have a VPS."), main_menu(update.effective_user.id))
        return
    await show(update, panel("⚠️", "Delete VPS?",
                             f"This permanently deletes VPS <b>#{esc(vps_id)}</b> and all its files."),
               confirm_menu("delete", vps_id))


async def cmd_admin(update, context):
    if not admin_only(update):
        return await show(update, "⛔ You are not authorized.", back_home())
    await adm_home(update)


async def cmd_adminlist(update, context):
    await screen_admin_list(update)


async def cmd_adminmanage(update, context):
    await screen_admin_pick(update)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.message or query.message.chat.type != ChatType.PRIVATE:
        await query.answer()
        return
    data = query.data or ""
    uid = update.effective_user.id

    if data == "verify":
        MEMBER_CACHE.pop(uid, None)
        if await gate(update, context):
            await query.answer("✅ Verified!")
            await screen_home(update)
        else:
            await query.answer("❌ Join all the channels first", show_alert=True)
        return

    await query.answer()
    if not await gate(update, context):
        return

    parts = data.split(":")
    kind = parts[0]
    if kind == "A":
        await on_admin_button(update, context, parts)
    elif kind == "m":
        target = parts[1]
        if target == "home":
            await screen_home(update)
        elif target == "deploy":
            await screen_os_picker(update, context)
        elif target == "info":
            await screen_info(update)
        elif target == "term":
            await screen_terminal(update, context)
        elif target == "manage":
            await screen_manage(update)
        elif target == "ref":
            await screen_referral(update, context)
    elif kind == "d" and len(parts) == 2:
        await do_deploy(update, context, parts[1])
    elif kind == "v" and len(parts) == 3:
        await handle_action(update, context, parts[2], parts[1])
    elif kind == "c" and len(parts) == 3:
        action, vps_id = parts[1], parts[2]
        info = get_vps(vps_id)
        if not info or not can_manage(update.effective_user, info):
            await show(update, "⛔ You are not allowed to manage this VPS.", back_home())
            return
        what = ("wipe the filesystem and reinstall the OS" if action == "reinstall"
                else "permanently delete this VPS and all its files")
        await show(update, panel("⚠️", "Are you sure?",
                                 f"This will {what} for VPS <b>#{esc(vps_id)}</b>.\nThis cannot be undone."),
                   confirm_menu(action, vps_id))
    elif kind == "y" and len(parts) == 3:
        if parts[1] in ("reinstall", "delete"):
            await handle_action(update, context, parts[2], parts[1])
    elif kind == "a":
        if parts[1] == "list":
            await screen_admin_list(update)
        elif parts[1] == "pick":
            await screen_admin_pick(update)


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=context.error)


async def post_init(app: Application):
    await app.bot.set_my_commands([
        BotCommand("start", "Open the main menu"),
        BotCommand("deploy", "Deploy your Linux VPS"),
        BotCommand("vps", "View your VPS info"),
        BotCommand("terminal", "Start / get your terminal link"),
        BotCommand("manage", "Manage your VPS"),
        BotCommand("referral", "Your referral link & progress"),
        BotCommand("delete", "Delete your VPS"),
        BotCommand("admin", "Admin panel"),
    ])
    me = await app.bot.get_me()
    log.info("Logged in as @%s", me.username)
    # plain asyncio tasks (app.create_task would block a graceful stop forever)
    for coro in (expiry_loop(app), backup_loop(app)):
        task = asyncio.create_task(coro)
        BG_TASKS.add(task)
        task.add_done_callback(BG_TASKS.discard)


async def post_shutdown(app: Application):
    for task in list(BG_TASKS):
        task.cancel()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    if platform.system() != "Linux":
        raise SystemExit("This bot must run on a Linux host.")
    if sys.version_info < (3, 11, 4):
        raise SystemExit("Python 3.11.4 or newer is required.")
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or getattr(config, "BOT_TOKEN", "")
    if not token or token.startswith("PUT_YOUR"):
        raise SystemExit("Set BOT_TOKEN in the config class at the top of this file (or TELEGRAM_BOT_TOKEN env var).")
    initialize()

    app = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)  # deploys take minutes; don't block other users
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    for name, fn in [
        ("deploy", cmd_deploy), ("vps", cmd_vps), ("terminal", cmd_terminal),
        ("manage", cmd_manage), ("referral", cmd_referral), ("delete", cmd_delete),
        ("admin", cmd_admin), ("adminlist", cmd_adminlist), ("adminmanage", cmd_adminmanage),
    ]:
        app.add_handler(CommandHandler(name, command(fn)))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(ChatMemberHandler(on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatJoinRequestHandler(on_join_request))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, on_message))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=Update.ALL_TYPES)
    if RESTART["requested"]:  # set by the admin Restart button
        log.info("Restarting…")
        logging.shutdown()
        os.execv(sys.executable, [sys.executable] + sys.argv)


if __name__ == "__main__":
    main()
