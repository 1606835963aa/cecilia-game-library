"""游戏库：扫描游戏文件夹，认出游戏（引擎、主程序、名字、版本），存进数据库。"""
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import struct
import subprocess
import threading
import unicodedata
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from auto_extract import (ROOT, SKIP_DIRS, android_root, game_label, game_source_label, games_root, is_temp_file,
                          load_config, prune_empty_parents, resolve_dir)

DB_PATH = ROOT / "data" / "library.db"
COVER_DIR = ROOT / "data" / "covers"

STATUSES = ("未玩", "在玩", "通关", "弃坑")

# 不是游戏主程序的 exe：汉化验证器、卸载、崩溃上报、运行库安装、更新器等
JUNK_EXE = re.compile(
    r"汉化|验证|破解|补丁|安装|更新|卸载|unins|uninstall|crash|notification_helper|"
    r"dxsetup|dxwebsetup|vc_?redist|setup|install|update|patch|-32\.exe$",
    re.I,
)
# 引擎自带、不需要提醒的辅助程序
ENGINE_HELPERS = re.compile(r"^(unitycrashhandler(32|64)?|notification_helper)\.exe$", re.I)
RUNNABLE_EXT = {".exe", ".bat", ".cmd", ".vbs", ".ps1", ".scr", ".com", ".msi"}

PLATFORM_SUFFIX = re.compile(r"[-_ ](pc|win|win32|win64|windows|market|mac|linux|all|android)$", re.I)
VERSION_TOKEN = r"(\d+(?:\.\d+){1,4}(?:[._-]?(?:alpha|beta|rc|fix|hotfix|patch)\d*|(?-i:[a-z]\d*)(?![A-Za-z]))?)"
VERSION_MARKER = r"(?:v(?:er(?:sion)?)?\.?|版本|バージョン)"
VERSION_RE = re.compile(r"[-_ ]v?(\d+(?:\.\d+)+(?-i:[a-z])?)(?=$|[-_ ])", re.I)
VERSION_BRACKET_RE = re.compile(r"[\[【(（]\s*(?:" + VERSION_MARKER + r"\s*[:：=]?\s*)?" + VERSION_TOKEN + r"\s*[\]】)）]", re.I)
VERSION_MARKED_RE = re.compile(r"(?:^|[\s_\-\[(【（\u3040-\u30ff\u4e00-\u9fff]|(?<=[0-9]))" + VERSION_MARKER + r"\s*[:：=]?\s*" + VERSION_TOKEN + r"(?=$|[\s_\-\])】）,\u3040-\u30ff\u4e00-\u9fff]|(?-i:[A-Z]))", re.I)
VERSION_BUILD_RE = re.compile(r"(?:^|[\s_\-\[(【（])(?:build|rev|r)\s*[:：.#_-]?\s*(\d{1,8}(?:\.\d+)*)(?=$|[\s_\-\])】）])", re.I)
VERSION_SINGLE_RE = re.compile(r"(?:^|[\s_\-\[(【（\u3040-\u30ff\u4e00-\u9fff])" + VERSION_MARKER + r"\s*[:：=]?\s*(\d{1,3}(?-i:[a-z])?)(?=$|[\s_\-\])】）\u3040-\u30ff\u4e00-\u9fff])", re.I)
VERSION_CJK_RE = re.compile(r"(?<=[\u3040-\u30ff\u4e00-\u9fff])\s*v?" + VERSION_TOKEN + r"(?=$|[\s_\-\])】）])", re.I)
VERSION_PLAIN_RE = re.compile(r"(?:^|[\s_\-])v?" + VERSION_TOKEN + r"(?=$|[\s_\-]|(?-i:[A-Z]))", re.I)
DATE_LIKE_VERSION = re.compile(r"^(?:19|20)\d{2}\.(?:0?[1-9]|1[0-2])\.(?:0?[1-9]|[12]\d|3[01])$")
UNITY_ENGINE_VERSION = re.compile(r"^(?:20\d{2}|6000)\.\d+\.\d+[abfp]\d+$", re.I)

_db_lock = threading.Lock()

# games 表里刮削和显示用的字段，老数据库启动时自动补上
EXTRA_COLUMNS = {
    "icon": "TEXT DEFAULT ''",            # 主程序或官网的小图标
    "hero": "TEXT DEFAULT ''",            # 游戏页面顶部的横幅大图
    "logo": "TEXT DEFAULT ''",            # 透明底的游戏 Logo
    "screenshots": "TEXT DEFAULT '[]'",   # 截图文件名列表
    "description": "TEXT DEFAULT ''",
    "developer": "TEXT DEFAULT ''",
    "released": "TEXT DEFAULT ''",
    "genres": "TEXT DEFAULT ''",          # 资料网站给的类型标签，用顿号分开
    "meta_source": "TEXT DEFAULT ''",     # 资料来源：steam / vndb，空 = 没匹配上网上的资料
    "meta_id": "TEXT DEFAULT ''",         # 在资料网站上的编号
    "scraped": "INTEGER DEFAULT 0",       # 1 = 本地资料已处理或已匹配，0 = 仍需补查
    "scrape_status": "TEXT DEFAULT ''",   # 区分未匹配、联网失败和用户主动清除，补查时不恢复已清除的资料
    "name_locked": "INTEGER DEFAULT 0",   # 1 = 名字手动改过，刮削不改名
    "version_locked": "INTEGER DEFAULT 0",  # 1 = 版本号手动改过，扫描不再自动覆盖
    "is_wishlist": "INTEGER DEFAULT 0",
    "wishlisted_at": "TEXT DEFAULT ''",
    "wish_version": "TEXT DEFAULT ''",
    "latest_version": "TEXT DEFAULT ''",
    "version_checked_at": "TEXT DEFAULT ''",
    "version_status": "TEXT DEFAULT ''",
    "version_evidence": "TEXT DEFAULT ''",
    "version_history": "TEXT DEFAULT '[]'",
    "group_id": "INTEGER REFERENCES game_groups(id) ON DELETE SET NULL",
}
# 刮削能写的字段
META_FIELDS = {"name", "cover", "hero", "logo", "screenshots", "description", "developer", "released",
               "genres", "meta_source", "meta_id", "scraped", "scrape_status", "icon"}
IMAGE_SIZES = {"cover": (900, 1350), "hero": (2560, 1440), "logo": (1200, 600), "shot": (1600, 900), "icon": (256, 256)}
# 引擎默认图标（Ren'Py、Godot、NW.js、RPG Maker MV/MZ）各尺寸像素指纹。
ENGINE_ICON_HASHES = frozenset({
    # Ren'Py runtime/renpy_icon.ico (16/32/48/256)
    "c0033ec048d689fa8d5bef11368ae713debabf6cce7eee1571b37158fbbbfbcc",
    "a1d97903ccbce2179f0f2b9ab7c759995e4b116ad82749183fe44bde36925a2c",
    "d9b5bcac59ea25761572abd2d17584502ac48a5ad11a5dea2482feae57beadfc",
    "a4588207125c073bbb9b11c2f1b9e9c01af5bbc305d3ab2aee9d090898958c90",
    # Godot platform/windows/godot.ico (16/32/48/64/128/256)
    "03aed84a38bc4ba45ea3cb11b99720a8e00183a6b21974a71e5d75aa45ca77a5",
    "aeae826cd91c376b20e26057781375098908a143ca28f5dbf351a1220ae40970",
    "2e3dc4c67d483209cc1b0b3fc30cd1403a2e76c2b1cb8d4ee36bf1c6e1942e56",
    "8f8003c39fa54d88d74677060866e312a89089b31de8c20924bebcd3ee4eb547",
    "0fadc037481d7202841d179f26fe15d77cce1fad4ba697875a6e3ab22b800e20",
    "2807032f439f514405cc2ca624b8c6b6d82af93afc08ba3dd861b052289a4e7e",
    # NW.js 默认灰蓝指南针图标 (256)
    "7665bd7c6e9bd04bf2614e31fd18a44c15663110d4d1fa46dfcb2340741c7ecb",
    # RPG Maker MV 默认主程序图标 (16/32/256) 与 icon/icon.png (128)
    "61b7be7cd4323e2b693a17cb64fe5c7f4e377432437634b1c84f73431f7925b5",
    "820cd5f987ed92624eb9c6594364496e96ff9770fe757f157b32c48b6d0c06ce",
    "6bc6422fd6e87b5b23d069fa562fee94e3a835529847224c19bd3b1aaa238c79",
    "12edb0fe10ac3ee1a4c990ed96bb432c83c6dd708d68225966c773811afc80fe",
    # RPG Maker MZ 默认 icon/icon.png (128)
    "ce3295aa7bedddc978b7a251b34a57e6afbc775a3749232f154d73aa62c2b211",
})
_engine_icon_cache = {}


# ---------------------------------------------------------------- 数据库
@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # 分组和图片请求会频繁查询，事务结束时立即释放 Windows 上的文件句柄。
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        yield conn


