#!/usr/bin/env python3
"""自动解压工具：监视下载文件夹，自动解开压缩包并整理好。

能处理：
- zip / rar / 7z，带密码（密码候选写在 config.json）
- 文件名带“删”后缀（如 xxx.rar删、xxx.apk删）
- 分卷：xxx.7z.001、xxx.part1.rar、xxx.z01、xxx.r00
- 自解压分卷：xxx.exe + xxx.001.sfxv + xxx.002.sfxv（自动拼起来解）
- 压缩包套压缩包（多层，密码会从文件名和说明文本里找线索）
- 中文密码的 zip（国产压缩软件按 GBK 存密码，7-Zip 会报密码错误，这里自己解密）
- 下载未完成的临时文件（.downloading 等）不会被碰
- 安卓版（apk）按设置处理：解压后放进单独的安卓文件夹 / 不解压原样挪过去 / 直接删除

用法：
    python auto_extract.py              监视模式（一直运行）
    python auto_extract.py --once       扫描一次就退出
    python auto_extract.py --file a.rar 只处理指定文件
    python auto_extract.py --dir D:\下载 临时换监视目录
"""
import argparse
import ctypes
import hashlib
import hmac
import json
import msvcrt
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
import zipfile
import zlib
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from datetime import datetime
from functools import lru_cache
from pathlib import Path, PurePosixPath
from uuid import uuid4

# 打包成 exe 时，设置、数据和游戏放在 exe 旁边；页面这类程序自带的文件在 PyInstaller 的 _internal 里
FROZEN = getattr(sys, "frozen", False)
ROOT = Path(sys.executable if FROZEN else __file__).resolve().parent
APP_DIR = Path(getattr(sys, "_MEIPASS", ROOT))
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "data" / "extract_state.json"
LOG_DIR = ROOT / "logs"
LOG_MAX_BYTES = 2 * 1024 * 1024  # 单份解压日志超过 2MB 后轮转，避免长期常驻无限变大
WORK_DIR = ROOT / "data"  # 解压时的中转文件夹都放在这里
SCAN_LOCK = ROOT / "data" / "extract.lock"
EVENT_PREFIX = "__EXTRACT_EVENT__"
_config_mutex = threading.Lock()