def init_db():
    with connect() as conn:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.OperationalError:
            pass
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS game_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                password_salt BLOB,
                password_hash BLOB
            );
            CREATE TABLE IF NOT EXISTS games (
                id INTEGER PRIMARY KEY,
                path TEXT UNIQUE NOT NULL,      -- 游戏文件夹（安卓游戏是 apk 文件），项目内的用相对路径
                name TEXT NOT NULL,
                version TEXT DEFAULT '',
                platform TEXT DEFAULT 'PC',     -- PC / 安卓
                engine TEXT DEFAULT '',
                exe TEXT DEFAULT '',            -- 主程序，相对游戏文件夹
                exe_locked INTEGER DEFAULT 0,   -- 1 = 手动指定过主程序，扫描时不再改
                status TEXT DEFAULT '未玩',
                rating INTEGER DEFAULT 0,
                tags TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                cover TEXT DEFAULT '',          -- 竖版封面，data/covers 里的文件名；名字带 -custom 的是手动换的
                size_bytes INTEGER DEFAULT 0,
                suspicious TEXT DEFAULT '[]',   -- 主程序以外的可执行文件
                ad_files INTEGER DEFAULT 0,     -- 广告链接（.url）个数
                missing INTEGER DEFAULT 0,      -- 1 = 文件夹已经不在了
                added_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY,
                game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                seconds INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_game ON sessions(game_id);
            """
        )
        have = {row["name"] for row in conn.execute("PRAGMA table_info(games)")}
        for column, definition in EXTRA_COLUMNS.items():
            if column not in have:
                conn.execute(f"ALTER TABLE games ADD COLUMN {column} {definition}")
        session_cols = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
        for column, definition in (
            ("note", "TEXT DEFAULT ''"),
            ("source", "TEXT DEFAULT 'auto'"),
            ("version", "TEXT DEFAULT ''"),
        ):
            if column not in session_cols:
                conn.execute(f"ALTER TABLE sessions ADD COLUMN {column} {definition}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_games_group ON games(group_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_started ON sessions(started_at)")
        # 图标单独放在 icon 里，cover 只放真正的封面
        conn.execute("UPDATE games SET icon=cover, cover='' WHERE cover LIKE '%-icon.png'")
        # 上次异常退出时没收尾的游玩记录，按已记下的时长补上结束时间
        for row in conn.execute("SELECT id, started_at, seconds FROM sessions WHERE ended_at IS NULL"):
            start = datetime.fromisoformat(row["started_at"])
            end = datetime.fromtimestamp(start.timestamp() + (row["seconds"] or 0))
            conn.execute("UPDATE sessions SET ended_at=? WHERE id=?", (now_str(end), row["id"]))


def now_str(dt=None):
    return (dt or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def to_rel(path):
    path = Path(path).resolve()
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def to_abs(stored):
    p = Path(stored)
    return p if p.is_absolute() else ROOT / p


# ---------------------------------------------------------------- 识别
def split_camel(text):
    return re.sub(r"(?<=[a-z'])(?=[A-Z])", " ", text)


def clean_version(raw):
    """统一清理版本号：去掉多余的 v/Ver 前缀，跳过日期、引擎版本和占位值。"""
    text = str(raw or "").strip().strip("[]()【】（）")
    if not text or len(text) > 80:
        return ""
    text = re.sub(r"^(?:v(?:er(?:sion)?)?\.?|版本|バージョン)\s*[:：=]?\s*(?=\d)", "", text, flags=re.I).strip()
    if not text or text.lower() in ("0", "0.0", "0.0.0", "none", "null", "unknown", "n/a"):
        return ""
    if DATE_LIKE_VERSION.fullmatch(text) or UNITY_ENGINE_VERSION.fullmatch(text):
        return ""
    return text[:80]


def extract_version(text):
    """从标题、文件夹名或游戏内部标题中尽量准确地提取版本号。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    # 1. 带明确版本词（v/ver/version/版本）
    for pattern in (VERSION_MARKED_RE, VERSION_BRACKET_RE, VERSION_BUILD_RE, VERSION_SINGLE_RE, VERSION_CJK_RE, VERSION_PLAIN_RE):
        matches = [clean_version(m.group(1)) for m in pattern.finditer(raw)]
        matches = [v for v in matches if v]
        if matches:
            return matches[-1]
    return ""


def parse_name(raw):
    """从文件夹名拆出游戏名和版本号：SummerMemories-1.5.2-pc → Summer Memories / 1.5.2"""
    text = raw.strip()
    while PLATFORM_SUFFIX.search(text):
        text = PLATFORM_SUFFIX.sub("", text)
    version = ""
    matches = list(VERSION_RE.finditer(text))
    if matches:
        m = matches[-1]
        cand = clean_version(m.group(1))
        if cand:
            version = cand
            text = text[: m.start()]
    if not version:
        for pattern in (VERSION_BRACKET_RE, VERSION_MARKED_RE, VERSION_BUILD_RE, VERSION_CJK_RE, VERSION_PLAIN_RE):
            ms = list(pattern.finditer(text))
            if ms:
                m = ms[-1]
                cand = clean_version(m.group(1))
                if cand:
                    version = cand
                    # 只有版本号在尾部时才顺带裁掉，避免误伤标题中间的内容
                    if m.end() >= len(text.rstrip()):
                        text = text[: m.start()]
                    break
    name = split_camel(text.replace("_", " ")).strip(" -._")
    return (name or raw), version


def _files_and_dirs(folder):
    files, dirs = {}, {}
    try:
        for entry in os.scandir(folder):
            if entry.is_file():
                files[entry.name.lower()] = entry.name
            elif entry.is_dir():
                dirs[entry.name.lower()] = entry.name
    except OSError:
        pass
    return files, dirs


def has_embedded_pck(path):
    """单文件 Godot 导出会把 .pck 拼在 .exe 末尾，最后 4 字节与资源包开头都是 GDPC。"""
    try:
        size = path.stat().st_size
        if size < 28:
            return False
        with open(path, "rb") as f:
            f.seek(-12, 2)
            pck_size, magic = struct.unpack("<Q4s", f.read(12))
            if magic != b"GDPC" or pck_size < 16 or pck_size + 12 > size:
                return False
            f.seek(size - 12 - pck_size)
            return f.read(4) == b"GDPC"
    except OSError:
        return False


def detect_engine(folder, files, dirs):
    exe_stems = {Path(n).stem.lower(): files[n] for n in files if n.endswith(".exe")}
    if "renpy" in dirs and "game" in dirs:
        preferred = [exe_stems[s] for s in exe_stems if f"{s}.py" in files]
        return "Ren'Py", preferred
    pck = [Path(n).stem for n in files if n.endswith(".pck")]
    if pck:
        return "Godot", [exe_stems[s] for s in pck if s in exe_stems]
    if "unityplayer.dll" in files:
        return "Unity", [exe_stems[s] for s in exe_stems if f"{s}_data" in dirs]
    if (folder / "www" / "js" / "rpg_core.js").exists() or (folder / "js" / "rmmz_core.js").exists():
        return "RPG Maker MV/MZ", [exe_stems[s] for s in ("game",) if s in exe_stems]
    if any(n.endswith((".rgss3a", ".rgss2a", ".rgssad")) for n in files) or ("game.ini" in files and "data" in dirs):
        return "RPG Maker VX/XP", [exe_stems[s] for s in ("game",) if s in exe_stems]
    if "engine" in dirs:
        return "Unreal", []
    if "nw.dll" in files and "package.json" in files:
        return "HTML (NW.js)", []
    embedded_godot = [
        files[n] for n in sorted(files)
        if n.endswith(".exe") and not JUNK_EXE.search(n) and not ENGINE_HELPERS.match(n)
        and has_embedded_pck(folder / files[n])
    ]
    if embedded_godot:
        return "Godot", embedded_godot
    return "", []


def pick_exe(files, preferred):
    for name in preferred:
        if not JUNK_EXE.search(name):
            return name
    candidates = [files[n] for n in files if n.endswith(".exe") and not JUNK_EXE.search(n) and not ENGINE_HELPERS.match(n)]
    return candidates[0] if len(candidates) == 1 else (sorted(candidates, key=len)[0] if candidates else "")


def is_utility_or_promo_dir(files, dirs, engine):
    """过滤 7-Zip / Bandizip / WinRAR / MTool 以及论坛推广安装目录，避免误扫进游戏库。"""
    file_set = set(files)
    dir_set = set(dirs)
    if "mtoolstartok" in file_set or "mtool.exe" in file_set:
        return True
    if {"nw.dll", "packagev.json"}.issubset(file_set) and {"gamelib", "gamesavebackup"}.issubset(dir_set):
        return True
    if {"7z.exe", "7z.dll"}.issubset(file_set) and bool({"7zfm.exe", "7zg.exe", "7-zip.chm"} & file_set):
        return True
    if "bandizip.exe" in file_set and bool({"bz.exe", "ark.x64.dll", "ark.x86.dll"} & file_set):
        return True
    if "winrar.exe" in file_set and bool({"rar.exe", "unrar.exe", "default.sfx"} & file_set):
        return True
    if "promotion.json" in file_set and not engine:
        if "laowang.exe" in file_set or any(n.endswith(".bat") for n in file_set) or not any(n.endswith(".dll") for n in file_set):
            return True
    return False


def _renpy_version(folder):
    opts = folder / "game" / "options.rpy"
    if opts.is_file():
        try:
            if opts.stat().st_size <= 256 * 1024:
                text = opts.read_text(encoding="utf-8", errors="replace")
                m = re.search(r'^\s*define\s+config\.version\s*=\s*(?:_\()?\s*["\']([^"\']+)["\']', text, re.M)
                if m:
                    ver = clean_version(m.group(1))
                    if ver:
                        return ver
        except OSError:
            pass
    return ""


def _godot_version(folder, exe):
    if not exe:
        return ""
    exe_path = folder / exe
    pck = exe_path.with_suffix(".pck")
    start = 0
    target = pck if pck.is_file() else None
    if target is None and exe_path.is_file():
        try:
            with open(exe_path, "rb") as f:
                f.seek(-12, 2)
                size, magic = struct.unpack("<Q4s", f.read(12))
                if magic == b"GDPC" and size >= 16:
                    target = exe_path
                    start = f.tell() - 12 - size
        except OSError:
            return ""
    if target is None:
        return ""
    try:
        with open(target, "rb") as f:
            f.seek(start)
            magic, fmt = struct.unpack("<4sI", f.read(8))
            if magic != b"GDPC":
                return ""
            f.read(12)
            flags, base = struct.unpack("<IQ", f.read(12)) if fmt >= 2 else (0, 0)
            if flags & 1:
                return ""
            if fmt >= 3:
                (dir_offset,) = struct.unpack("<Q", f.read(8))
                f.seek(start + dir_offset)
            else:
                f.read(64)
            (count,) = struct.unpack("<I", f.read(4))
            probe = None
            for _ in range(min(count, 500000)):
                (n,) = struct.unpack("<I", f.read(4))
                name = f.read(n).rstrip(b"\0").decode("utf-8", "replace").removeprefix("res://")
                offset, size = struct.unpack("<QQ", f.read(16))
                f.read(16)
                entry_flags = struct.unpack("<I", f.read(4))[0] if fmt >= 2 else 0
                if name == "project.binary" and not (entry_flags & 1) and size <= 2 * 1024 * 1024:
                    probe = (offset, size)
                    break
            if not probe:
                return ""
            data = b""
            for b in dict.fromkeys((start + base, start, 0)):
                f.seek(b + probe[0])
                head = f.read(4)
                if head == b"ECFG":
                    data = head + f.read(probe[1] - 4)
                    break
            if len(data) < 8 or data[:4] != b"ECFG":
                return ""
            (ecount,) = struct.unpack_from("<I", data, 4)
            pos = 8
            for _ in range(ecount):
                if pos + 4 > len(data):
                    break
                (klen,) = struct.unpack_from("<I", data, pos)
                key = data[pos + 4:pos + 4 + klen]
                pos += 4 + klen
                if pos + 4 > len(data):
                    break
                (vlen,) = struct.unpack_from("<I", data, pos)
                value = data[pos + 4:pos + 4 + vlen]
                pos += 4 + vlen
                if key == b"application/config/version" and len(value) >= 8:
                    if struct.unpack_from("<I", value)[0] & 0xFF == 4:
                        (slen,) = struct.unpack_from("<I", value, 4)
                        return clean_version(value[8:8 + slen].decode("utf-8", "replace"))
    except (OSError, struct.error, ValueError):
        return ""
    return ""


def _rpgmaker_or_nw_version(folder):
    # 优先从 System.json 的游戏标题和 package.json 的窗口标题提取明确版本号，其次看 package.json 的 version 字段。
    pkg_version = ""
    for base in (folder, folder / "www"):
        sys_json = base / "data" / "System.json"
        if sys_json.is_file():
            try:
                if sys_json.stat().st_size <= 2 * 1024 * 1024:
                    data = json.loads(sys_json.read_text(encoding="utf-8-sig", errors="replace"))
                    if isinstance(data, dict):
                        ver = extract_version(data.get("gameTitle") or "")
                        if ver:
                            return ver
            except (OSError, ValueError):
                pass
        pkg = base / "package.json"
        if pkg.is_file():
            try:
                if pkg.stat().st_size <= 128 * 1024:
                    data = json.loads(pkg.read_text(encoding="utf-8-sig", errors="replace"))
                    if isinstance(data, dict):
                        win_title = (data.get("window") or {}).get("title") or ""
                        ver = extract_version(win_title)
                        if ver:
                            return ver
                        if not pkg_version and data.get("version"):
                            pkg_version = clean_version(data.get("version"))
            except (OSError, ValueError):
                pass
    return pkg_version


def _ini_version(folder):
    ini = folder / "Game.ini"
    if not ini.is_file():
        return ""
    try:
        if ini.stat().st_size > 64 * 1024:
            return ""
        raw = ini.read_bytes()
    except OSError:
        return ""
    for enc in ("utf-8", "cp932", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return ""
    m = re.search(r"^Title=(.+)$", text, re.M)
    return extract_version(m.group(1)) if m else ""


def _unity_version(folder):
    """从 Unity *_Data/globalgamemanagers 的 PlayerSettings 中读取 bundleVersion（跳过引擎版本号）。"""
    for info in folder.glob("*_Data/app.info"):
        try:
            lines = info.read_text(encoding="utf-8", errors="replace").splitlines()
            product = lines[1].strip() if len(lines) >= 2 else ""
            ggm = info.parent / "globalgamemanagers"
            if not product or not ggm.is_file():
                continue
            with open(ggm, "rb") as f:
                raw = f.read(4 * 1024 * 1024)
            prod_b = product.encode("utf-8")
            idx = raw.find(struct.pack("<I", len(prod_b)) + prod_b)
            if idx < 0:
                continue
            window = raw[idx:idx + 4096]
            cands = []
            pos = 0
            while pos + 4 <= len(window):
                slen = struct.unpack_from("<I", window, pos)[0]
                if 1 <= slen <= 40 and pos + 4 + slen <= len(window):
                    chunk = window[pos + 4:pos + 4 + slen]
                    if all(32 <= b < 127 for b in chunk):
                        txt = chunk.decode("ascii")
                        if re.fullmatch(r"[vV]?\d+(?:\.\d+){1,3}(?:[a-zA-Z0-9._-]{0,12})?", txt) and not UNITY_ENGINE_VERSION.fullmatch(txt):
                            cands.append((pos, txt))
                pos += 4
            # Unity 序列化中连续的 3 个紧邻版本串最后一个即为 bundleVersion。
            for i in range(len(cands) - 2):
                p0, _ = cands[i]
                p1, _ = cands[i + 1]
                p2, v2 = cands[i + 2]
                if 4 <= p1 - p0 <= 24 and 4 <= p2 - p1 <= 24:
                    ver = clean_version(v2)
                    if ver:
                        return ver
        except (OSError, ValueError, struct.error):
            continue
    return ""


def _version_file(folder):
    for name in ("version.txt", "ver.txt", "VERSION", "VERSION.txt"):
        p = folder / name
        if p.is_file():
            try:
                if p.stat().st_size <= 4096:
                    first = p.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                    if first:
                        line = first[0].strip()
                        ver = extract_version(line) or (clean_version(line) if re.fullmatch(r"[vV]?\d+(?:\.\d+){0,4}[a-z0-9._-]*", line) else "")
                        if ver:
                            return ver
            except OSError:
                continue
    return ""


def detect_local_version(folder, engine="", exe=""):
    """只读读取游戏内部配置文件中的版本号，不运行任何游戏文件。"""
    folder = Path(folder)
    if not folder.is_dir():
        return ""
    ver = ""
    if engine == "Ren'Py":
        ver = _renpy_version(folder)
    elif engine == "Godot":
        ver = _godot_version(folder, exe)
    elif engine in ("RPG Maker MV/MZ", "HTML (NW.js)"):
        ver = _rpgmaker_or_nw_version(folder)
    elif engine == "RPG Maker VX/XP":
        ver = _ini_version(folder)
    elif engine == "Unity":
        ver = _unity_version(folder)
    return ver or _version_file(folder)


def _read_axml_strings(data, offset, size):
    """解析 Android 二进制 XML 的字符串池。"""
    if offset + 28 > len(data):
        return []
    str_count, _, flags, strings_start = struct.unpack_from("<IIII", data, offset + 8)
    utf8 = bool(flags & 0x100)
    offsets_base = offset + 28
    pool_base = offset + strings_start
    result = []
    for i in range(min(str_count, 50000)):
        if offsets_base + (i + 1) * 4 > offset + size:
            break
        rel = struct.unpack_from("<I", data, offsets_base + i * 4)[0]
        p = pool_base + rel
        if p >= offset + size:
            result.append("")
            continue
        if utf8:
            # UTF-8 编码：先字符数、再字节数，各自 1 或 2 字节
            if p >= len(data):
                result.append("")
                continue
            p += 2 if (data[p] & 0x80) else 1
            if p >= len(data):
                result.append("")
                continue
            if data[p] & 0x80:
                if p + 1 >= len(data):
                    result.append("")
                    continue
                blen = ((data[p] & 0x7F) << 8) | data[p + 1]
                p += 2
            else:
                blen = data[p]
                p += 1
            result.append(data[p:p + blen].decode("utf-8", "replace"))
        else:
            if p + 2 > len(data):
                result.append("")
                continue
            clen = struct.unpack_from("<H", data, p)[0]
            p += 2
            if clen & 0x8000:
                if p + 2 > len(data):
                    result.append("")
                    continue
                clen = ((clen & 0x7FFF) << 16) | struct.unpack_from("<H", data, p)[0]
                p += 2
            result.append(data[p:p + clen * 2].decode("utf-16le", "replace"))
    return result


def extract_apk_version(apk_path):
    """从 APK 的 AndroidManifest.xml（二进制 XML）读取 android:versionName。"""
    try:
        with zipfile.ZipFile(apk_path, "r") as zf:
            info = zf.getinfo("AndroidManifest.xml")
            if info.file_size > 2 * 1024 * 1024:
                return ""
            data = zf.read(info)
    except (OSError, KeyError, zipfile.BadZipFile):
        return ""
    if len(data) < 8 or struct.unpack_from("<H", data, 0)[0] != 0x0003:
        return ""
    strings = []
    pos = 8
    while pos + 8 <= len(data):
        ctype, hdr_size, csize = struct.unpack_from("<HHI", data, pos)
        if csize < 8 or pos + csize > len(data):
            break
        if ctype == 0x0001 and not strings:
            strings = _read_axml_strings(data, pos, csize)
        elif ctype == 0x0102 and strings and pos + 36 <= len(data):
            # START_TAG chunk：查找 manifest 标签里的 versionName 属性
            name_idx = struct.unpack_from("<I", data, pos + 20)[0]
            tag_name = strings[name_idx] if name_idx < len(strings) else ""
            if tag_name == "manifest":
                attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, pos + 24)
                base = pos + hdr_size + attr_start
                attr_size = attr_size or 20
                for i in range(attr_count):
                    apos = base + i * attr_size
                    if apos + 20 > pos + csize:
                        break
                    _, aname_idx, raw_val_idx, _, _, dtype, dval = struct.unpack_from("<IIIHBBI", data, apos)
                    aname = strings[aname_idx] if aname_idx < len(strings) else ""
                    if aname == "versionName":
                        if raw_val_idx < len(strings):
                            return clean_version(strings[raw_val_idx])
                        if dtype == 3 and dval < len(strings):
                            return clean_version(strings[dval])
                break
        pos += csize
    return ""


def resolve_local_version(folder, name_version, engine="", exe=""):
    """优先保留文件夹名里的版本号，缺失时再回退压缩包原名和游戏内部配置文件。"""
    if name_version:
        return name_version
    source_name = game_source_label(folder)
    if source_name:
        ver = extract_version(source_name)
        if ver:
            return ver
    return detect_local_version(folder, engine, exe)


def detect_game(folder):
    """文件夹是一个游戏就返回识别结果，否则返回 None。"""
    files, dirs = _files_and_dirs(folder)
    if not any(n.endswith(".exe") for n in files):
        return None
    engine, preferred = detect_engine(folder, files, dirs)
    if is_utility_or_promo_dir(files, dirs, engine):
        return None
    exe = pick_exe(files, preferred)
    if not exe:
        return None
    # 认不出引擎时，要求有 dll 或子文件夹，避免把只装着一个汉化工具的文件夹当成游戏
    if not engine and not dirs and not any(n.endswith(".dll") for n in files) and ".game-library.json" not in files:
        return None
    name, version = parse_name(game_label(folder))
    version = resolve_local_version(folder, version, engine, exe)
    return {
        "path": folder,
        "name": name,
        "version": version,
        "platform": "PC",
        "engine": engine,
        "exe": exe,
        **scan_extras(folder, files, exe),
    }


def scan_extras(folder, files, exe):
    suspicious = sorted(
        files[n]
        for n in files
        if Path(n).suffix in RUNNABLE_EXT and files[n] != exe and not ENGINE_HELPERS.match(n)
    )
    ads = sum(1 for n in files if n.endswith(".url"))
    return {"suspicious": suspicious, "ad_files": ads}


def apk_entry(path):
    name, version = parse_name(path.stem)
    if not version:
        version = extract_apk_version(path)
    return {"path": path, "name": name, "version": version, "platform": "安卓",
            "engine": "", "exe": "", "suspicious": [], "ad_files": 0}


def is_skipped_dir(folder):
    files, dirs = _files_and_dirs(folder)
    engine, _ = detect_engine(folder, files, dirs)
    return is_utility_or_promo_dir(files, dirs, engine)


def find_games(root, max_depth):
    """从监视目录往下找游戏；认出一个游戏或工具/推广目录后不再往它里面找。"""
    def walk(folder, depth):
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name.lower())
        except OSError:
            return
        for entry in entries:
            if is_temp_file(entry.name):
                continue
            if entry.is_file() and entry.name.lower().endswith(".apk"):
                yield apk_entry(Path(entry.path))
        for entry in entries:
            if not entry.is_dir() or entry.name in SKIP_DIRS or entry.name.startswith("."):
                continue
            sub = Path(entry.path)
            if is_skipped_dir(sub):
                continue
            game = detect_game(sub)
            if game:
                yield game
            elif depth < max_depth:
                yield from walk(sub, depth + 1)

    yield from walk(root, 1)


def folder_size(path):
    if path.is_file():
        return path.stat().st_size
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for f in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
    return total


def list_exes(folder, limit=200):
    """游戏文件夹里所有 exe（往下 3 层），给“手动指定主程序”用。"""
    found = []
    base_depth = len(folder.parts)
    for dirpath, dirnames, filenames in os.walk(folder):
        if len(Path(dirpath).parts) - base_depth >= 3:
            dirnames[:] = []
        for f in filenames:
            if f.lower().endswith(".exe"):
                found.append(str((Path(dirpath) / f).relative_to(folder)))
                if len(found) >= limit:
                    return found
    return sorted(found, key=lambda p: (p.count(os.sep), p.lower()))


# ---------------------------------------------------------------- 低完整性标签
LOW_INTEGRITY_SID = "S-1-16-4096"


def has_low_label(path):
    """文件是否带“低完整性”标签。

    Windows 启动程序时，权限取“当前用户”和“exe 文件标签”里较低的那个。
    带这个标签的 exe 会以低权限运行，写不了 AppData，游戏会报错或闪退。
    在沙盒工具（比如 Codex）的工作文件夹里解压的文件会带上它，移动文件夹时标签也跟着走。
    """
    try:
        import win32security

        sd = win32security.GetNamedSecurityInfo(
            str(path), win32security.SE_FILE_OBJECT, win32security.LABEL_SECURITY_INFORMATION
        )
        sacl = sd.GetSecurityDescriptorSacl()
        if not sacl:
            return False
        return any(
            win32security.ConvertSidToStringSid(sacl.GetAce(i)[-1]) == LOW_INTEGRITY_SID
            for i in range(sacl.GetAceCount())
        )
    except Exception:
        return False