DEFAULT_CONFIG = {
    "watch_dirs": ["games"],
    "download_dirs": ["downloads"],
    "games_dir": "games",
    "passwords": [],
    "seven_zip": "",
    "delete_archive": True,
    "poll_seconds": 10,
    "stable_seconds": 8,
    "scan_depth": 6,
    "nested_depth": 3,
    "auto_scrape": True,
    "auto_update": True,
    "android": "keep",
    "android_dir": "android",
    "theme": "steam",
}
# 安卓版的处理方式
ANDROID_MODES = {
    "keep": "解压，放进安卓文件夹",
    "archive": "不解压，压缩包原样挪进安卓文件夹",
    "delete": "直接删除",
}
ANDROID_EXT = (".apk", ".xapk", ".apks", ".obb")
# 判断压缩包是不是安卓版时，不算这些说明、广告类的小文件
DOC_EXT = (".txt", ".url", ".htm", ".html", ".md", ".ini", ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp")

SEVEN_ZIP_CANDIDATES = [
    str(ROOT / "7-Zip" / "7z.exe"),  # 绿色版自带的 7-Zip
    r"C:\Program Files\7-Zip\7z.exe",
    r"C:\Program Files (x86)\7-Zip\7z.exe",
]

TEMP_MARKERS = (".baiduyun.", ".downloading", ".tmp")
IMPORTING_DIR = "_正在导入"  # 游戏库手动导入时在 games 里用的中转文件夹，扫描和监视都跳过它
PUBLISHING_DIR = "_正在整理"
GAME_INFO = ".game-library.json"
SKIP_DIRS = {".git", "data", "logs", "tmp", IMPORTING_DIR, PUBLISHING_DIR, "$RECYCLE.BIN", "System Volume Information"}

ARCHIVE_MAGIC = (
    (b"PK\x03\x04", "zip"),
    (b"PK\x05\x06", "zip"),
    (b"PK\x07\x08", "zip"),
    (b"Rar!\x1a\x07", "rar"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
)
EMBEDDED_ARCHIVE_MAGIC = (
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"Rar!\x1a\x07", "rar"),
    (b"PK\x03\x04", "zip"),
)
IMAGE_PREFIXES = (
    b"\xff\xd8\xff",       # JPEG
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"GIF87a",             # GIF87a
    b"GIF89a",             # GIF89a
    b"BM",                 # BMP
)
EMBEDDED_SCAN_BYTES = 8 * 1024 * 1024
# 网盘里常把压缩包改成这些后缀躲审核（比如 .rar 改成 .pdf），只对这些后缀看文件头
SNIFF_SUFFIXES = {"", ".txt", ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".mp4", ".iso", ".img", ".bin"}

PART_RAR = re.compile(r"^(?P<base>.+)\.part\s*(?P<n>\d+)(?P<ext>(?:\.[^.]+)+)$", re.I)
SEVEN_SPLIT = re.compile(r"^(?P<base>.+)\.(?:zip|rar|7z)\.(?P<n>\d{3})$", re.I)
Z_SPLIT = re.compile(r"^(?P<base>.+)\.z\d{2}$", re.I)
R_SPLIT = re.compile(r"^(?P<base>.+)\.r\d{2}$", re.I)
PASSWORD_HINT = re.compile(
    r"(?:解压密码|安装密码|二级解压密码|2级解压密码|解压码|密码|password|pwd)\s*[:：=]?\s*([^\s，。；、,;:：()（）\[\]【】\"'“”]+)", re.I
)


# ---------------------------------------------------------------- 基础工具
def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(exist_ok=True)
        log_path = LOG_DIR / "extract.log"
        if log_path.exists() and log_path.stat().st_size >= LOG_MAX_BYTES:
            try:
                os.replace(log_path, LOG_DIR / "extract.log.old")
            except OSError:
                pass
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(user, dict):
                cfg.update(user)
                if "games_dir" not in user:
                    cfg["games_dir"] = (user.get("watch_dirs") or ["games"])[0]
        except (OSError, json.JSONDecodeError) as e:
            log(f"配置文件读取失败，使用默认设置：{e}")
    return cfg


@contextmanager
def config_lock():
    """设置页、导入线程和独立进程共用文件锁，整个读取和保存过程不能交错。"""
    with _config_mutex:
        lock_path = CONFIG_PATH.parent / "data" / "config.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as handle:
            deadline = time.monotonic() + 10
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("设置正在保存，请稍后重试")
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def save_config(updates):
    """合并给出的设置；列表增删用函数在锁内读取最新值。"""
    with config_lock():
        user = {}
        if CONFIG_PATH.exists():
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        if not isinstance(user, dict):
            raise ValueError("设置文件格式不正确")
        user.update(updates(dict(user)) if callable(updates) else updates)
        # 先写完整再替换，读取设置的进程不会遇到只写了一半的 JSON。
        folder = CONFIG_PATH.parent / "tmp"
        created_folder = not folder.exists()
        folder.mkdir(exist_ok=True)
        temporary = folder / f"config-{uuid4().hex}.json"
        try:
            with temporary.open("x", encoding="utf-8") as output:
                json.dump(user, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            deadline = time.monotonic() + 5
            while True:
                try:
                    os.replace(temporary, CONFIG_PATH)
                    break
                except PermissionError:
                    # Windows 上正在读设置的短暂文件占用不应让这次保存丢失。
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        finally:
            temporary.unlink(missing_ok=True)
            if created_folder:
                try:
                    folder.rmdir()
                except OSError:
                    pass


def add_password(password, reject_duplicate=False):
    def updates(user):
        passwords = [str(p) for p in user.get("passwords") or []]
        if password in passwords:
            if reject_duplicate:
                raise ValueError("这个密码已经在列表里了")
        else:
            passwords.append(password)
        return {"passwords": passwords}

    save_config(updates)


def remove_password(password):
    save_config(lambda user: {"passwords": [str(p) for p in user.get("passwords") or [] if str(p) != password]})


def software_update_pending():
    """更新时让常驻解压在两轮之间退出，释放程序文件；过期请求不会一直阻止解压。"""
    try:
        request = json.loads((ROOT / "tmp/updates/active.json").read_text(encoding="utf-8"))
        return time.time() < float(request["expires"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def resolve_dir(value):
    p = Path(value)
    return (p if p.is_absolute() else ROOT / p).resolve()


def android_root(cfg):
    return resolve_dir(cfg.get("android_dir") or "android")


def games_root(cfg):
    return resolve_dir(cfg.get("games_dir") or "games")


def download_roots(cfg):
    return list(dict.fromkeys(resolve_dir(p) for p in cfg.get("download_dirs") or ["downloads"]))


def validate_layout(cfg):
    """下载目录和成品目录不能互相包含，否则又会扫到解压结果。"""
    for source in download_roots(cfg):
        for target in (games_root(cfg), android_root(cfg)):
            if source == target or source in target.parents or target in source.parents:
                raise ValueError("下载文件夹和游戏、安卓文件夹要分开，不能是同一个文件夹或互相包含")


def _read_game_info(folder):
    try:
        info = Path(folder) / GAME_INFO
        if info.stat().st_size <= 16_384:
            data = json.loads(info.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def game_label(folder):
    """编号目录另存原名，让游戏库和资料匹配仍然使用游戏名。"""
    name = _read_game_info(folder).get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()[:300]
    return Path(folder).name


def game_source_label(folder):
    """压缩包脱壳后若内层文件夹丢掉了版本号，保留原压缩包名用于补提版本。"""
    name = _read_game_info(folder).get("source_name")
    if isinstance(name, str) and name.strip():
        return name.strip()[:300]
    return ""


def find_seven_zip(cfg):
    configured = str(cfg.get("seven_zip") or "").strip()
    if configured and Path(configured).exists():
        return configured
    for cand in SEVEN_ZIP_CANDIDATES:
        if Path(cand).exists():
            return cand
    return shutil.which("7z")


def run_7z(seven, args, timeout=None):
    proc = subprocess.run(
        [seven] + args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW,  # 游戏库没有黑窗口，不加的话每次调用 7-Zip 都会闪一个
    )
    raw = proc.stdout or b""
    for enc in ("utf-8", "gbk"):
        try:
            return proc.returncode, raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return proc.returncode, raw.decode("utf-8", "replace")


def canon(name):
    """去掉站里用来防和谐的“删”后缀，只用来识别，不改真实文件名。"""
    name = name.rstrip()
    while name.endswith("删"):
        name = name[:-1].rstrip(" .")
    return name


def is_temp_file(name):
    low = name.lower()
    return any(marker in low for marker in TEMP_MARKERS)


def human_size(num):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.1f}{unit}" if unit != "B" else f"{int(num)}B"
        num /= 1024


def clean_name(path):
    name = canon(path.name)
    suffixes = (".part1", ".001", ".z01", ".r00", ".zip", ".rar", ".7z", ".exe")
    changed = True
    while changed:
        changed = False
        low = name.lower()
        for suf in suffixes:
            if low.endswith(suf) and len(name) > len(suf):
                name = name[: -len(suf)]
                changed = True
                break
    name = re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .")
    return name or "未命名"


# ---------------------------------------------------------------- 压缩包识别
def _sibling_parts(parent, predicate):
    try:
        names = os.listdir(parent)
    except OSError:
        return []
    return [parent / n for n in sorted(names) if predicate(parent / n)]


def _matching_parts(directories, predicate):
    """按目录先后收集同名分卷，避免同一卷名在临时目录和下载目录里重复收录。"""
    found = []
    seen_dirs = set()
    seen_names = set()
    for folder in directories:
        try:
            key = str(Path(folder).resolve()).lower()
        except OSError:
            key = str(folder).lower()
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        for part in _sibling_parts(Path(folder), predicate):
            cname = canon(part.name).lower()
            if cname in seen_names:
                continue
            seen_names.add(cname)
            found.append(part)
    return found


def _exe_companion_volumes(parent, base):
    """自解压 exe 里装着第 1 卷、旁边单独放着第 2 卷起的分卷（如 xx.exe + xx.7z.002）时一起关联。"""
    base_low = base.lower()
    siblings = _sibling_parts(parent, lambda p: p.is_file())
    by_canon = {canon(p.name).lower(): p for p in siblings}
    companions = []
    for ext in (".7z", ".zip", ".rar"):
        if f"{base_low}{ext}.001" in by_canon:
            continue
        pattern = re.compile(r"^" + re.escape(base + ext) + r"\.(\d{3})$", re.I)
        matched = []
        for part in siblings:
            m = pattern.match(canon(part.name))
            if m and int(m.group(1)) >= 2:
                matched.append((int(m.group(1)), part))
        if matched:
            matched.sort(key=lambda item: item[0])
            companions.extend(part for _, part in matched)
    if f"{base_low}.zip" not in by_canon:
        z_pat = re.compile(r"^" + re.escape(base) + r"\.z(\d{2})$", re.I)
        z_parts = [(int(m.group(1)), p) for p in siblings if (m := z_pat.match(canon(p.name)))]
        companions.extend(p for _, p in sorted(z_parts, key=lambda item: item[0]))
    if f"{base_low}.rar" not in by_canon:
        r_pat = re.compile(r"^" + re.escape(base) + r"\.r(\d{2})$", re.I)
        r_parts = [(int(m.group(1)), p) for p in siblings if (m := r_pat.match(canon(p.name)))]
        companions.extend(p for _, p in sorted(r_parts, key=lambda item: item[0]))
    return companions


def archive_group(path, extra_dirs=(), allow_temp_suffix=False):
    """判断 path 是不是压缩包（或分卷第一份），返回 dict 或 None。"""
    if not path.is_file():
        return None
    name = canon(path.name)
    low = name.lower()
    parent = path.parent
    search_dirs = (parent, *extra_dirs)

    m = PART_RAR.match(name)
    if m and rar_multivolume(path):
        if int(m.group("n")) != 1:
            return None
        base = m.group("base").lower()
        def belongs(part):
            match = PART_RAR.match(canon(part.name))
            return part.is_file() and match and match.group("base").lower() == base and rar_multivolume(part)

        parts = _matching_parts(search_dirs, belongs)
        parts.sort(key=lambda p: int(PART_RAR.match(canon(p.name)).group("n")))
        return {"trigger": path, "parts": parts, "key": (parent / (base + ".rar")).as_posix().lower(),
                "name_override": m.group("base"), "rar_parts": True}

    m = SEVEN_SPLIT.match(name)
    if m:
        if m.group("n") != "001":
            return None
        base = name[:-4]
        prefix = base.lower() + "."
        parts = _matching_parts(search_dirs, lambda p: p.is_file() and canon(p.name).lower().startswith(prefix)
                                and canon(p.name)[len(prefix):].isdigit())
        parts.sort(key=lambda p: int(canon(p.name)[len(prefix):]))
        return {"trigger": path, "parts": parts or [path], "key": (parent / base).as_posix().lower()}

    if Z_SPLIT.match(name) or R_SPLIT.match(name):
        return None

    if low.endswith((".zip", ".rar", ".7z")):
        parts = [path]
        if low.endswith(".zip"):
            parts += _matching_parts(search_dirs, lambda p: p.is_file() and bool(re.fullmatch(re.escape(name[:-4]) + r"\.z\d{2}", canon(p.name), re.I)))
        if low.endswith(".rar"):
            parts += _matching_parts(search_dirs, lambda p: p.is_file() and bool(re.fullmatch(re.escape(name[:-4]) + r"\.r\d{2}", canon(p.name), re.I)))
        return {"trigger": path, "parts": sorted(set(parts), key=lambda p: canon(p.name).lower()), "key": str(parent / name[:-4]).lower()}

    if low.endswith(".exe"):
        volumes = _sibling_parts(parent, lambda p: bool(re.fullmatch(re.escape(name[:-4]) + r"\.\d+\.sfxv", canon(p.name), re.I)))
        if volumes:
            volumes.sort(key=lambda p: int(re.search(r"\.(\d+)\.sfxv$", canon(p.name), re.I).group(1)))
            return {"trigger": path, "parts": [path, *volumes], "key": str(path).lower(), "sfx": True}
        if executable_archive(path):
            companions = _exe_companion_volumes(parent, name[:-4])
            return {"trigger": path, "parts": [path, *companions], "key": str(path).lower()}

    sniff_suffixes = SNIFF_SUFFIXES | {".tmp"} if allow_temp_suffix else SNIFF_SUFFIXES
    if Path(name).suffix.lower() in sniff_suffixes or re.search(r"\.(?:zip|rar|7z)\d+$", low):
        kind = sniff_archive(path)
        if kind:
            return {
                "trigger": path,
                "parts": [path],
                "key": str(path).lower(),
                "name_override": Path(name).stem or name,
            }
    return None


def _is_image_head(head):
    return any(head.startswith(prefix) for prefix in IMAGE_PREFIXES) or (len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP")


def _find_earliest_magic(data, magics=EMBEDDED_ARCHIVE_MAGIC, start=0):
    best_pos = -1
    best_kind = None
    for magic, kind in magics:
        pos = data.find(magic, start)
        if pos >= 0 and (best_pos < 0 or pos < best_pos):
            best_pos = pos
            best_kind = kind
    return best_pos, best_kind


@lru_cache(maxsize=512)
def _verify_embedded_archive(path, size, version, seven, fallback_kind):
    if not seven:
        return None
    try:
        _, listing = run_7z(seven, ["l", "-slt", "-sccUTF-8", "-p-", path], timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    kind = re.search(r"^Type = (.+)$", listing, re.M)
    if kind:
        name = kind.group(1).strip().lower()
        if name in ("7z", "zip", "rar", "rar5"):
            return "rar" if name == "rar5" else name
        return None
    if "encrypted archive" in listing.lower() or "wrong password" in listing.lower():
        return fallback_kind
    return None


def sniff_archive(path):
    try:
        with open(path, "rb") as f:
            head = f.read(12)
            for magic, kind in ARCHIVE_MAGIC:
                if head.startswith(magic):
                    return kind
            if not _is_image_head(head):
                return None
            # 图种：图片数据后面直接拼着 7z/rar/zip，扫前 8MB 找到标记后再让 7-Zip 确认。
            chunk = head + f.read(EMBEDDED_SCAN_BYTES - len(head))
    except OSError:
        return None
    pos, kind = _find_earliest_magic(chunk, EMBEDDED_ARCHIVE_MAGIC, start=len(head))
    if pos < 0:
        return None
    try:
        signature = archive_part_signature(path)
        return _verify_embedded_archive(str(path), signature[1], tuple(signature[2:]), find_seven_zip(load_config()), kind)
    except OSError:
        return None


def rar_multivolume(path):
    """改过后缀的分卷也要成组，但不能把名字带 part 的独立压缩包跳过。"""
    if sniff_archive(path) != "rar":
        return False
    try:
        signature = archive_part_signature(path)
        cfg = load_config()
        passwords = collect_hints(path.parent, cfg.get("passwords") or [], recursive=False)
        for ancestor in path.parent.parents:
            if ancestor != ROOT and ROOT not in ancestor.parents:
                break
            passwords = collect_hints(ancestor, passwords, recursive=False)
        return _rar_multivolume(str(path), signature[1], tuple(signature[2:]), find_seven_zip(cfg), tuple(passwords))
    except OSError:
        return False


@lru_cache(maxsize=512)
def _rar_multivolume(path, size, version, seven, passwords=()):
    if not seven:
        return False
    try:
        # 文件列表加密时，先用已有密码读出分卷标记；缓存随密码列表变化，添加密码后立即重试。
        for password in (None, *passwords):
            _, listing = run_7z(seven, ["l", "-slt", "-sccUTF-8", "-p" + (password if password is not None else "-"), path], timeout=20)
            if re.search(r"^Multivolume = \+\s*$", listing, re.M):
                return True
            if re.search(r"^Multivolume = -\s*$", listing, re.M):
                return False
            if "encrypted archive" not in listing.lower() and "wrong password" not in listing.lower():
                return False
        return False
    except (OSError, subprocess.TimeoutExpired):
        return False


def executable_archive(path):
    if sniff_archive(path):
        return True
    try:
        signature = archive_part_signature(path)
        return _executable_archive(str(path), signature[1], tuple(signature[2:]), find_seven_zip(load_config()))
    except OSError:
        return False


def _pe_overlay_info(path, size=None):
    """返回 PE 末尾附加压缩数据的 (最早魔数绝对偏移, 格式)；不是自解压结构则返回 (None, None)。"""
    try:
        if size is None:
            size = Path(path).stat().st_size
        with open(path, "rb") as file:
            head = file.read(64)
            if len(head) != 64 or not head.startswith(b"MZ"):
                return None, None
            offset = struct.unpack_from("<I", head, 60)[0]
            if offset > size - 24:
                return None, None
            file.seek(offset)
            header = file.read(24)
            if not header.startswith(b"PE\0\0"):
                return None, None
            count = struct.unpack_from("<H", header, 6)[0]
            optional_size = struct.unpack_from("<H", header, 20)[0]
            if not 0 < count <= 96:
                return None, None
            file.seek(offset + 24 + optional_size)
            sections = file.read(count * 40)
            if len(sections) != count * 40:
                return None, None
            end = max(sum(struct.unpack_from("<II", sections, i * 40 + 16)) for i in range(count))
            if end <= 0 or end >= size:
                return None, None
            file.seek(end)
            overlay = file.read(1024 * 1024)
        pos, kind = _find_earliest_magic(overlay, ARCHIVE_MAGIC)
        if pos < 0:
            return None, None
        return end + pos, kind
    except (OSError, ValueError, struct.error):
        return None, None


@lru_cache(maxsize=512)
def _executable_archive(path, size, version, seven):
    """先看 PE 末尾附加的数据，再让 7-Zip 确认；普通主程序的资源段和常见软件安装包不能当压缩包。"""
    if not seven:
        return False
    try:
        _, overlay_kind = _pe_overlay_info(path, size)
        if not overlay_kind:
            return False
        _, listing = run_7z(seven, ["l", "-slt", "-sccUTF-8", "-p-", path], timeout=20)
        kind = re.search(r"^Type = (.+)$", listing, re.M)
        if kind:
            if kind.group(1).strip().lower() not in ("7z", "zip", "rar", "rar5"):
                return False
            return not listing_is_utility(listing)
        # 文件头也加密时，7-Zip 在填对密码前只报告加密包，不输出格式字段。
        return "encrypted archive" in listing.lower()
    except (OSError, ValueError, struct.error, subprocess.TimeoutExpired):
        return False


def _link_or_copy(source, alias):
    try:
        os.link(source, alias)
    except OSError:
        if shutil.disk_usage(alias.parent).free < source.stat().st_size:
            raise ValueError("临时空间不足，无法读取分卷压缩包")
        shutil.copy2(source, alias)


@contextmanager
def _aliased_parts(entries):
    temporary_root = ROOT / "tmp"
    alias_root = temporary_root / "archive-read"
    created_temporary_root = not temporary_root.exists()
    created_alias_root = not alias_root.exists()
    aliases = alias_root / uuid4().hex
    aliases.mkdir(parents=True)
    try:
        mapped = []
        for source, alias_name in entries:
            alias = aliases / alias_name
            if alias.exists():
                raise ValueError(f"分卷文件名冲突，无法合并读取：{alias_name}")
            _link_or_copy(source, alias)
            mapped.append(alias)
        yield mapped
    finally:
        if aliases.resolve().parent != alias_root.resolve():
            raise ValueError("分卷临时目录的位置不正确")
        shutil.rmtree(aliases)
        for folder, created in ((alias_root, created_alias_root), (temporary_root, created_temporary_root)):
            if created:
                try:
                    folder.rmdir()
                except OSError:
                    pass


@contextmanager
def readable_group(group):
    """临时统一分卷名称、合并跨目录分卷或拼接自解压包，原文件只读，整个流程都由 7-Zip 读取。"""
    multi_dir = len(group["parts"]) > 1 and len({part.parent.resolve() for part in group["parts"]}) > 1
    if group.get("rar_parts") and (multi_dir or any(not re.fullmatch(r".+\.part\d+\.rar", part.name, re.I) for part in group["parts"])):
        entries = [(part, f"archive.part{int(PART_RAR.match(canon(part.name)).group('n'))}.rar") for part in group["parts"]]
        with _aliased_parts(entries) as parts:
            yield dict(group, trigger=parts[0], parts=parts)
        return
    if not group.get("sfx") and len(group["parts"]) > 1 and (multi_dir or any(part.name != canon(part.name) for part in group["parts"])):
        entries = [(part, canon(part.name)) for part in group["parts"]]
        trigger_index = next((idx for idx, part in enumerate(group["parts"]) if part == group["trigger"]), 0)
        with _aliased_parts(entries) as parts:
            yield dict(group, trigger=parts[trigger_index], parts=parts)
        return
    if not group.get("sfx"):
        yield group
        return
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    combined = WORK_DIR / f"_sfx_{uuid4().hex}.exe"
    try:
        with combined.open("wb") as output:
            for part in group["parts"]:
                with part.open("rb") as source:
                    shutil.copyfileobj(source, output, 8 * 1024 * 1024)
        yield dict(group, trigger=combined, parts=[combined], sfx=False)
    finally:
        combined.unlink(missing_ok=True)


_SHARE_READ, _SHARE_WRITE, _SHARE_DELETE = 1, 2, 4
_GENERIC_READ, _DELETE = 0x80000000, 0x10000
_OPEN_EXISTING, _OPEN_REPARSE_POINT = 3, 0x00200000
_BASIC_INFO, _DISPOSITION_INFO, _ID_INFO = 0, 4, 18
_FILETIME_UNIX_EPOCH = 116_444_736_000_000_000
_UNSUPPORTED_FILE_INFO = (1, 50, 87)


class _FileInfo(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD), ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME),
        ("written", wintypes.FILETIME), ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD), ("links", wintypes.DWORD), ("id_high", wintypes.DWORD),
        ("id_low", wintypes.DWORD),
    ]


class _BasicInfo(ctypes.Structure):
    _fields_ = [
        ("created", ctypes.c_int64), ("accessed", ctypes.c_int64), ("written", ctypes.c_int64),
        ("changed", ctypes.c_int64), ("attributes", wintypes.DWORD),
    ]


class _IdInfo(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_uint64), ("file_id", ctypes.c_ubyte * 16)]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_create_file = _kernel32.CreateFileW
_create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
_create_file.restype = wintypes.HANDLE
_close_handle = _kernel32.CloseHandle
_close_handle.argtypes = (wintypes.HANDLE,)
_close_handle.restype = wintypes.BOOL
_get_file_info = _kernel32.GetFileInformationByHandle
_get_file_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(_FileInfo))
_get_file_info.restype = wintypes.BOOL
_get_file_info_ex = _kernel32.GetFileInformationByHandleEx
_set_file_info = _kernel32.SetFileInformationByHandle
for _file_info_call in (_get_file_info_ex, _set_file_info):
    _file_info_call.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _file_info_call.restype = wintypes.BOOL


@contextmanager
def archive_handle(path, *, share=_SHARE_READ | _SHARE_WRITE | _SHARE_DELETE, delete=False):
    # 删除时打开路径上的链接本身，避免跟随链接删掉目标文件。
    access = _GENERIC_READ | (_DELETE if delete else 0)
    flags = _OPEN_REPARSE_POINT if delete else 0
    handle = _create_file(str(path), access, share, None, _OPEN_EXISTING, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _close_handle(handle)
        raise
    try:
        yield fd
    finally:
        os.close(fd)


def optional_file_info(handle, kind, info):
    if _get_file_info_ex(handle, kind, ctypes.byref(info), ctypes.sizeof(info)):
        return True
    code = ctypes.get_last_error()
    if code not in _UNSUPPORTED_FILE_INFO:
        raise ctypes.WinError(code)
    return False


def archive_part_signature(path, fd=None):
    if fd is None:
        with archive_handle(path) as opened:
            return archive_part_signature(path, opened)
    handle = msvcrt.get_osfhandle(fd)
    info = _FileInfo()
    if not _get_file_info(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    size = (info.size_high << 32) | info.size_low
    modified = (info.written.dwHighDateTime << 32) | info.written.dwLowDateTime
    basic = _BasicInfo()
    optional_file_info(handle, _BASIC_INFO, basic)
    extended_id = _IdInfo()
    if optional_file_info(handle, _ID_INFO, extended_id) and any(extended_id.file_id):
        volume, file_id = extended_id.volume, bytes(extended_id.file_id).hex()
    else:
        volume, file_id = info.volume, (info.id_high << 32) | info.id_low
    digest = None
    if not basic.changed or not file_id:
        # 文件系统没有提供完整的变化信息时，再读内容确认同名包是否换过。
        with open(fd, "rb", closefd=False) as stream:
            stream.seek(0)
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return [path.as_posix(), size, (modified - _FILETIME_UNIX_EPOCH) * 100, volume, file_id, basic.changed, digest]


def group_signature(group):
    return [archive_part_signature(part) for part in group["parts"]]


def archive_complete(group):
    """7z 头记录了末尾位置，缺分卷时不能把读取失败误报成密码错误。"""
    trigger = group["trigger"]
    if group.get("rar_parts"):
        numbers = [int(PART_RAR.match(canon(part.name)).group("n")) for part in group["parts"]]
        if numbers != list(range(1, len(numbers) + 1)):
            return False
    is_exe = canon(trigger.name).lower().endswith(".exe")
    if is_exe:
        # 只有外层确实是 7z 自解压包时才按 7z 头校验长度；RAR/ZIP 自解压包里无压缩存着 .7z.001 时不能误判。
        if not group.get("sfx"):
            _, overlay_kind = _pe_overlay_info(trigger)
            if overlay_kind != "7z":
                return True
    elif sniff_archive(trigger) != "7z":
        return True
    try:
        with trigger.open("rb") as source:
            head = source.read(2 * 1024 * 1024)
        offset = head.find(b"7z\xbc\xaf\x27\x1c")
        header = head[offset:offset + 32] if offset >= 0 else b""
        if len(header) != 32 or zlib.crc32(header[12:32]) & 0xffffffff != struct.unpack_from("<I", header, 8)[0]:
            return True
        next_offset, next_size = struct.unpack_from("<QQ", header, 12)
        required = offset + 32 + next_offset + next_size
        return sum(p.stat().st_size for p in group["parts"]) >= required
    except (OSError, struct.error):
        return False


def group_ready(group, stable_seconds, seen, signature=None):
    key = group["key"]
    if signature is None:
        try:
            signature = group_signature(group)
        except OSError:
            return False
    record = seen.get(key)
    if record is None or record[0] != signature:
        seen[key] = (signature, time.time())
        return False
    return time.time() - record[1] >= stable_seconds


# ---------------------------------------------------------------- 密码
def parse_listing(text):
    entries = []
    current = {}
    for line in text.splitlines():
        if line.startswith("Path = "):
            if current:
                entries.append(current)
            current = {"path": line[7:]}
        elif line.startswith("Size = "):
            try:
                current["size"] = int(line[7:].strip())
            except ValueError:
                current["size"] = 0
        elif line.startswith("Attributes = "):
            current["attr"] = line[13:].strip()
    if current:
        entries.append(current)
    files = []
    for entry in entries:
        if not entry.get("path") or "attr" not in entry:
            continue
        if entry["attr"].upper().startswith("D"):
            continue
        files.append(entry)
    files.sort(key=lambda e: e.get("size") or 0)
    return files


def try_list(seven, archive, password):
    args = ["l", "-slt", "-sccUTF-8", f"-p{password}" if password else "-p-"]
    rc, out = run_7z(seven, args + [str(archive)])
    return rc == 0, out


def verify_password_stream(seven, archive, password, probe_file):
    """把文件内容流式读一点点就够判断密码对不对，避免为了验密码把几个 G 解出来。"""
    args = ["x", "-so", "-bso0", "-bsp0", "-sccUTF-8", f"-p{password}" if password else "-p-", str(archive), probe_file]
    try:
        proc = subprocess.Popen(
            [seven] + args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError:
        return False
    try:
        return bool(proc.stdout.read(64 * 1024))
    except OSError:
        return False
    finally:
        for closer in (proc.kill, lambda: proc.wait(timeout=10)):
            try:
                closer()
            except (OSError, subprocess.TimeoutExpired):
                pass


def verify_password(seven, archive, password, probe_file, tmpdir):
    args = ["x", "-y", "-bso0", "-bsp0", "-sccUTF-8", f"-o{tmpdir}", f"-p{password}" if password else "-p-", str(archive), probe_file]
    try:
        rc, _ = run_7z(seven, args)
    except subprocess.TimeoutExpired:
        return False
    if rc != 0:
        return False
    return any(p.is_file() for p in Path(tmpdir).rglob("*"))


def choose_password(seven, archive, candidates):
    ok, out = try_list(seven, archive, None)
    if ok:
        files = parse_listing(out)
        if not files:
            return None, out, "空压缩包"
        probe_entry = next((e for e in files if (e.get("size") or 0) > 0), files[0])
        probe = probe_entry["path"]
        big = (probe_entry.get("size") or 0) > 16 * 1024 * 1024
        # 每次试密码用独立临时目录，避免并发解压或手动导入互相删掉探测文件。
        tmpdir = WORK_DIR / f"_pwcheck_{uuid4().hex}"

        def check(password):
            if big:
                return verify_password_stream(seven, archive, password, probe)
            try:
                shutil.rmtree(tmpdir, ignore_errors=True)
                tmpdir.mkdir(parents=True, exist_ok=True)
                return verify_password(seven, archive, password, probe, str(tmpdir))
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)

        if check(None):
            return None, out, "无密码"
        for pwd in candidates:
            if check(pwd):
                return pwd, out, "密码正确"
        return None, out, "密码不正确"

    for pwd in candidates:
        ok2, out2 = try_list(seven, archive, pwd)
        if ok2:
            return pwd, out2, "密码正确"
    return None, out, "需要密码但候选密码都不对"


# ---------------------------------------------------------------- 中文密码的 zip
# 国产压缩软件给 zip 加密时，中文密码常按 GBK 字节存；7-Zip 一律按 UTF-8 算，就会报密码错误。
# 这里自己按 GBK/UTF-8 两种编码去试，并用 zip 自带的 AES 或 ZipCrypto 解开。
ZIP_AES_STRENGTH = {1: 16, 2: 24, 3: 32}
PWD_ENCODINGS = (("utf-8", "UTF-8"), ("gbk", "GBK"), ("utf-16-le", "UTF-16"))


def looks_like_zip(path):
    if canon(path.name).lower().endswith(".zip"):
        return True
    try:
        with open(path, "rb") as f:
            head = f.read(4)
    except OSError:
        return False
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        return True
    return sniff_archive(path) == "zip"


def _read_local_aes_header(fp, info):
    fp.seek(info.header_offset)
    header = fp.read(30)
    if len(header) < 30:
        raise ValueError("zip 头部不完整")
    fields = struct.unpack("<IHHHHHIIIHH", header)
    if fields[0] != 0x04034b50:
        raise ValueError("zip 头部不正确")
    nlen, elen = fields[9], fields[10]
    fp.read(nlen)
    extra = fp.read(elen)
    aes = None
    while len(extra) >= 4:
        hid, hsize = struct.unpack("<HH", extra[:4])
        body = extra[4:4 + hsize]
        if hid == 0x9901 and len(body) >= 7 and body[2:4] == b"AE":
            aes = {"version": struct.unpack("<H", body[:2])[0],
                   "strength": body[4], "actual": struct.unpack("<H", body[5:7])[0]}
        extra = extra[4 + hsize:]
    if not aes or aes["version"] not in (1, 2) or aes["strength"] not in ZIP_AES_STRENGTH:
        raise ValueError("不是 AES 加密的 zip 条目")
    # 带数据描述符或 ZIP64 的文件，本地头部可能不存实际长度。
    return aes, info.compress_size, fp.tell()


def _derive_zip_keys(password, salt, key_len):
    dk = hashlib.pbkdf2_hmac("sha1", password, salt, 1000, 2 * key_len + 2)
    return dk[:key_len], dk[key_len:2 * key_len], dk[-2:]


def _aes_password_ok(zip_path, info, pwd_bytes):
    try:
        with open(zip_path, "rb") as fp:
            aes, _csize, data_off = _read_local_aes_header(fp, info)
            salt_len = {1: 8, 2: 12, 3: 16}[aes["strength"]]
            key_len = ZIP_AES_STRENGTH[aes["strength"]]
            fp.seek(data_off)
            salt = fp.read(salt_len)
            verifier = fp.read(2)
        _enc, _auth, check = _derive_zip_keys(pwd_bytes, salt, key_len)
        return check == verifier
    except (OSError, ValueError, struct.error):
        return False


def _zipcrypto_password_ok(zf, info, pwd_bytes):
    try:
        with zf.open(info, pwd=pwd_bytes) as f:
            f.read(16)
        return True
    except (RuntimeError, zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        return False


def zip_find_password(zip_path, candidates):
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        return None
    with zf:
        entries = [i for i in zf.infolist() if not i.is_dir() and (i.flag_bits & 0x1)]
        if not entries:
            return None
        aes_entry = next((i for i in entries if i.compress_type == 99), None)
        crypto_entry = next((i for i in entries if i.compress_type != 99), None)
        for pwd in candidates:
            for enc, label in PWD_ENCODINGS:
                try:
                    raw = pwd.encode(enc)
                except (LookupError, UnicodeEncodeError):
                    continue
                if aes_entry is not None and _aes_password_ok(zip_path, aes_entry, raw):
                    return raw, label
                if crypto_entry is not None and _zipcrypto_password_ok(zf, crypto_entry, raw):
                    return raw, label
    return None


def _xor_bytes(data, keystream):
    return (int.from_bytes(data, "big") ^ int.from_bytes(keystream, "big")).to_bytes(len(data), "big")


def _decrypt_aes_entry(zip_path, info, pwd_bytes, target):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    with open(zip_path, "rb") as fp:
        aes, csize, data_off = _read_local_aes_header(fp, info)
        if aes["actual"] not in (0, 8):
            raise ValueError("暂不支持这种 zip 压缩方式")
        salt_len = {1: 8, 2: 12, 3: 16}[aes["strength"]]
        key_len = ZIP_AES_STRENGTH[aes["strength"]]
        fp.seek(data_off)
        salt = fp.read(salt_len)
        verifier = fp.read(2)
        if len(salt) != salt_len or len(verifier) != 2:
            raise ValueError("zip 数据被截断")
        enc_key, auth_key, check = _derive_zip_keys(pwd_bytes, salt, key_len)
        if check != verifier:
            raise ValueError("密码不对")
        cipher_len = csize - salt_len - 2 - 10
        if cipher_len < 0:
            raise ValueError("zip 数据长度异常")
        cipher = Cipher(algorithms.AES(enc_key), modes.ECB()).encryptor()
        digest = hmac.new(auth_key, digestmod=hashlib.sha1)
        inflater = zlib.decompressobj(-15) if aes["actual"] == 8 else None
        counter = 1
        remaining = cipher_len
        written, crc = 0, 0
        with open(target, "wb") as out:
            while remaining > 0:
                want = min(16 * 1024 * 1024, remaining)
                chunk = fp.read(want)
                if len(chunk) != want:
                    raise ValueError("zip 数据被截断")
                blocks = (len(chunk) + 15) // 16
                counters = b"".join((counter + i).to_bytes(16, "little") for i in range(blocks))
                keystream = cipher.update(counters)
                counter += blocks
                remaining -= len(chunk)
                digest.update(chunk)
                plain = _xor_bytes(chunk, keystream[:len(chunk)])
                if inflater is not None:
                    plain = inflater.decompress(plain)
                if plain:
                    out.write(plain)
                    written += len(plain)
                    crc = zlib.crc32(plain, crc)
            if inflater is not None:
                tail = inflater.flush()
                if tail:
                    out.write(tail)
                    written += len(tail)
                    crc = zlib.crc32(tail, crc)
                if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
                    raise ValueError("zip 压缩数据不完整")
            stored_mac = fp.read(10)
    if len(stored_mac) != 10 or not hmac.compare_digest(digest.digest()[:10], stored_mac):
        raise ValueError("zip 完整性校验失败，文件可能已损坏")
    if written != info.file_size or (aes["version"] == 1 and crc != info.CRC):
        raise ValueError("zip 文件大小或校验值不正确")


WINDOWS_RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _safe_zip_target(staging_root, filename):
    """核对 zip 内部路径，防止通过 .. 或 Windows 盘符（如 C:/...）写到中转目录外面。"""
    normalized = str(filename or "").replace("\\", "/")
    if not normalized or normalized.startswith("/"):
        raise ValueError("压缩包里包含不安全的文件路径")
    parts = [p for p in PurePosixPath(normalized).parts if p not in ("", ".")]
    if not parts:
        return None
    for part in parts:
        if (part in ("/", "..") or ":" in part or any(ord(ch) < 32 for ch in part)
                or part.split(".")[0].casefold() in WINDOWS_RESERVED_NAMES):
            raise ValueError("压缩包里包含不安全的文件路径")
    target = staging_root.joinpath(*parts)
    if not target.resolve().is_relative_to(staging_root):
        raise ValueError("压缩包里包含不安全的文件路径")
    return target


def extract_zip_with_python(zip_path, pwd_bytes, staging):
    staging = Path(staging)
    staging.mkdir(parents=True, exist_ok=True)
    staging_root = staging.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError("压缩包里包含符号链接，已拒绝解压")
            target = _safe_zip_target(staging_root, info.filename)
            if target is None:
                continue
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            encrypted = bool(info.flag_bits & 0x1)
            if info.compress_type == 99 and encrypted:
                _decrypt_aes_entry(zip_path, info, pwd_bytes, target)
            elif encrypted:
                with zf.open(info, pwd=pwd_bytes) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 8 * 1024 * 1024)
            else:
                with zf.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 8 * 1024 * 1024)


def collect_hints(directory, extra=None, recursive=True):
    """从文件名、文件夹名和小文本里找密码线索（如“2级解压密码GAME158”）。

    recursive=False 时只看这一层，不往子文件夹里找（压缩包在桌面、下载这类大文件夹里时用）。
    """
    hints = []
    seen = set()

    def add(value):
        value = str(value or "").strip().strip("：:=。，,;；")
        if not value or len(value) > 256:
            return
        if value in seen:
            return
        seen.add(value)
        hints.append(value)

    for value in extra or []:
        add(value)

    try:
        walker = os.walk(directory)
        for dirpath, _dirnames, filenames in walker:
            base = Path(dirpath)
            for name in [base.name] + filenames:
                for m in PASSWORD_HINT.finditer(name):
                    add(m.group(1))
            for name in filenames:
                low = name.lower()
                if not low.endswith((".txt", ".url", ".ini", ".md")):
                    continue
                fp = base / name
                try:
                    if fp.stat().st_size > 200_000:
                        continue
                    data = fp.read_bytes()
                except OSError:
                    continue
                for enc in ("utf-8", "gbk"):
                    try:
                        text = data.decode(enc)
                        break
                    except UnicodeDecodeError:
                        text = None
                if text is None:
                    continue
                for m in PASSWORD_HINT.finditer(text):
                    add(m.group(1))
            if not recursive:
                break
    except OSError:
        pass
    return hints


# ---------------------------------------------------------------- 解压
def extract_archive(seven, group, password, staging):
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    args = ["x", "-y", "-bso0", "-bsp0", "-sccUTF-8", f"-o{staging}", f"-p{password}" if password else "-p-", str(group["trigger"])]
    rc, out = run_7z(seven, args)
    return rc, out


def extract_to_staging(seven, group, candidates, staging):
    trigger = group["trigger"]
    pwd, _out, note = choose_password(seven, trigger, candidates)
    if pwd is not None or note in ("无密码", "空压缩包"):
        if note == "密码正确":
            log("  密码已匹配")
        rc, output = extract_archive(seven, group, pwd, staging)
        if rc == 0:
            return True, note
        tail = "\n".join(output.strip().splitlines()[-3:])
        return False, f"解压失败（退出码 {rc}）：{tail}"
    if looks_like_zip(trigger):
        found = zip_find_password(trigger, candidates)
        if found:
            pwd_bytes, label = found
            log(f"  密码已匹配（zip 密码按 {label} 编码）")
            try:
                extract_zip_with_python(trigger, pwd_bytes, staging)
                return True, "密码正确"
            except Exception as e:  # noqa: BLE001 解密失败就当没解开
                return False, f"zip 解密失败：{e}"
    return False, note


def unique(base):
    if not base.exists():
        return base
    i = 2
    while True:
        cand = base.with_name(f"{base.name} ({i})")
        if not cand.exists():
            return cand
        i += 1


def organize(staging, dest, name, at_watch_root):
    items = list(staging.iterdir())
    if not items:
        shutil.rmtree(staging, ignore_errors=True)
        return dest
    if len(items) == 1:
        item = items[0]
        target = unique(dest / item.name)
        shutil.move(str(item), str(target))
        shutil.rmtree(staging, ignore_errors=True)
        return target if target.is_dir() else dest
    if at_watch_root:
        target = unique(dest / name)
        target.mkdir(parents=True, exist_ok=True)
        for item in items:
            shutil.move(str(item), str(unique(target / item.name)))
        shutil.rmtree(staging, ignore_errors=True)
        return target
    for item in items:
        shutil.move(str(item), str(unique(dest / item.name)))
    shutil.rmtree(staging, ignore_errors=True)
    return dest


def publish_game(staging, dest, title=None):
    """去掉单层包装目录，再完整放进编号目录；游戏内部的资源路径不改。"""
    payload = staging
    initial_title = str(title or game_label(staging) or "").strip()
    title = initial_title
    while True:
        items = list(payload.iterdir())
        directories = [p for p in items if p.is_dir()]
        documents = [p for p in items if p.is_file()]
        if (len(directories) != 1 or any(p.suffix.lower() not in (".txt", ".md", ".url", ".html", ".htm", ".pdf") for p in documents)):
            break
        child = directories[0]
        if child.name.lower() not in ("pc", "windows", "win", "win64", "win32", "game", "games", "dist"):
            title = child.name
        for document in documents:
            shutil.move(str(document), str(unique(child / document.name)))
        payload = child
    name = PASSWORD_HINT.sub("", str(title)).strip(" ._-") or "Game"
    source_name = PASSWORD_HINT.sub("", initial_title).strip(" ._-")
    meta = {"name": name[:300]}
    if source_name and source_name != name:
        meta["source_name"] = source_name[:300]
    (payload / GAME_INFO).write_text(json.dumps(meta, ensure_ascii=False) + "\n", encoding="utf-8")
    dest.mkdir(parents=True, exist_ok=True)
    incoming = dest / PUBLISHING_DIR / uuid4().hex
    incoming.parent.mkdir(parents=True, exist_ok=True)
    try:
        # 先搬到同一磁盘的隐藏中转目录，最终改名时扫描看不到半份游戏。
        shutil.move(str(payload), str(incoming))
        numbers = [int(p.name[5:]) for p in dest.iterdir() if re.fullmatch(r"Game_\d+", p.name)]
        number = max(numbers, default=0) + 1
        while True:
            target = dest / f"Game_{number:06d}"
            try:
                if target.exists():
                    number += 1
                    continue
                incoming.rename(target)
                return target
            except OSError:
                if not target.exists():
                    raise
                number += 1
    finally:
        if incoming.exists():
            shutil.rmtree(incoming)
        try:
            incoming.parent.rmdir()
        except OSError:
            pass


def delete_group_files(group, allowed_root=None):
    removed = 0
    root = Path(allowed_root).resolve() if allowed_root is not None else None
    for part in group["parts"]:
        if root is not None:
            try:
                if not part.resolve().is_relative_to(root):
                    continue
            except OSError:
                continue
        try:
            part.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def mark_archive_for_deletion(fd, delete):
    disposition = wintypes.BOOLEAN(delete)
    if not _set_file_info(msvcrt.get_osfhandle(fd), _DISPOSITION_INFO,
                          ctypes.byref(disposition), ctypes.sizeof(disposition)):
        raise ctypes.WinError(ctypes.get_last_error())


def delete_source_group(group):
    """只有所有分卷都还是刚处理过的文件，才通过已核对的句柄删除。"""
    try:
        with ExitStack() as stack:
            sources = [(part, stack.enter_context(archive_handle(part, share=_SHARE_READ, delete=True)))
                       for part in group["parts"]]
            if [archive_part_signature(part, fd) for part, fd in sources] != group["processed_signature"]:
                log(f"  原压缩包已变化，保留当前文件：{group['trigger'].name}")
                return 0
            marked = []
            try:
                for part, fd in sources:
                    mark_archive_for_deletion(fd, True)
                    marked.append((part, fd))
            except OSError:
                # 文件要等句柄关闭才删除，标记失败时先撤回已标记的分卷。
                for part, fd in reversed(marked):
                    try:
                        mark_archive_for_deletion(fd, False)
                    except OSError as error:
                        log(f"  无法撤回清理：{part.name}：{error}")
                raise
    except OSError as error:
        log(f"  原压缩包未能清理：{group['trigger'].name}：{error}")
        return 0
    return len(sources)


# ---------------------------------------------------------------- 嵌套压缩包
def is_application_dir(directory, filenames, dirnames):
    """已能运行的程序目录不再拆内部资源包、模组和存档。"""
    names = {name.lower() for name in filenames}
    exes = [Path(directory) / name for name in filenames if name.lower().endswith(".exe")]
    dirs = {name.lower() for name in dirnames}
    # 下载包也可能附带推广程序和 PC 子目录，只有运行资源的特征才算游戏目录。
    resources = bool(dirs & {"game", "data", "www", "renpy", "engine", "content", "resources", "assets", "gamedata", "res", "lib"})
    resources = resources or any(path.stem.lower() + "_data" in dirs for path in exes)
    resources = resources or any(name.endswith((".dll", ".pck", ".rgss3a", ".rgss2a", ".rgssad")) for name in names)
    return bool(exes and resources and any(not executable_archive(path) for path in exes))


def iter_archives_in(directory, extra_volume_dirs=()):
    for dirpath, dirnames, filenames in os.walk(directory):
        if is_application_dir(dirpath, filenames, dirnames):
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith("_")]
        for fname in filenames:
            path = Path(dirpath) / fname
            if clean_name(path).lower() in ("存档", "save", "saves", "savegame", "savegames"):
                continue
            # 中转目录里的文件都是已解出的成品，不能把伪装成 .tmp 的嵌套包误当成下载临时文件跳过。
            group = archive_group(path, extra_dirs=extra_volume_dirs, allow_temp_suffix=True)
            if group:
                yield group


def process_nested(seven, directory, passwords, cfg, depth, watch_roots, progress=None, handled=None,
                   android_archives=None, extra_volume_dirs=(), staging_root=None):
    handled = handled if handled is not None else set()
    android_archives = android_archives if android_archives is not None else []
    root_dir = Path(staging_root or directory).resolve()
    groups = [g for g in iter_archives_in(directory, extra_volume_dirs=extra_volume_dirs) if g["key"] not in handled]
    if depth <= 0:
        return [f"{g['trigger'].name}：已达到套娃层数限制" for g in groups]
    failures = []
    for group in groups:
        handled.add(group["key"])
        trigger = group["trigger"]
        if not trigger.exists():
            continue
        parent = trigger.parent
        log(f"发现嵌套压缩包：{trigger.name}")
        if not archive_complete(group):
            message = "分卷还没下齐，或压缩包不完整"
            failures.append(f"{trigger.name}：{message}")
            if progress:
                progress({"phase": "result", "file": trigger.name, "path": str(trigger), "ok": False, "message": message})
            continue
        if progress:
            progress({"phase": "extracting", "file": trigger.name, "message": "正在解压里面的压缩包"})
        hints = collect_hints(directory, passwords)
        staging = WORK_DIR / f"_nested_{uuid4().hex}"
        with readable_group(group) as readable:
            android_only = archive_is_android(seven, readable, hints)
            if android_only and cfg.get("android") in ("archive", "delete"):
                android_archives.append(group)
                continue
            ok, note = extract_to_staging(seven, readable, hints, staging)
        if not ok:
            shutil.rmtree(staging, ignore_errors=True)
            log(f"  跳过嵌套包：{note} —— {trigger.name}")
            failures.append(f"{trigger.name}：{note}")
            if progress:
                progress({"phase": "result", "file": trigger.name, "path": str(trigger), "ok": False, "message": note})
            continue
        target = organize(staging, parent, group.get("name_override") or clean_name(trigger), parent == directory)
        log(f"  嵌套包已解压：{trigger.name}")
        # 内层包是外层包里的副本，只清理中转目录里的部分，不能误删从下载目录借用的续卷。
        delete_group_files(group, allowed_root=root_dir)
        if progress:
            progress({"phase": "result", "file": trigger.name, "path": str(trigger), "ok": True, "message": "已解压"})
        failures.extend(process_nested(seven, target if target.is_dir() else parent, hints, cfg, depth - 1,
                                       watch_roots, progress, handled, android_archives,
                                       extra_volume_dirs=extra_volume_dirs, staging_root=root_dir))
    return failures


def rename_stripped(directory):
    """把解压出来的 xxx.apk删 这类文件改名成 xxx.apk。"""
    for dirpath, dirnames, filenames in os.walk(directory, topdown=False):
        for name in filenames + dirnames:
            if not name.endswith("删"):
                continue
            src = Path(dirpath) / name
            dst = src.with_name(canon(name))
            if src.exists() and not dst.exists():
                try:
                    src.rename(dst)
                except OSError:
                    pass


# ---------------------------------------------------------------- 推广残余与常见工具过滤
ENGINE_FILES = {"unityplayer.dll", "rpg_core.js", "rmmz_core.js", "game.ini"}
ENGINE_DIRS = {"renpy", "engine"}


def _has_engine_markers(names, dirs=()):
    if names & ENGINE_FILES or set(dirs) & ENGINE_DIRS:
        return True
    return any(n.endswith((".pck", ".rgss3a", ".rgss2a", ".rgssad")) for n in names)


def _is_promo_dir_files(filenames):
    """识别论坛附带的推广安装目录（含 promotion.json 且无游戏引擎特征），避免把推广程序当游戏。"""
    lows = {canon(n).lower() for n in filenames}
    if "promotion.json" not in lows:
        return False
    if _has_engine_markers(lows):
        return False
    return "laowang.exe" in lows or any(n.endswith(".bat") for n in lows) or not any(n.endswith(".dll") for n in lows)


ARCHIVE_OUTER_EXT = (".zip", ".rar", ".7z", ".001", ".z01", ".r00")


def _looks_like_archive_name(name):
    low = canon(name).lower()
    return low.endswith(ARCHIVE_OUTER_EXT) or bool(re.search(r"\.(?:zip|rar|7z)\.\d{3}$|\.(?:z|r)\d{2}$", low))


def listing_is_utility(text):
    """识别 7-Zip / Bandizip / WinRAR / 独立 MTool 这类工具包，不把它们当游戏解压。"""
    entries = parse_listing(text)
    if not entries:
        return False
    names = set()
    dirs = set()
    mtool_roots = set()
    parsed = []
    for entry in entries:
        parts = PurePosixPath(entry["path"].replace("\\", "/")).parts
        if not parts:
            continue
        low_parts = tuple(p.lower() for p in parts)
        low_name = canon(parts[-1]).lower()
        size = entry.get("size") or 0
        names.add(low_name)
        dirs.update(low_parts[:-1])
        parsed.append((low_parts, low_name, size))
        if low_name in ("mtoolstartok", "mtool.exe"):
            mtool_roots.add(low_parts[:-1])
    if _has_engine_markers(names, dirs):
        return False
    has_large_or_archive = any(_looks_like_archive_name(name) or size > 50 * 1024 * 1024 for _, name, size in parsed)
    if not has_large_or_archive:
        if {"7z.exe", "7z.dll"}.issubset(names) and ({"7zfm.exe", "7zg.exe", "7-zip.chm"} & names):
            return True
        if "bandizip.exe" in names and ({"bz.exe", "ark.x64.dll", "ark.x86.dll"} & names):
            return True
        if "winrar.exe" in names and ({"rar.exe", "unrar.exe", "default.sfx"} & names):
            return True
    if not mtool_roots and {"nw.dll", "packagev.json"}.issubset(names) and {"gamelib", "gamesavebackup"}.issubset(dirs):
        for low_parts, low_name, _ in parsed:
            if low_name == "packagev.json":
                mtool_roots.add(low_parts[:-1])
    if mtool_roots and "nw.dll" in names:
        has_mtool_exe = False
        for low_parts, low_name, size in parsed:
            if any(low_parts[:len(root)] == root for root in mtool_roots):
                if low_name.endswith(".exe"):
                    has_mtool_exe = True
                continue
            # MTool 外部只能有小型启动脚本或说明文件；若有嵌套压缩包、大文件、其他程序或安卓包，则是附带了 MTool 的游戏包。
            if (low_name.endswith(".exe") or low_name.endswith(ANDROID_EXT)
                    or _looks_like_archive_name(low_name) or size > 1024 * 1024):
                return False
        return has_mtool_exe
    return False


def archive_is_utility(seven, group, passwords):
    for pwd in [None, *passwords]:
        ok, out = try_list(seven, group["trigger"], pwd)
        if not ok:
            continue
        return listing_is_utility(out)
    return False


def _has_real_payload(directory):
    """清掉安卓安装包之后，检查目录里是否还有真正的 PC 游戏内容（不含说明文档和推广目录）。"""
    for dirpath, _dirnames, filenames in os.walk(directory):
        if _is_promo_dir_files(filenames):
            continue
        for name in filenames:
            low = canon(name).lower()
            if not low.endswith(DOC_EXT):
                return True
    return False


# ---------------------------------------------------------------- 安卓版
def is_android_file(name):
    return canon(name).lower().endswith(ANDROID_EXT)


def archive_is_android(seven, group, passwords):
    """压缩包里除了说明、广告、推广类文件，装的全是安卓安装包。"""
    for pwd in [None, *passwords]:
        ok, out = try_list(seven, group["trigger"], pwd)
        if not ok:
            continue
        by_dir = {}
        for e in parse_listing(out):
            pure = PurePosixPath(e["path"].replace("\\", "/"))
            by_dir.setdefault(str(pure.parent).lower(), []).append(canon(pure.name).lower())
        payload = []
        for dir_files in by_dir.values():
            if _is_promo_dir_files(dir_files):
                continue
            payload.extend(n for n in dir_files if not n.endswith(DOC_EXT))
        return bool(payload) and all(n.endswith(ANDROID_EXT) for n in payload)
    return False


def android_path(path, watch_roots, cfg):
    """在安卓文件夹里对应的位置，保留原来在监视目录里的相对路径：games/xx/AZ/a.apk → android/xx/AZ/a.apk。"""
    for root in watch_roots:
        try:
            return android_root(cfg) / path.relative_to(root)
        except ValueError:
            continue
    return android_root(cfg) / path.name


def move_to_android(path, watch_roots, cfg, strip=True):
    target = android_path(path, watch_roots, cfg)
    if strip:
        target = target.with_name(canon(target.name))
    target = unique(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(target))
    return target


def handle_android_file(path, watch_roots, cfg):
    """单个安卓安装包（apk）按设置挪走或删掉。"""
    if cfg.get("android", "keep") == "delete":
        path.unlink()
        log(f"  安卓版按设置删掉了：{path.name}")
    else:
        log(f"  安卓版挪进了安卓文件夹：{move_to_android(path, watch_roots, cfg)}")
    prune_empty_parents(path.parent, watch_roots)


def divert_android_archive(group, cfg, watch_roots):
    """只装着安卓版的压缩包：设置成不解压或删除时在这里处理掉，返回 True 表示不用再解压了。"""
    mode = cfg.get("android", "keep")
    if mode not in ("archive", "delete"):
        return False
    if mode == "delete":
        removed = delete_source_group(group)
        if not removed:
            return False
        log(f"  这是安卓版，按设置删掉了（{removed} 个文件）")
    else:
        for part in group["parts"]:
            moved = move_to_android(part, watch_roots, cfg, strip=False)
        log(f"  这是安卓版，按设置原样挪进了安卓文件夹：{moved.parent}")
    prune_empty_parents(group["trigger"].parent, watch_roots)
    return True


def sweep_android(directory, watch_roots, cfg):
    """解压出来的安卓安装包按设置挪走或删掉，返回处理的数量。"""
    if directory == android_root(cfg) or android_root(cfg) in directory.parents:
        return 0
    handled = 0
    for dirpath, _dirnames, filenames in os.walk(directory):
        for name in filenames:
            if is_android_file(name):
                try:
                    handle_android_file(Path(dirpath) / name, watch_roots, cfg)
                    handled += 1
                except OSError as e:
                    log(f"  安卓版处理失败：{name}：{e}")
    return handled


def output_dir(parent, android_only, watch_roots, cfg):
    """PC 版统一进入游戏目录，安卓版沿用安卓目录。"""
    if not android_only:
        return games_root(cfg)
    target = android_path(parent, watch_roots, cfg)
    target.mkdir(parents=True, exist_ok=True)
    return target


def prune_empty_parents(folder, watch_roots):
    """往上删掉空文件夹，到监视目录为止。"""
    folder = Path(folder)
    while folder not in watch_roots and any(r in folder.parents for r in watch_roots):
        try:
            if any(folder.iterdir()):
                return
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def remove_empty_dirs(directory):
    for dirpath, _dirnames, _filenames in os.walk(directory, topdown=False):
        p = Path(dirpath)
        try:
            if p != directory and not any(p.iterdir()):
                p.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------- 主流程
def process_group(seven, group, cfg, passwords, watch_roots, into=None, progress=None, expected_signature=None):
    """解压一组压缩包并整理好，返回 (成功没有, 说明)。

    into：解压进这个文件夹（游戏库手动导入用）。这时只装着安卓版的压缩包解到安卓文件夹，
    原压缩包不动，删不删由导入那边决定。
    """
    trigger = group["trigger"]
    parent = trigger.parent
    log(f"发现压缩包：{trigger.name}（{human_size(trigger.stat().st_size)}）")
    if not archive_complete(group):
        return False, "分卷还没下齐，或压缩包仍在下载"
    if into is None:
        validate_layout(cfg)
    hints = collect_hints(parent, passwords, recursive=False)
    for ancestor in parent.parents:
        if not any(ancestor == root or root in ancestor.parents for root in watch_roots):
            break
        hints = collect_hints(ancestor, hints, recursive=False)
    staging = WORK_DIR / f"_staging_{uuid4().hex}"
    try:
        android_archives = []
        failures = []
        with ExitStack() as stack:
            # 读取及嵌套借用续卷期间阻止原文件被写入；所有临时硬链接清理后，再从同一批句柄取变化信息。
            sources = [(part, stack.enter_context(archive_handle(part, share=_SHARE_READ | _SHARE_DELETE)))
                       for part in group["parts"]]
            if expected_signature is not None and [archive_part_signature(part, fd) for part, fd in sources] != expected_signature:
                return False, "压缩包在解压前已变化，稍后再试"
            with readable_group(group) as readable:
                utility_only = into is None and archive_is_utility(seven, readable, hints)
                android_only = False if utility_only else archive_is_android(seven, readable, hints)
                divert = android_only and into is None and cfg.get("android") in ("archive", "delete")
                if not utility_only and not divert:
                    ok, note = extract_to_staging(seven, readable, hints, staging)
            if not utility_only and not divert and ok:
                all_pwds = collect_hints(staging, hints)
                failures = process_nested(seven, staging, all_pwds, cfg, int(cfg.get("nested_depth", 3)),
                                          [staging], progress, android_archives=android_archives,
                                          extra_volume_dirs=[parent], staging_root=staging)
            if utility_only or divert or (ok and not failures):
                group["processed_signature"] = [archive_part_signature(part, fd) for part, fd in sources]
        if utility_only:
            log(f"  这是工具软件，已跳过（保留原文件）：{trigger.name}")
            return True, "工具软件（已跳过）"
        if divert:
            if divert_android_archive(group, cfg, watch_roots):
                return True, "安卓版"
            return False, "安卓版原包已变化或无法清理"
        if not ok:
            log(f"  跳过：{note} —— {trigger.name}")
            return False, note
        if failures:
            # 全部解开才交给游戏库，内层失败时保留下载区的原包供补密码后重试。
            return False, "里面的压缩包没解开，原包已保留：" + "；".join(failures[:3])
        rename_stripped(staging)
        staging_root = staging.resolve()
        for inner in android_archives:
            if cfg.get("android") == "delete":
                delete_group_files(inner, allowed_root=staging_root)
            else:
                for part in inner["parts"]:
                    try:
                        if not part.resolve().is_relative_to(staging_root):
                            continue
                    except OSError:
                        continue
                    move_to_android(part, [staging], cfg, strip=False)
        swept_android = sweep_android(staging, [staging], cfg)
        remove_empty_dirs(staging)
        title = group.get("name_override") or clean_name(trigger)
        if android_only:
            out_dir = output_dir(parent, True, watch_roots, cfg)
            dest = organize(staging, out_dir, title, True)
        elif (android_archives or swept_android) and not _has_real_payload(staging):
            log("  只包含安卓版与附带说明/推广文件，未发布到游戏目录")
            dest = android_root(cfg)
        elif any(staging.iterdir()):
            dest = publish_game(staging, into if into is not None else games_root(cfg), title)
        else:
            dest = android_root(cfg)
        log(f"  已解压到：{dest}")
        if into is None and cfg.get("delete_archive", True):
            removed = delete_source_group(group)
            if removed:
                log(f"  已删除压缩包 {removed} 个")
        return True, note
    finally:
        shutil.rmtree(staging, ignore_errors=True)


@contextmanager
def scan_lock(wait=False, on_wait=None):
    """刷新和独立监视共用一把文件锁，避免同时整理、删除同一个压缩包。"""
    SCAN_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(SCAN_LOCK, "a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        announced = False
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if not wait:
                    yield False
                    return
                if not announced and on_wait:
                    on_wait()
                    announced = True
                time.sleep(0.25)
        try:
            yield True
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def scan_once(cfg, seven, state, seen, cooldown, force=False):
    with scan_lock() as acquired:
        if not acquired:
            log("已有解压任务在运行，本轮稍后再试")
            return
        if software_update_pending():
            return
        state.update(load_state())
        return _scan_once(cfg, seven, state, seen, cooldown, force)


def _scan_once(cfg, seven, state, seen, cooldown, force=False, progress=None):
    report = {"processed": 0, "succeeded": 0, "failed": 0, "waiting": 0}

    def result(path, ok, message):
        report["processed"] += 1
        report["succeeded" if ok else "failed"] += 1
        if progress:
            progress({"phase": "result", "file": path.name, "ok": ok, "message": message})

    def nested_progress(event):
        if event["phase"] == "result":
            result(Path(event["file"]), event["ok"], event["message"])
        elif progress:
            progress(event)

    validate_layout(cfg)
    watch_roots = download_roots(cfg)
    found = 0
    stable = float(cfg.get("stable_seconds", 8))
    android_dir = android_root(cfg)
    for root in watch_roots:
        if not root.exists():
            log(f"监视目录不存在：{root}")
            continue
        max_depth = int(cfg.get("scan_depth", 6))
        for dirpath, dirnames, filenames in os.walk(root):
            rel = len(Path(dirpath).relative_to(root).parts)
            if rel >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith("_")
                           and (Path(dirpath) / d).resolve() != android_dir]
            for fname in filenames:
                if is_temp_file(fname):
                    continue
                path = Path(dirpath) / fname
                if is_android_file(fname):
                    # 直接下载下来的 apk，下载完就按设置挪走或删掉
                    if force or group_ready({"key": str(path).lower(), "parts": [path]}, stable, seen):
                        try:
                            handle_android_file(path, watch_roots, cfg)
                            result(path, True, "安卓版已按设置处理")
                        except OSError as e:
                            log(f"  安卓版处理失败：{fname}：{e}")
                            result(path, False, str(e))
                    else:
                        report["waiting"] += 1
                    continue
                group = archive_group(path)
                if not group:
                    continue
                try:
                    signature = group_signature(group)
                except OSError:
                    report["waiting"] += 1
                    continue
                saved = state.get(str(path))
                if saved is True or saved == [part[:3] for part in signature]:
                    # 补齐旧记录中的文件标识，避免把保留的旧包全部再解一遍。
                    state[str(path)] = signature
                if state.get(str(path)) == signature:
                    continue
                if not archive_complete(group):
                    report["waiting"] += 1
                    continue
                if time.time() - cooldown.get(group["key"], 0) < 120:
                    continue
                if not force and not group_ready(group, stable, seen, signature):
                    report["waiting"] += 1
                    continue
                state.pop(str(path), None)
                found += 1
                if progress:
                    progress({"phase": "extracting", "file": path.name, "message": "正在解压"})
                try:
                    ok, note = process_group(seven, group, cfg, cfg.get("passwords") or [], watch_roots,
                                             progress=nested_progress, expected_signature=signature)
                except Exception as e:  # noqa: BLE001 单个文件出错不影响其它
                    log(f"  处理异常：{path.name}：{e}")
                    ok, note = False, str(e)
                result(path, ok, "已解压" if ok else note)
                if ok:
                    state[str(path)] = group["processed_signature"]
                else:
                    cooldown[group["key"]] = time.time()
    if found == 0:
        log("扫描完成，没有发现可解压的压缩包")
    else:
        log(f"扫描完成，处理了 {found} 个压缩包")
    for key in list(state):
        path = Path(key)
        if path.exists():
            continue
        # 下载盘（如移动硬盘）或所在监视目录暂时不可用时，保留已处理记录，免得下次插回全部重解。
        if path.anchor and not Path(path.anchor).exists():
            continue
        if any((root == path or root in path.parents) and not root.exists() for root in watch_roots):
            continue
        del state[key]
    save_state(state)
    return report


def scan_for_library(seven):
    """游戏库刷新：先确认文件大小稳定，再解压并向页面报告结果。"""
    def progress(event):
        print(EVENT_PREFIX + json.dumps(event, ensure_ascii=False), flush=True)

    def waiting():
        progress({"phase": "waiting", "message": "正在等自动解压完成"})

    with scan_lock(wait=True, on_wait=waiting):
        cfg = load_config()
        progress({"phase": "checking", "message": "正在检查下载文件夹"})
        state, seen, cooldown = load_state(), {}, {}
        report = _scan_once(cfg, seven, state, seen, cooldown, progress=progress)
        if report["waiting"]:
            progress({"phase": "waiting", "message": "正在确认压缩包已下载完成"})
            time.sleep(max(float(cfg.get("stable_seconds", 8)), 0))
            report = _scan_once(load_config(), seven, state, seen, cooldown, progress=progress)
        progress({"phase": "finished", **report})


def load_state():
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    temporary = None
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = STATE_PATH.with_name(f"{STATE_PATH.name}.{uuid4().hex}.tmp")
        with temporary.open("x", encoding="utf-8") as output:
            json.dump(state, output, ensure_ascii=False, indent=2)
            output.flush()
            os.fsync(output.fileno())
        deadline = time.monotonic() + 5
        while True:
            try:
                os.replace(temporary, STATE_PATH)
                temporary = None
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    except OSError:
        pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def watch_loop(cfg, seven, watch_dirs=None):
    state = load_state()
    seen = {}
    cooldown = {}
    log("开始监视，按 Ctrl+C 退出")
    validate_layout(cfg)
    games_root(cfg).mkdir(parents=True, exist_ok=True)
    for p in download_roots(cfg):
        p.mkdir(parents=True, exist_ok=True)
        log(f"监视目录：{p}")
    log(f"游戏目录：{games_root(cfg)}")
    log(f"安卓版：{ANDROID_MODES.get(cfg.get('android'), cfg.get('android'))}（安卓文件夹：{android_root(cfg)}）")
    while True:
        if software_update_pending():
            log("游戏库正在更新，自动解压稍后重新打开")
            return
        scan_once(cfg, seven, state, seen, cooldown)
        time.sleep(float(cfg.get("poll_seconds", 10)))
        # 每轮重新读设置，在游戏库「设置」里改了马上生效
        old_passwords = set(cfg.get("passwords") or [])
        cfg = load_config()
        # 密码都不对的压缩包要冷却两分钟再试；加了新密码就不用等，下一轮马上重试
        if set(cfg.get("passwords") or []) - old_passwords and cooldown:
            log("加了新密码，马上重试之前没解开的压缩包")
            cooldown.clear()
        if watch_dirs:
            cfg["download_dirs"] = watch_dirs


def main():
    parser = argparse.ArgumentParser(description="自动解压下载文件夹里的压缩包")
    parser.add_argument("--once", action="store_true", help="只扫描一次就退出")
    parser.add_argument("--file", help="只处理指定的压缩包")
    parser.add_argument("--dir", nargs="*", help="临时指定要监视的目录")
    parser.add_argument("--events", action="store_true", help="向游戏库报告解压进度")
    args = parser.parse_args()
    if software_update_pending():
        log("游戏库正在更新，请等更新完成后再打开")
        return
    if args.events:
        # 游戏库按 UTF-8 读进度；打包成 exe 后没有 python -X utf8 可用，在这里指定
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")

    cfg = load_config()
    if args.dir:
        cfg["download_dirs"] = args.dir
    seven = find_seven_zip(cfg)
    if not seven:
        log("找不到 7z.exe，请安装 7-Zip，或在 config.json 的 seven_zip 里填路径")
        sys.exit(1)

    if args.file:
        path = Path(args.file)
        if not path.is_absolute():
            path = (ROOT / path).resolve()
        group = archive_group(path)
        if not group:
            log(f"不是可识别的压缩包（或不是分卷第一份）：{path}")
            sys.exit(1)
        with scan_lock() as acquired:
            if not acquired:
                log("已有解压任务在运行，请等它完成后再试")
                sys.exit(1)
            ok, _ = process_group(seven, group, cfg, cfg.get("passwords") or [], [path.parent.resolve()])
        sys.exit(0 if ok else 1)

    if args.once:
        if args.events:
            scan_for_library(seven)
        else:
            scan_once(cfg, seven, load_state(), {}, {}, force=True)
        return
    try:
        watch_loop(cfg, seven, args.dir)
    except KeyboardInterrupt:
        log("已退出")


if __name__ == "__main__":
    main()