def clear_low_label(folder):
    """把整个游戏文件夹恢复成普通权限：先改回继承上级文件夹的权限，再把级别设为正常（中）。"""
    for args in (["/reset"], ["/setintegritylevel", "M"]):
        subprocess.run(
            ["icacls", str(folder), *args, "/T", "/C", "/Q"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    return not any(has_low_label(p) for p in (folder, *Path(folder).glob("*.exe")))


def ensure_normal_integrity(folder, exe):
    """主程序带低完整性标签就修好整个游戏文件夹；返回 True 表示这次修过。"""
    if exe and has_low_label(Path(folder) / exe):
        clear_low_label(folder)
        return True
    return False


# ---------------------------------------------------------------- 封面
def _icon_pixel_hash(image):
    from PIL import Image

    # 透明区域的隐藏颜色可能不同，合成到同一底色后再比对。
    background = Image.new("RGBA", image.size, "white")
    pixels = Image.alpha_composite(background, image.convert("RGBA")).convert("RGB")
    return hashlib.sha256(pixels.tobytes()).hexdigest()


def is_engine_icon_image(image):
    if image.width != image.height or image.width not in (16, 32, 48, 64, 128, 256):
        return False
    return _icon_pixel_hash(image) in ENGINE_ICON_HASHES


def is_engine_icon(name):
    """只认像素一致的引擎默认图标，不能仅凭引擎名称替换游戏自己的图标。"""
    if not name:
        return False
    path = COVER_DIR / name
    try:
        st = path.stat()
    except OSError:
        return False
    key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _engine_icon_cache.get(key)
    if cached is not None:
        return cached
    from PIL import Image

    try:
        with Image.open(path) as image:
            result = is_engine_icon_image(image)
    except (OSError, ValueError, Image.DecompressionBombError):
        result = False
    if len(_engine_icon_cache) > 2048:
        _engine_icon_cache.clear()
    _engine_icon_cache[key] = result
    return result


def _safe_subpath(root, rel):
    if not rel or not isinstance(rel, str):
        return None
    try:
        root_resolved = Path(root).resolve()
        target = (root_resolved / rel.strip()).resolve()
    except OSError:
        return None
    if root_resolved not in target.parents or not target.is_file():
        return None
    return target


def find_engine_icon_candidates(folder, engine=""):
    """查找 RPG Maker / NW.js 与 Ren'Py 在游戏目录中声明的真实窗口图标文件。"""
    folder = Path(folder)
    candidates = []
    if engine in ("RPG Maker MV/MZ", "HTML (NW.js)", ""):
        for pkg_dir in (folder, folder / "www"):
            pkg = pkg_dir / "package.json"
            if pkg.is_file():
                try:
                    if pkg.stat().st_size <= 64 * 1024:
                        data = json.loads(pkg.read_text(encoding="utf-8-sig", errors="replace"))
                        win_icon = (data.get("window") or {}).get("icon") if isinstance(data, dict) else ""
                        hit = _safe_subpath(pkg_dir, win_icon)
                        if hit:
                            candidates.append(hit)
                except (OSError, ValueError):
                    pass
        for rel in ("www/icon/icon.png", "icon/icon.png"):
            hit = _safe_subpath(folder, rel)
            if hit:
                candidates.append(hit)
    if engine in ("Ren'Py", "") and (folder / "game").is_dir():
        opts = folder / "game" / "options.rpy"
        if opts.is_file():
            try:
                if opts.stat().st_size <= 256 * 1024:
                    text = opts.read_text(encoding="utf-8", errors="replace")
                    m = re.search(r'^\s*define\s+config\.window_icon\s*=\s*["\']([^"\']+)["\']', text, re.M)
                    if m:
                        hit = _safe_subpath(folder / "game", m.group(1))
                        if hit:
                            candidates.append(hit)
            except OSError:
                pass
        for base in ("game/gui/window_icon", "window_icon"):
            for ext in (".png", ".jpg", ".jpeg", ".webp"):
                hit = _safe_subpath(folder, base + ext)
                if hit:
                    candidates.append(hit)
    return list(dict.fromkeys(candidates))


def extract_engine_icon(folder, out_path, engine=""):
    """从游戏自带的引擎窗口图标文件中挑一张非默认图标，缩放到合适大小存成 png。"""
    try:
        from PIL import Image
    except ImportError:
        return False
    for path in find_engine_icon_candidates(folder, engine):
        try:
            with Image.open(path) as image:
                image.load()
                if min(image.width, image.height) < 32 or is_engine_icon_image(image):
                    continue
                img = image.convert("RGBA")
                img.thumbnail(IMAGE_SIZES["icon"])
                out_path.parent.mkdir(parents=True, exist_ok=True)
                img.save(out_path, "PNG", optimize=True)
                return True
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
    return False


def pick_local_icon(game_id, folder, exe, engine="", current_icon=""):
    """优先保留自定义主程序图标；若无图标或只有引擎默认图标，则改用游戏目录自带的窗口图标。"""
    folder = Path(folder)
    exe_name = f"{game_id}-icon.png"
    game_name = f"{game_id}-game-icon.png"
    # 旧记录主程序未变且当前是引擎默认图标时，只尝试升级为游戏自带图标，不重复读写原文件。
    if current_icon == exe_name and (COVER_DIR / exe_name).is_file() and is_engine_icon(exe_name):
        if extract_engine_icon(folder, COVER_DIR / game_name, engine):
            return game_name
        return ""
    exe_ok = bool(exe and extract_icon(folder / exe, COVER_DIR / exe_name))
    if exe_ok and not is_engine_icon(exe_name):
        (COVER_DIR / game_name).unlink(missing_ok=True)
        return exe_name
    if extract_engine_icon(folder, COVER_DIR / game_name, engine):
        return game_name
    return exe_name if exe_ok else ""


def extract_icon(exe_path, out_path):
    """从 exe 里取出最大的那个图标存成 png。只把 exe 当数据读，不会运行它。"""
    try:
        import win32api
        import win32con
        from PIL import Image
    except ImportError:
        return False
    try:
        handle = win32api.LoadLibraryEx(str(exe_path), 0, win32con.LOAD_LIBRARY_AS_DATAFILE)
    except Exception:
        return False
    try:
        groups = win32api.EnumResourceNames(handle, win32con.RT_GROUP_ICON)
        if not groups:
            return False
        group = win32api.LoadResource(handle, win32con.RT_GROUP_ICON, groups[0])
        count = struct.unpack_from("<H", group, 4)[0]
        entries = []
        for i in range(count):
            w, h, colors, _, planes, bits, size, icon_id = struct.unpack_from("<BBBBHHIH", group, 6 + i * 14)
            entries.append(((w or 256), bits, w, h, colors, planes, icon_id))
        side, bits, w, h, colors, planes, icon_id = max(entries)
        data = win32api.LoadResource(handle, win32con.RT_ICON, icon_id)
        ico = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", w, h, colors, 0, planes, bits, len(data), 22) + data
        img = Image.open(io.BytesIO(ico))
        img.load()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.convert("RGBA").save(out_path, "PNG")
        return True
    except Exception:
        return False
    finally:
        win32api.FreeLibrary(handle)


CUSTOM_IMAGE_KINDS = ("cover", "hero")


def refresh_icon(conn, game_id, folder, exe, engine=""):
    """按当前主程序与引擎窗口图标重新取图标。"""
    name = pick_local_icon(game_id, folder, exe, engine)
    if name:
        conn.execute("UPDATE games SET icon=? WHERE id=?", (name, game_id))


def refresh_icons_outside_lock(tasks):
    """在数据库锁外提取主程序和引擎图标，完成后短时间加锁写回，避免扫描和导入阻塞界面。"""
    updated = []
    for task in tasks:
        if len(task) == 3:
            game_id, folder, exe = task
            engine, current_icon = "", ""
        else:
            game_id, folder, exe, engine, current_icon = task
        if not exe and not engine:
            continue
        name = pick_local_icon(game_id, folder, exe, engine, current_icon)
        if name and name != current_icon:
            updated.append((name, game_id))
    if updated:
        with _db_lock, connect() as conn:
            conn.executemany("UPDATE games SET icon=? WHERE id=?", updated)


def save_image(img, name, kind):
    """把图片缩到合适大小存进 data/covers；Logo 要保留透明底，存 png，其余存 jpg。"""
    COVER_DIR.mkdir(parents=True, exist_ok=True)
    img.thumbnail(IMAGE_SIZES[kind])
    if name.endswith(".png"):
        img.convert("RGBA").save(COVER_DIR / name, "PNG", optimize=True)
    else:
        img.convert("RGB").save(COVER_DIR / name, "JPEG", quality=86)
    return name


def save_custom_image(game_id, raw, kind):
    """手动换的封面（cover）或横幅大图（hero）。"""
    if kind not in CUSTOM_IMAGE_KINDS:
        raise ValueError("不支持的图片类型")
    from PIL import Image

    img = Image.open(io.BytesIO(raw))
    img.load()
    name = save_image(img, f"{game_id}-{kind}-custom.jpg", kind)
    with _db_lock, connect() as conn:
        conn.execute(f"UPDATE games SET {kind}=? WHERE id=?", (name, game_id))
    return name


def reset_image(game_id, kind):
    """去掉手动换的图，换回刮削到的那张（没有就空着）。"""
    if kind not in CUSTOM_IMAGE_KINDS:
        raise ValueError("不支持的图片类型")
    scraped = f"{game_id}-{kind}.jpg"
    with _db_lock, connect() as conn:
        conn.execute(f"UPDATE games SET {kind}=? WHERE id=?",
                     (scraped if (COVER_DIR / scraped).exists() else "", game_id))
    (COVER_DIR / f"{game_id}-{kind}-custom.jpg").unlink(missing_ok=True)


# ---------------------------------------------------------------- 扫描入库
def watch_roots():
    """游戏输出目录、额外游戏目录和安卓目录，不扫描下载区。"""
    cfg = load_config()
    roots = list(dict.fromkeys([games_root(cfg), *(resolve_dir(w) for w in cfg.get("watch_dirs") or [])]))
    android = android_root(cfg)
    if not any(r == android or r in android.parents for r in roots):
        roots.append(android)
    return roots, int(cfg.get("scan_depth", 6))


def scan(full=False):
    """扫一遍监视目录：新游戏入库，已有的更新信息，不见了的标记出来。

    full=True 时重新统计所有游戏的占用空间（慢一些）。
    """
    roots, depth = watch_roots()
    found = []
    for root in roots:
        if root.is_dir():
            found.extend(find_games(root, depth))

    # 先在数据库锁外完成目录体积统计与权限修复，避免刷新时长时间堵住读写请求。
    with connect() as conn:
        snapshot = {row["path"]: dict(row) for row in conn.execute("SELECT path, platform FROM games WHERE is_wishlist=0")}
    gone_keys = {(Path(rel).name.lower(), row["platform"]) for rel, row in snapshot.items() if not to_abs(rel).exists()}
    prepared_sizes = {}
    checked_integrity = set()
    for g in found:
        rel = to_rel(g["path"])
        is_new = rel not in snapshot and (Path(rel).name.lower(), g["platform"]) not in gone_keys
        if full or is_new:
            prepared_sizes[rel] = folder_size(g["path"])
        if is_new and g["platform"] == "PC":
            ensure_normal_integrity(g["path"], g["exe"])
            checked_integrity.add(rel)

    added, added_ids = [], []
    icon_tasks = []
    with _db_lock, connect() as conn:
        existing = {row["path"]: row for row in conn.execute("SELECT * FROM games WHERE is_wishlist=0")}
        # 文件夹（或 apk）被挪了位置：按名字认回原来那条记录，资料和游玩时长都留着
        gone = {}
        for rel, row in existing.items():
            if not to_abs(rel).exists():
                gone.setdefault((Path(rel).name.lower(), row["platform"]), row)
        seen = set()
        for g in found:
            rel = to_rel(g["path"])
            seen.add(rel)
            row = existing.get(rel)
            extras = (json.dumps(g["suspicious"], ensure_ascii=False), g["ad_files"])
            if row is None:
                moved = gone.pop((Path(rel).name.lower(), g["platform"]), None)
                if moved:
                    conn.execute("UPDATE games SET path=?, missing=0 WHERE id=?", (rel, moved["id"]))
                    seen.add(moved["path"])
                    continue
                added.append(g["name"])
                gid = insert_game(
                    conn, g, size_bytes=prepared_sizes.get(rel),
                    check_integrity=rel not in checked_integrity, extract_icon_now=False,
                )
                added_ids.append(gid)
                icon_tasks.append((gid, g["path"], g["exe"], g["engine"], ""))
                continue
            updates = {"missing": 0, "suspicious": extras[0], "ad_files": extras[1]}
            if not row["exe_locked"] and row["exe"] != g["exe"]:
                updates.update(exe=g["exe"], engine=g["engine"])
            elif not row["engine"] and g["engine"]:
                updates["engine"] = g["engine"]
            if not row["version"] and not row["version_locked"] and g["version"]:
                updates["version"] = g["version"]
            if full:
                updates["size_bytes"] = prepared_sizes.get(rel, row["size_bytes"])
            sets = ", ".join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE games SET {sets} WHERE id=?", (*updates.values(), row["id"]))
            cur_icon = row["icon"] or ""
            cur_exe = updates.get("exe", row["exe"])
            cur_engine = updates.get("engine", row["engine"])
            if "exe" in updates:
                icon_tasks.append((row["id"], g["path"], cur_exe, cur_engine, ""))
            elif "-custom" not in cur_icon and "-site-icon" not in cur_icon:
                if (full and not cur_icon) or ("engine" in updates and not cur_icon) or (
                    cur_icon and (not (COVER_DIR / cur_icon).is_file() or is_engine_icon(cur_icon))
                ):
                    icon_tasks.append((row["id"], g["path"], cur_exe, cur_engine, cur_icon))

        missing = 0
        for rel, row in existing.items():
            if rel not in seen and not to_abs(rel).exists():
                if not row["missing"]:
                    conn.execute("UPDATE games SET missing=1 WHERE id=?", (row["id"],))
                missing += 1
    refresh_icons_outside_lock(icon_tasks)
    return {"added": added, "added_ids": added_ids, "missing": missing, "total": len(found)}


def insert_game(conn, g, exe_locked=False, *, size_bytes=None, check_integrity=True, extract_icon_now=True):
    if check_integrity and g["platform"] == "PC":
        ensure_normal_integrity(g["path"], g["exe"])
    if size_bytes is None:
        size_bytes = folder_size(g["path"])
    cur = conn.execute(
        "INSERT INTO games (path, name, version, platform, engine, exe, exe_locked, suspicious, ad_files, size_bytes, added_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (to_rel(g["path"]), g["name"], g["version"], g["platform"], g["engine"], g["exe"], int(exe_locked),
         json.dumps(g["suspicious"], ensure_ascii=False), g["ad_files"], size_bytes, now_str()),
    )
    if extract_icon_now:
        refresh_icon(conn, cur.lastrowid, g["path"], g["exe"], g["engine"])
    return cur.lastrowid


def describe(path, exe=""):
    """认一个游戏文件夹（或 apk）。exe 给了就用它当主程序，文件夹认不出引擎也照样当游戏。"""
    path = Path(path)
    if path.is_file():
        return apk_entry(path) if path.suffix.lower() == ".apk" else None
    if not exe:
        return detect_game(path)
    files, dirs = _files_and_dirs(path)
    engine = detect_engine(path, files, dirs)[0]
    name, version = parse_name(game_label(path))
    version = resolve_local_version(path, version, engine, exe)
    return {"path": path, "name": name, "version": version, "platform": "PC",
            "engine": engine, "exe": exe, **scan_extras(path, files, exe)}


def add_game(path, exe=""):
    """把一个游戏文件夹（或 apk）直接登记进游戏库，返回 (编号, 是不是新加的)。

    不在 games 和安卓文件夹里的也能登记，扫描时不会把它当成不见了。
    """
    path = Path(path).resolve()
    g = describe(path, exe)
    if not g:
        raise ValueError("没认出游戏：文件夹里找不到能运行的 exe")
    if g["platform"] == "PC":
        ensure_normal_integrity(g["path"], g["exe"])
    size_bytes = folder_size(g["path"])
    with _db_lock, connect() as conn:
        row = conn.execute("SELECT id FROM games WHERE path=?", (to_rel(path),)).fetchone()
        if row:
            conn.execute("UPDATE games SET missing=0 WHERE id=?", (row["id"],))
            if exe:
                conn.execute("UPDATE games SET exe=?, exe_locked=1 WHERE id=?", (exe, row["id"]))
            return row["id"], False
        gid = insert_game(conn, g, exe_locked=bool(exe), size_bytes=size_bytes,
                          check_integrity=False, extract_icon_now=False)
    refresh_icons_outside_lock([(gid, g["path"], g["exe"], g["engine"], "")])
    return gid, True


def find_by_path(path):
    """这个文件夹（或 apk）已经在游戏库里的话，返回那条记录的编号。"""
    with connect() as conn:
        row = conn.execute("SELECT id FROM games WHERE path=?", (to_rel(path),)).fetchone()
    return row["id"] if row else None


def games_under(path):
    """在这个文件夹里（或就是它）的游戏。"""
    path = Path(path).resolve()
    with connect() as conn:
        rows = conn.execute("SELECT id, name, path FROM games WHERE is_wishlist=0").fetchall()
    return [dict(r) for r in rows
            if (p := to_abs(r["path"]).resolve()) == path or path in p.parents]


# ---------------------------------------------------------------- 游戏分组
GROUP_NAME_LIMIT = 48
GROUP_PASSWORD_LIMIT = 128
RESERVED_GROUP_NAMES = {*STATUSES, "安卓", "愿望单", "全部游戏", "默认分组"}


def _available_groups(unlocked_groups):
    ids = tuple(unlocked_groups)
    placeholders = ", ".join("?" for _ in ids)
    return f"password_hash IS NULL OR id IN ({placeholders})", ids


def _visible_game_group(column, unlocked_groups):
    condition, ids = _available_groups(unlocked_groups)
    return f"({column} IS NULL OR {column} IN (SELECT id FROM game_groups WHERE {condition}))", ids


def list_groups(unlocked_groups):
    condition, ids = _available_groups(unlocked_groups)
    with connect() as conn:
        rows = conn.execute(f"SELECT id, name, password_hash IS NOT NULL AS hidden FROM game_groups WHERE {condition} ORDER BY id", ids)
        return [{"id": row["id"], "name": row["name"], "hidden": bool(row["hidden"])} for row in rows]


def locked_games(unlocked_groups):
    condition, ids = _visible_game_group("group_id", unlocked_groups)
    with connect() as conn:
        return {row["id"]: row["path"] for row in conn.execute(f"SELECT id, path FROM games WHERE NOT {condition}", ids)}


def _check_group_name(conn, name, unlocked_groups, editing=None):
    name = " ".join(name.split()) if isinstance(name, str) else ""
    if not name or len(name) > GROUP_NAME_LIMIT or not name.isprintable():
        raise ValueError(f"请填写 {GROUP_NAME_LIMIT} 个字以内的分组名称")
    normalized = unicodedata.normalize("NFKC", name).casefold()
    if normalized in RESERVED_GROUP_NAMES:
        raise ValueError("这个名字已被内置分组使用")
    condition, ids = _available_groups(unlocked_groups)
    rows = conn.execute(f"SELECT id, name FROM game_groups WHERE {condition}", ids)
    if any(row["id"] != editing and unicodedata.normalize("NFKC", row["name"]).casefold() == normalized for row in rows):
        raise ValueError("已经有同名分组了")
    return name


def _group_password_bytes(password):
    if not isinstance(password, str) or not password.strip() or len(password) > GROUP_PASSWORD_LIMIT:
        raise ValueError(f"请填写 {GROUP_PASSWORD_LIMIT} 个字以内的密码")
    return password.encode("utf-8")


def _group_password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password, salt, 600_000)


def create_group(name, hidden, password, unlocked_groups):
    # 密码校验的计算比较慢，放在数据库写入锁之外。
    salt, digest = None, None
    if hidden:
        password = _group_password_bytes(password)
        salt = secrets.token_bytes(16)
        digest = _group_password_hash(password, salt)
    with _db_lock, connect() as conn:
        name = _check_group_name(conn, name, unlocked_groups)
        cursor = conn.execute("INSERT INTO game_groups (name, password_salt, password_hash) VALUES (?, ?, ?)",
                              (name, salt, digest))
        return {"id": cursor.lastrowid, "name": name, "hidden": hidden}


def groups_matching_password(password):
    password = _group_password_bytes(password)
    with connect() as conn:
        rows = conn.execute("SELECT id, password_salt, password_hash FROM game_groups WHERE password_hash IS NOT NULL").fetchall()
    return {row["id"] for row in rows
            if secrets.compare_digest(row["password_hash"], _group_password_hash(password, row["password_salt"]))}


def _require_group(conn, group_id, unlocked_groups):
    if not 0 < group_id < 2**63:
        raise LookupError("分组不存在")
    condition, ids = _available_groups(unlocked_groups)
    if not conn.execute(f"SELECT 1 FROM game_groups WHERE id=? AND ({condition})", (group_id, *ids)).fetchone():
        raise LookupError("分组不存在")


def rename_group(group_id, name, unlocked_groups):
    with _db_lock, connect() as conn:
        _require_group(conn, group_id, unlocked_groups)
        name = _check_group_name(conn, name, unlocked_groups, editing=group_id)
        conn.execute("UPDATE game_groups SET name=? WHERE id=?", (name, group_id))


def delete_group(group_id, unlocked_groups):
    with _db_lock, connect() as conn:
        _require_group(conn, group_id, unlocked_groups)
        conn.execute("UPDATE games SET group_id=NULL WHERE group_id=?", (group_id,))
        conn.execute("DELETE FROM game_groups WHERE id=?", (group_id,))


def set_game_group(game_id, group_id, unlocked_groups):
    if not 0 < game_id < 2**63:
        raise LookupError("游戏不存在")
    condition, ids = _visible_game_group("group_id", unlocked_groups)
    with _db_lock, connect() as conn:
        row = conn.execute(f"SELECT is_wishlist FROM games WHERE id=? AND {condition}", (game_id, *ids)).fetchone()
        if row is None:
            raise LookupError("游戏不存在")
        if row["is_wishlist"]:
            raise ValueError("请先给这款游戏关联本地文件")
        if group_id is not None:
            _require_group(conn, group_id, unlocked_groups)
        conn.execute("UPDATE games SET group_id=? WHERE id=?", (group_id, game_id))


# ---------------------------------------------------------------- 查询与修改
def list_games(running=None, *, unlocked_groups=None):
    running = running or {}
    condition, ids = ("1", ()) if unlocked_groups is None else _visible_game_group("g.group_id", unlocked_groups)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT g.*,
                   COALESCE(SUM(s.seconds), 0) AS play_seconds,
                   COUNT(s.id) AS play_count,
                   MAX(s.started_at) AS last_played
            FROM games g LEFT JOIN sessions s ON s.game_id = g.id
            WHERE {condition}
            GROUP BY g.id
            """,
            ids,
        ).fetchall()
    games = []
    for row in rows:
        g = dict(row)
        g["suspicious"] = json.loads(g["suspicious"] or "[]")
        g["screenshots"] = json.loads(g["screenshots"] or "[]")
        g["version_history"] = json.loads(g["version_history"] or "[]")
        g["running_seconds"] = running.get(g["id"])
        g["icon_default"] = bool(g["icon"] and is_engine_icon(g["icon"]))
        games.append(g)
    return games


def get_game(game_id, *, unlocked_groups=None):
    condition, ids = ("1", ()) if unlocked_groups is None else _visible_game_group("group_id", unlocked_groups)
    with connect() as conn:
        row = conn.execute(f"SELECT * FROM games WHERE id=? AND {condition}", (game_id, *ids)).fetchone()
    return dict(row) if row else None


EDITABLE = {"name", "version", "status", "rating", "tags", "notes", "wish_version"}


TEXT_EDITABLE = {"name", "version", "tags", "notes", "wish_version"}


def update_game(game_id, fields):
    if not isinstance(fields, dict):
        raise ValueError("提交的数据格式不对")
    fields = {k: v for k, v in fields.items() if k in EDITABLE}
    for key in TEXT_EDITABLE & fields.keys():
        if fields[key] is None:
            fields[key] = ""
        elif not isinstance(fields[key], str):
            raise ValueError("字段内容格式不对")
    if "status" in fields and fields["status"] not in STATUSES:
        raise ValueError("状态不对")
    if "rating" in fields:
        if isinstance(fields["rating"], bool):
            raise ValueError("评分格式不对")
        fields["rating"] = max(0, min(5, int(fields["rating"])))
    if "wish_version" in fields:
        fields["wish_version"] = fields["wish_version"].strip()
        if len(fields["wish_version"]) > 80:
            raise ValueError("版本号请控制在 80 个字以内")
    if "name" in fields and not fields["name"].strip():
        raise ValueError("名字不能为空")
    if not fields:
        return
    if "name" in fields:
        fields["name_locked"] = 1
    if "version" in fields:
        fields["version"] = fields["version"].strip()[:80]
        fields["version_locked"] = 1
    sets = ", ".join(f"{k}=?" for k in fields)
    with _db_lock, connect() as conn:
        conn.execute(f"UPDATE games SET {sets} WHERE id=?", (*fields.values(), game_id))


def set_exe(game_id, exe_rel):
    game = get_game(game_id)
    folder = to_abs(game["path"]).resolve()
    target = (folder / exe_rel).resolve()
    if folder not in target.parents or target.suffix.lower() != ".exe" or not target.is_file():
        raise ValueError("只能选这个游戏文件夹里的 exe")
    rel = str(target.relative_to(folder))
    with _db_lock, connect() as conn:
        conn.execute("UPDATE games SET exe=?, exe_locked=1 WHERE id=?", (rel, game_id))
        refresh_icon(conn, game_id, folder, rel, game.get("engine", ""))


def set_meta(game_id, fields):
    """刮削结果写进数据库。"""
    fields = {k: v for k, v in fields.items() if k in META_FIELDS}
    if "screenshots" in fields:
        fields["screenshots"] = json.dumps(fields["screenshots"], ensure_ascii=False)
    sets = ", ".join(f"{k}=?" for k in fields)
    with _db_lock, connect() as conn:
        conn.execute(f"UPDATE games SET {sets} WHERE id=?", (*fields.values(), game_id))


def unprocessed_games():
    """还没自动找过资料的游戏。"""
    with connect() as conn:
        return [row["id"] for row in conn.execute("SELECT id FROM games WHERE scraped=0 AND missing=0 AND is_wishlist=0")]


def unmatched_games():
    """刷新时补查未匹配或上次失败的记录，用户主动清除的资料保持原样。"""
    with connect() as conn:
        return [row["id"] for row in conn.execute(
            "SELECT id FROM games WHERE missing=0 AND is_wishlist=0 AND scrape_status<>'cleared'"
            " AND (meta_source='' OR scraped=0)"
        )]


def folder_key(game):
    """文件夹名（apk 是文件名）拆出来的游戏名，不受后来改名影响。"""
    path = Path(game["path"])
    return parse_name(path.stem if game["platform"] == "安卓" else game_label(to_abs(game["path"])))[0].lower()


def find_twin(game):
    """同一个游戏的 PC 版：资源站常把 PC 版和安卓版放在一起，文件夹名里的游戏名一样。"""
    key = folder_key(game)
    with connect() as conn:
        rows = conn.execute("SELECT * FROM games WHERE platform='PC' AND id<>? AND missing=0 AND is_wishlist=0", (game["id"],)).fetchall()
    return next((dict(r) for r in rows if folder_key(r) == key), None)


def send_to_recycle_bin(path):
    """移到回收站。没有回收站的盘（比如网络盘）不删，免得直接永久删除。"""
    import win32file
    from win32com.shell import shell, shellcon

    if win32file.GetDriveType(path.anchor) != win32file.DRIVE_FIXED:
        raise ValueError("这个盘没有回收站，为了防止直接永久删除，请自己到文件夹里删")
    # 太大放不进回收站时，WANTNUKEWARNING 会让 Windows 先弹窗问，不会悄悄永久删除
    flags = shellcon.FOF_ALLOWUNDO | shellcon.FOF_NOCONFIRMATION | shellcon.FOF_WANTNUKEWARNING | shellcon.FOF_SILENT
    result, aborted = shell.SHFileOperation((0, shellcon.FO_DELETE, str(path), None, flags, None, None))
    if aborted:
        raise ValueError("删除已取消")
    if result != 0 or path.exists():
        raise OSError(f"没能移到回收站（错误码 {result}），可能有文件正被别的程序占用")


def delete_game_files(game_id):
    """把游戏文件移到回收站，再从游戏库移除。"""
    game = get_game(game_id)
    if game["is_wishlist"]:
        raise ValueError("这条记录还没有游戏文件，可以从愿望单移除")
    path = to_abs(game["path"]).resolve()
    roots, _ = watch_roots()
    if not any(r in path.parents for r in roots):
        raise ValueError("只能删除 games 或安卓文件夹里的游戏")
    if path.exists():
        send_to_recycle_bin(path)
    remove_game(game_id)
    prune_empty_parents(path.parent, roots)


def remove_game(game_id):
    """只从游戏库里移除记录，不动硬盘上的游戏文件。"""
    with _db_lock, connect() as conn:
        conn.execute("DELETE FROM sessions WHERE game_id=?", (game_id,))
        conn.execute("DELETE FROM games WHERE id=?", (game_id,))
    for f in COVER_DIR.glob(f"{game_id}-*"):
        f.unlink(missing_ok=True)


# ---------------------------------------------------------------- 游玩记录
MAX_MANUAL_SECONDS = 30 * 86400
SESSION_NOTE_LIMIT = 200


def _parse_session_time(raw):
    text = str(raw or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError("开始时间格式不对，请用 YYYY-MM-DD HH:MM 格式")


def _validate_session_seconds(raw):
    if isinstance(raw, bool):
        raise ValueError("游玩时长格式不对")
    try:
        secs = int(raw)
    except (TypeError, ValueError):
        raise ValueError("游玩时长必须是整数秒") from None
    if not 0 < secs <= MAX_MANUAL_SECONDS:
        raise ValueError("单次游玩时长必须在 1 秒到 30 天之间")
    return secs


def _clean_session_note(raw):
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("备注格式不对")
    note = raw.strip()
    if len(note) > SESSION_NOTE_LIMIT:
        raise ValueError(f"备注请控制在 {SESSION_NOTE_LIMIT} 个字以内")
    return note


def recent_sessions(game_id, limit=30, offset=0):
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, started_at, ended_at, seconds, note, source, version FROM sessions"
            " WHERE game_id=? ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
            (game_id, limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


def game_session_summary(game_id):
    since_7d = now_str(datetime.now() - timedelta(days=7))
    with connect() as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(seconds), 0) AS total_seconds,
                   COUNT(id) AS play_count,
                   COALESCE(MAX(seconds), 0) AS longest_seconds,
                   MIN(started_at) AS first_played,
                   MAX(started_at) AS last_played,
                   COALESCE(SUM(CASE WHEN started_at >= ? THEN seconds ELSE 0 END), 0) AS recent_7d_seconds
            FROM sessions WHERE game_id=?
            """,
            (since_7d, game_id),
        ).fetchone()
    total = int(row["total_seconds"] or 0)
    count = int(row["play_count"] or 0)
    return {
        "total_seconds": total,
        "play_count": count,
        "avg_seconds": total // count if count else 0,
        "longest_seconds": int(row["longest_seconds"] or 0),
        "first_played": row["first_played"] or "",
        "last_played": row["last_played"] or "",
        "recent_7d_seconds": int(row["recent_7d_seconds"] or 0),
    }


def start_session(game_id, version=""):
    with _db_lock, connect() as conn:
        cur = conn.execute(
            "INSERT INTO sessions (game_id, started_at, source, version) VALUES (?, ?, 'auto', ?)",
            (game_id, now_str(), str(version or "").strip()[:80]),
        )
        return cur.lastrowid


def update_session(session_id, seconds, finished=False):
    with _db_lock, connect() as conn:
        if finished:
            conn.execute("UPDATE sessions SET seconds=?, ended_at=? WHERE id=?", (seconds, now_str(), session_id))
        else:
            conn.execute("UPDATE sessions SET seconds=? WHERE id=?", (seconds, session_id))


def add_manual_session(game_id, started_at, seconds, note="", version=None):
    start_dt = _parse_session_time(started_at)
    secs = _validate_session_seconds(seconds)
    clean_note = _clean_session_note(note)
    end_dt = start_dt + timedelta(seconds=secs)
    with _db_lock, connect() as conn:
        game = conn.execute("SELECT is_wishlist, version FROM games WHERE id=?", (game_id,)).fetchone()
        if not game:
            raise LookupError("游戏不存在")
        if game["is_wishlist"]:
            raise ValueError("这款游戏还在愿望单里，下载关联后再补录游玩时长")
        ver = str(game["version"] or "" if version is None else version).strip()[:80]
        cur = conn.execute(
            "INSERT INTO sessions (game_id, started_at, ended_at, seconds, note, source, version)"
            " VALUES (?, ?, ?, ?, ?, 'manual', ?)",
            (game_id, now_str(start_dt), now_str(end_dt), secs, clean_note, ver),
        )
        row = conn.execute(
            "SELECT id, started_at, ended_at, seconds, note, source, version FROM sessions WHERE id=?",
            (cur.lastrowid,),
        ).fetchone()
    return dict(row)


def update_session_record(game_id, session_id, *, seconds=None, started_at=None, note=None):
    with _db_lock, connect() as conn:
        row = conn.execute(
            "SELECT id, started_at, ended_at, seconds, note, source, version FROM sessions WHERE id=? AND game_id=?",
            (session_id, game_id),
        ).fetchone()
        if not row:
            raise LookupError("找不到这条游玩记录")
        if row["ended_at"] is None:
            raise ValueError("游戏正在运行，结束后再修改这条记录")
        new_start = _parse_session_time(started_at) if started_at is not None else _parse_session_time(row["started_at"])
        new_secs = _validate_session_seconds(seconds) if seconds is not None else int(row["seconds"] or 0)
        new_note = _clean_session_note(note) if note is not None else (row["note"] or "")
        time_changed = (seconds is not None and new_secs != int(row["seconds"] or 0)) or (
            started_at is not None and now_str(new_start) != row["started_at"]
        )
        new_end = now_str(new_start + timedelta(seconds=new_secs)) if time_changed else row["ended_at"]
        new_source = "manual" if time_changed else (row["source"] or "auto")
        conn.execute(
            "UPDATE sessions SET started_at=?, ended_at=?, seconds=?, note=?, source=? WHERE id=?",
            (now_str(new_start), new_end, new_secs, new_note, new_source, session_id),
        )
        updated = conn.execute(
            "SELECT id, started_at, ended_at, seconds, note, source, version FROM sessions WHERE id=?",
            (session_id,),
        ).fetchone()
    return dict(updated)


def delete_session_record(game_id, session_id):
    with _db_lock, connect() as conn:
        row = conn.execute("SELECT ended_at FROM sessions WHERE id=? AND game_id=?", (session_id, game_id)).fetchone()
        if not row:
            raise LookupError("找不到这条游玩记录")
        if row["ended_at"] is None:
            raise ValueError("游戏正在运行，结束后再删除这条记录")
        conn.execute("DELETE FROM sessions WHERE id=? AND game_id=?", (session_id, game_id))


def playtime_stats(running=None, *, unlocked_groups=None, now=None):
    """全库游玩时长统计（严格排除未解锁的隐藏分组）。"""
    running = running or {}
    now = now or datetime.now()
    today = now.date()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    # 打卡热力图展示最近 16 周（从 15 周前的周一开始，到今天为止）
    heatmap_start = week_start - timedelta(weeks=15)
    condition, ids = ("1", ()) if unlocked_groups is None else _visible_game_group("g.group_id", unlocked_groups)

    with connect() as conn:
        game_rows = conn.execute(
            f"""
            SELECT g.id, g.name, g.cover, g.hero, g.icon, g.platform, g.engine, g.status, g.is_wishlist, g.missing
            FROM games g WHERE {condition}
            """,
            ids,
        ).fetchall()
        session_rows = conn.execute(
            f"""
            SELECT s.id, s.game_id, s.started_at, s.ended_at, s.seconds, s.note, s.source, s.version
            FROM sessions s
            JOIN games g ON g.id = s.game_id
            WHERE {condition}
            ORDER BY s.started_at DESC, s.id DESC
            """,
            ids,
        ).fetchall()

    games_by_id = {}
    playable_games = 0
    for r in game_rows:
        g = dict(r)
        g["icon_default"] = bool(g["icon"] and is_engine_icon(g["icon"]))
        games_by_id[g["id"]] = g
        if not g["is_wishlist"]:
            playable_games += 1

    today_seconds = week_seconds = month_seconds = total_seconds = 0
    today_count = week_count = month_count = total_count = 0
    played_game_ids = set()
    active_dates = set()
    longest_session = None

    # 每天聚合：date_str -> {"seconds": int, "count": int, "games": {gid: secs}}
    by_day = {}
    # 排行榜聚合：range_key -> {gid: {"seconds": int, "count": int, "last_played": str}}
    ranks = {"all": {}, "month": {}, "week": {}}
    # 时段聚合：24 小时
    hours = [0] * 24

    for s in session_rows:
        gid = s["game_id"]
        if gid not in games_by_id:
            continue
        secs = int(s["seconds"] or 0)
        if s["ended_at"] is None and gid in running:
            secs = max(secs, int(running[gid]))
        try:
            dt = datetime.fromisoformat(s["started_at"].replace(" ", "T"))
        except ValueError:
            continue
        day = dt.date()
        day_str = day.isoformat()

        total_seconds += secs
        total_count += 1
        played_game_ids.add(gid)
        if secs > 0:
            active_dates.add(day)
            hours[dt.hour] += secs

        if longest_session is None or secs > longest_session["seconds"]:
            longest_session = {
                "game_id": gid,
                "game_name": games_by_id[gid]["name"],
                "seconds": secs,
                "started_at": s["started_at"],
            }

        bucket = by_day.setdefault(day_str, {"seconds": 0, "count": 0, "games": {}})
        bucket["seconds"] += secs
        bucket["count"] += 1
        bucket["games"][gid] = bucket["games"].get(gid, 0) + secs

        def add_rank(key):
            entry = ranks[key].setdefault(gid, {"seconds": 0, "count": 0, "last_played": ""})
            entry["seconds"] += secs
            entry["count"] += 1
            if s["started_at"] > entry["last_played"]:
                entry["last_played"] = s["started_at"]

        add_rank("all")
        if day >= month_start:
            month_seconds += secs
            month_count += 1
            add_rank("month")
        if day >= week_start:
            week_seconds += secs
            week_count += 1
            add_rank("week")
        if day == today:
            today_seconds += secs
            today_count += 1

    # 连续游玩天数：今天有记录从今天起算，今天还没玩则看昨天起算
    streak = 0
    cursor = today if today in active_dates else (today - timedelta(days=1))
    while cursor in active_dates:
        streak += 1
        cursor -= timedelta(days=1)

    active_days_30 = sum(1 for d in active_dates if 0 <= (today - d).days < 30)

    def build_days(span):
        items = []
        start = today - timedelta(days=span - 1)
        for offset in range(span):
            d = start + timedelta(days=offset)
            key = d.isoformat()
            b = by_day.get(key)
            top_name = ""
            if b and b["games"]:
                top_gid = max(b["games"], key=b["games"].get)
                top_name = games_by_id[top_gid]["name"]
            items.append({
                "date": key,
                "label": f"{d.month}/{d.day}",
                "seconds": b["seconds"] if b else 0,
                "count": b["count"] if b else 0,
                "top_game": top_name,
            })
        return items

    heatmap = []
    cur_day = heatmap_start
    while cur_day <= today:
        key = cur_day.isoformat()
        b = by_day.get(key)
        top_games = []
        if b and b["games"]:
            for gid, gsecs in sorted(b["games"].items(), key=lambda kv: -kv[1])[:3]:
                top_games.append({"name": games_by_id[gid]["name"], "seconds": gsecs})
        heatmap.append({
            "date": key,
            "weekday": cur_day.weekday(),
            "seconds": b["seconds"] if b else 0,
            "count": b["count"] if b else 0,
            "games": top_games,
        })
        cur_day += timedelta(days=1)

    def build_ranking(key, range_total):
        ordered = sorted(ranks[key].items(), key=lambda kv: (-kv[1]["seconds"], -kv[1]["count"]))[:15]
        result = []
        for gid, info in ordered:
            g = games_by_id[gid]
            result.append({
                "id": gid,
                "name": g["name"],
                "cover": g["cover"],
                "hero": g["hero"],
                "icon": g["icon"],
                "icon_default": g["icon_default"],
                "platform": g["platform"],
                "engine": g["engine"],
                "seconds": info["seconds"],
                "count": info["count"],
                "avg_seconds": info["seconds"] // info["count"] if info["count"] else 0,
                "last_played": info["last_played"],
                "share": round(info["seconds"] / range_total, 4) if range_total else 0,
            })
        return result

    periods = [
        {"key": "dawn", "label": "凌晨 (0-6点)", "seconds": sum(hours[0:6])},
        {"key": "morning", "label": "上午 (6-12点)", "seconds": sum(hours[6:12])},
        {"key": "afternoon", "label": "下午 (12-18点)", "seconds": sum(hours[12:18])},
        {"key": "evening", "label": "傍晚 (18-22点)", "seconds": sum(hours[18:22])},
        {"key": "night", "label": "深夜 (22-24点)", "seconds": sum(hours[22:24])},
    ]

    recent_activity = []
    for s in session_rows[:15]:
        g = games_by_id.get(s["game_id"])
        if not g:
            continue
        secs = int(s["seconds"] or 0)
        if s["ended_at"] is None and g["id"] in running:
            secs = max(secs, int(running[g["id"]]))
        recent_activity.append({
            "id": s["id"],
            "game_id": g["id"],
            "game_name": g["name"],
            "cover": g["cover"],
            "hero": g["hero"],
            "icon": g["icon"],
            "icon_default": g["icon_default"],
            "started_at": s["started_at"],
            "ended_at": s["ended_at"],
            "seconds": secs,
            "note": s["note"] or "",
            "source": s["source"] or "auto",
            "version": s["version"] or "",
        })

    return {
        "summary": {
            "today_seconds": today_seconds,
            "today_count": today_count,
            "week_seconds": week_seconds,
            "week_count": week_count,
            "month_seconds": month_seconds,
            "month_count": month_count,
            "total_seconds": total_seconds,
            "total_count": total_count,
            "played_games": len(played_game_ids),
            "total_games": playable_games,
            "avg_session_seconds": total_seconds // total_count if total_count else 0,
            "longest_session": longest_session,
            "streak_days": streak,
            "active_days_30": active_days_30,
        },
        "days_14": build_days(14),
        "days_30": build_days(30),
        "heatmap": heatmap,
        "rankings": {
            "all": build_ranking("all", total_seconds),
            "month": build_ranking("month", month_seconds),
            "week": build_ranking("week", week_seconds),
        },
        "periods": periods,
        "recent": recent_activity,
    }


if __name__ == "__main__":
    init_db()
    result = scan(full=True)
    print(f"认出 {result['total']} 个游戏，新入库 {len(result['added'])} 个：{result['added']}")
    for g in list_games():
        print(f"  [{g['platform']}] {g['name']} {g['version']}  引擎={g['engine'] or '?'}  主程序={g['exe'] or '-'}"
              f"  可疑={g['suspicious']}  广告={g['ad_files']}  封面={g['cover'] or '-'}")
