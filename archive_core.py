import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
TARGETS_FILE = BASE_DIR / "archive_targets.json"
CONTENT_ROOT = BASE_DIR / "content"
CONFIG_FILE = BASE_DIR / "config.json"
TOKENS_FILE = BASE_DIR / "tokens.json"
ARCHIVE_DB_FILE = BASE_DIR / "archive.sqlite3"
MANIFEST_FILENAME = "archive_manifest.json"
LOGS_DIR = BASE_DIR / "logs"
SYNC_LOG_FILE = LOGS_DIR / "sync.log"
SYNC_LOCK_FILE = BASE_DIR / ".sync.lock"
SYNC_STATE_FILE = BASE_DIR / "sync_state.json"

_TARGETS_LOCK = threading.RLock()
_STATE_LOCK = threading.RLock()
_PROFILES_LOCK = threading.RLock()

MEDIA_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".webm", ".mov"}
VIDEO_EXTS = {".mp4", ".webm", ".mov"}
TWEET_ID_RE = re.compile(r"(?:^|_)(\d{10,25})(?:_|$)")
TWEET_MEDIA_RE = re.compile(r"(?:^|_)(\d{10,25})_(\d+)(?:_dup\d+)?$")

NON_USER_SEGMENTS = {
    "home",
    "explore",
    "notifications",
    "messages",
    "i",
    "search",
    "settings",
    "compose",
    "login",
    "logout",
}


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data) -> None:
    """原子写入 JSON（临时文件 + fsync + os.replace），防止中断导致文件损坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def sanitize_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip()


def resolve_disk_dir_name(content_root: Path, username: str) -> str:
    """在大小写不敏感文件系统上匹配磁盘实际目录名（如 thesirbao -> TheSirBAO）。"""
    clean = username.lstrip("@").strip()
    if not clean or not content_root.exists():
        return clean
    low = clean.lower()
    for p in content_root.iterdir():
        if p.is_dir() and p.name.lower() == low:
            return p.name
    return clean


# ---------------------------------------------------------------------------
# Token / Cookie 管理（优先级：环境变量 > tokens.json > config.json 迁移）
# ---------------------------------------------------------------------------

def _mask_secret(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 10:
        return val[:2] + "***"
    return f"{val[:6]}...{val[-4:]}"


def load_tokens(tokens_file: Path = TOKENS_FILE, config_file: Path = CONFIG_FILE) -> dict[str, str]:
    env_auth = os.environ.get("X_AUTH_TOKEN", "").strip()
    env_ct0 = os.environ.get("X_CT0", "").strip()
    if env_auth and env_ct0:
        return {"auth_token": env_auth, "ct0": env_ct0, "source": "env"}

    data = _read_json(tokens_file, {})
    if isinstance(data, dict):
        auth = str(data.get("auth_token") or "").strip()
        ct0 = str(data.get("ct0") or "").strip()
        if auth or ct0:
            return {"auth_token": auth, "ct0": ct0, "source": "tokens.json"}

    # 兼容迁移：若 tokens.json 为空而 config.json 仍有旧 cookie，读取之
    cfg = _read_json(config_file, {})
    cookies = cfg.get("extractor", {}).get("twitter", {}).get("cookies", {})
    if isinstance(cookies, dict):
        auth = str(cookies.get("auth_token") or "").strip()
        ct0 = str(cookies.get("ct0") or "").strip()
        if auth or ct0:
            return {"auth_token": auth, "ct0": ct0, "source": "config.json"}

    return {"auth_token": "", "ct0": "", "source": "none"}


def save_tokens(auth_token: str, ct0: str, tokens_file: Path = TOKENS_FILE) -> dict:
    payload = {
        "auth_token": auth_token.strip(),
        "ct0": ct0.strip(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_json(tokens_file, payload)
    return get_token_status(tokens_file)


def get_token_status(tokens_file: Path = TOKENS_FILE, config_file: Path = CONFIG_FILE) -> dict:
    tok = load_tokens(tokens_file, config_file)
    auth = tok["auth_token"]
    ct0 = tok["ct0"]
    return {
        "configured": bool(auth and ct0),
        "source": tok["source"],
        "auth_token_masked": _mask_secret(auth),
        "ct0_masked": _mask_secret(ct0),
    }


# ---------------------------------------------------------------------------
# 主账号列表与输入解析
# ---------------------------------------------------------------------------

def load_targets(path: Path = TARGETS_FILE, content_root: Path = CONTENT_ROOT) -> list[str]:
    data = _read_json(path, [])
    if not isinstance(data, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for x in data:
        clean = str(x).lstrip("@").strip()
        if not clean:
            continue
        resolved = resolve_disk_dir_name(content_root, clean)
        low = resolved.lower()
        if low not in seen:
            seen.add(low)
            result.append(resolved)
    return result


def save_targets(path: Path, targets: list[str], content_root: Path = CONTENT_ROOT) -> list[str]:
    with _TARGETS_LOCK:
        seen: set[str] = set()
        ordered: list[str] = []
        for t in targets:
            clean = str(t).lstrip("@").strip()
            if not clean:
                continue
            resolved = resolve_disk_dir_name(content_root, clean)
            low = resolved.lower()
            if low not in seen:
                seen.add(low)
                ordered.append(resolved)
        _write_json(path, ordered)
        return ordered


def save_target(path: Path, username: str, content_root: Path = CONTENT_ROOT) -> str:
    with _TARGETS_LOCK:
        clean = username.lstrip("@").strip()
        if not clean:
            return ""
        resolved = resolve_disk_dir_name(content_root, clean)
        targets = load_targets(path, content_root)
        if resolved.lower() not in {t.lower() for t in targets}:
            targets.append(resolved)
            save_targets(path, targets, content_root)
        return resolved


def parse_input(raw_input: str) -> tuple[str, str | None]:
    val = raw_input.strip()
    if not val:
        raise ValueError("输入不能为空")

    if not val.startswith(("http://", "https://")) and "/" not in val:
        username = val.lstrip("@").strip()
        if not username:
            raise ValueError("无效的用户名")
        return f"https://x.com/{username}", username

    parsed = urlparse(val)
    host = parsed.netloc.lower()
    if "x.com" in host or "twitter.com" in host:
        parts = [p for p in parsed.path.split("/") if p]
        if parts and parts[0].lower() not in NON_USER_SEGMENTS:
            candidate = parts[0].lstrip("@")
            if re.match(r"^[A-Za-z0-9_]{1,15}$", candidate):
                return val, candidate
        return val, None

    return val, None


def parse_targets_batch(raw_text: str) -> list[str]:
    """解析多行、逗号或空格分隔的批量目标输入，去重保序。"""
    tokens = [t.strip() for t in re.split(r"[\s,，;；]+", raw_text.strip()) if t.strip()]
    seen: set[str] = set()
    result: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            result.append(tok)
    return result


# ---------------------------------------------------------------------------
# 清单维护（只加不删）与目录整理
# ---------------------------------------------------------------------------

def refresh_user_manifest(user_dir: Path) -> dict | None:
    """扫描用户目录（只加不删），维护 archive_manifest.json"""
    if not user_dir.exists() or not user_dir.is_dir():
        return None
    manifest_path = user_dir / MANIFEST_FILENAME

    existing_map: dict[str, dict] = {}
    old_data = _read_json(manifest_path, {})
    if isinstance(old_data, dict):
        for item in old_data.get("files", []):
            rel = item.get("rel_in_user")
            if rel:
                existing_map[rel] = item

    current_rels: set[str] = set()
    for f in sorted(user_dir.rglob("*"), key=lambda p: p.as_posix()):
        if not f.is_file() or f.name in (MANIFEST_FILENAME, ".DS_Store"):
            continue
        rel_in_user = f.relative_to(user_dir).as_posix()
        current_rels.add(rel_in_user)
        stat = f.stat()
        existing_map[rel_in_user] = {
            "name": f.name,
            "rel_in_user": rel_in_user,
            "rel_in_content": f.relative_to(user_dir.parent).as_posix(),
            "ext": f.suffix.lower(),
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "present_on_disk": True,
        }

    for rel, item in existing_map.items():
        if rel not in current_rels:
            item["present_on_disk"] = False

    files_list = sorted(existing_map.values(), key=lambda x: x["rel_in_user"])
    payload = {
        "user": user_dir.name,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "total_files": len(files_list),
        "present_files": len(current_rels),
        "files": files_list,
    }
    _write_json(manifest_path, payload)
    return payload


def refresh_all_manifests(content_root: Path = CONTENT_ROOT, targets: list[str] | None = None) -> int:
    if not content_root.exists():
        return 0
    dirs_to_refresh: list[Path] = []
    if targets:
        seen = set()
        for t in targets:
            resolved = resolve_disk_dir_name(content_root, t)
            d = content_root / resolved
            if d.is_dir() and d.name.lower() not in seen:
                seen.add(d.name.lower())
                dirs_to_refresh.append(d)
    else:
        dirs_to_refresh = [
            p for p in sorted(content_root.iterdir())
            if p.is_dir() and p.name != "comments"
        ]

    return sum(1 for d in dirs_to_refresh if refresh_user_manifest(d) is not None)


def move_item_safe(src: Path, dst_dir: Path) -> int:
    """安全移动文件或目录，返回移动的文件数。"""
    dst_dir.mkdir(parents=True, exist_ok=True)
    target = dst_dir / src.name
    moved = 0
    if src.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        for child in list(src.iterdir()):
            moved += move_item_safe(child, target)
        if src.exists() and not any(src.iterdir()):
            src.rmdir()
    else:
        if not target.exists():
            shutil.move(str(src), str(target))
            moved += 1
        else:
            stem, suffix = target.stem, target.suffix
            idx = 1
            while True:
                alt = dst_dir / f"{stem}_dup{idx}{suffix}"
                if not alt.exists():
                    shutil.move(str(src), str(alt))
                    moved += 1
                    break
                idx += 1
    return moved


def _detect_owner_from_dir(folder: Path, protected_lower: set[str], target_map: dict[str, str]) -> str | None:
    """读取未归类目录中的 JSON，根据 user.name 或 reply_to 判断该互动人属于哪个主账号。"""
    for jf in sorted(folder.rglob("*.json")):
        data = _read_json(jf, None)
        if not isinstance(data, dict):
            continue
        user_obj = data.get("user")
        if isinstance(user_obj, dict) and user_obj.get("name"):
            u_low = str(user_obj["name"]).lstrip("@").strip().lower()
            if u_low in protected_lower:
                return target_map.get(u_low, str(user_obj["name"]))
        reply_to = data.get("reply_to")
        if isinstance(reply_to, str) and reply_to.strip():
            r_low = reply_to.lstrip("@").strip().lower()
            if r_low in protected_lower:
                return target_map.get(r_low, reply_to.strip())
    return None


def organize_target_dir(content_root: Path, target_user: str, protected_lower: set[str]) -> int:
    target_clean = resolve_disk_dir_name(content_root, target_user)
    target_lower = target_clean.lower()
    target_dir = content_root / target_clean
    if not target_dir.exists():
        return 0

    comments_root = target_dir / "comments"
    moved_count = 0

    for jf in list(target_dir.glob("*.json")):
        data = _read_json(jf, None)
        if not isinstance(data, dict):
            continue
        author = (
            data.get("author", {}).get("name")
            if isinstance(data.get("author"), dict)
            else None
        )
        if not author:
            continue

        author_clean = sanitize_name(str(author))
        author_lower = author_clean.lower()
        if author_lower == target_lower or author_lower in protected_lower:
            continue

        prefix = jf.stem.rsplit("_", 1)[0] if "_" in jf.stem else jf.stem
        dest_user_dir = comments_root / author_clean
        for related in list(target_dir.glob(f"{prefix}*")):
            if related.is_file():
                moved_count += move_item_safe(related, dest_user_dir)

    return moved_count


def auto_organize(
    content_root: Path = CONTENT_ROOT,
    targets_file: Path = TARGETS_FILE,
    hint_target: str | None = None,
    refresh_manifests: bool = True,
) -> dict:
    content_root.mkdir(parents=True, exist_ok=True)
    targets = load_targets(targets_file, content_root)
    existing_dirs = [
        p.name for p in content_root.iterdir()
        if p.is_dir() and p.name != "comments"
    ]

    if not targets and existing_dirs:
        targets = save_targets(targets_file, existing_dirs, content_root)
    elif targets:
        targets = save_targets(targets_file, targets, content_root)

    protected_lower = {t.lower() for t in targets}
    target_map = {t.lower(): t for t in targets}

    fallback_target = None
    if hint_target:
        resolved_hint = resolve_disk_dir_name(content_root, hint_target)
        if resolved_hint.lower() in protected_lower:
            fallback_target = target_map[resolved_hint.lower()]
    if not fallback_target and targets:
        fallback_target = targets[-1]

    moved_files = 0
    moved_dirs: list[str] = []

    for child in list(content_root.iterdir()):
        if not child.is_dir() or child.name == "comments":
            continue
        if child.name.lower() in protected_lower:
            continue

        owner = _detect_owner_from_dir(child, protected_lower, target_map) or fallback_target
        if owner:
            dest = content_root / owner / "comments" / sanitize_name(child.name)
            moved_files += move_item_safe(child, dest)
            moved_dirs.append(f"{child.name} -> {owner}/comments/{sanitize_name(child.name)}")

    for t in targets:
        moved_files += organize_target_dir(content_root, t, protected_lower)

    refreshed = refresh_all_manifests(content_root, targets) if refresh_manifests else 0

    return {
        "targets": targets,
        "moved_files": moved_files,
        "moved_dirs": moved_dirs,
        "manifests_refreshed": refreshed,
    }


# ---------------------------------------------------------------------------
# 同步锁、日志、去重数据库与抓取流水线
# ---------------------------------------------------------------------------

@contextmanager
def sync_lock(lock_path: Path = SYNC_LOCK_FILE, non_blocking: bool = False):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fp = open(lock_path, "w", encoding="utf-8")
    flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
    try:
        fcntl.flock(fp.fileno(), flags)
    except BlockingIOError:
        fp.close()
        raise RuntimeError("已有同步/抓取任务正在运行中，请稍后再试")
    try:
        yield
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()


def append_log(message: str, log_file: Path = SYNC_LOG_FILE) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {message}\n"
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(line)
    print(line, end="", flush=True)


def is_sync_lock_held(lock_path: Path = SYNC_LOCK_FILE) -> bool:
    if not lock_path.exists():
        return False
    fp = open(lock_path, "r+", encoding="utf-8")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        fp.close()


def load_sync_state(state_file: Path = SYNC_STATE_FILE) -> dict:
    with _STATE_LOCK:
        data = _read_json(state_file, {})
        if not isinstance(data, dict):
            return {}
        # 现场保护：若上次进程异常退出导致 running=True 但锁已释放，自动修正为中断状态以便续传
        if data.get("running") and not is_sync_lock_held(SYNC_LOCK_FILE):
            data["running"] = False
            data["interrupted"] = True
            data["current_target"] = None
            _write_json(state_file, data)
        return data


def save_sync_state(state: dict, state_file: Path = SYNC_STATE_FILE) -> None:
    with _STATE_LOCK:
        _write_json(state_file, state)


def sync_disk_to_archive_db(
    content_root: Path = CONTENT_ROOT,
    archive_db: Path = ARCHIVE_DB_FILE,
) -> int:
    """将磁盘上已存在的媒体文件（含 comments/）补录到 archive.sqlite3，避免重复下载。"""
    if not content_root.exists():
        return 0
    archive_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(archive_db), timeout=30.0)
    added = 0
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS archive (entry TEXT PRIMARY KEY)")
        entries: list[tuple[str]] = []
        for f in content_root.rglob("*"):
            if not f.is_file() or f.suffix.lower() not in MEDIA_EXTS:
                continue
            m = TWEET_MEDIA_RE.search(f.stem)
            if m:
                entries.append((f"twitter{m.group(1)}_0_{m.group(2)}",))
        if entries:
            before = conn.total_changes
            conn.executemany("INSERT OR IGNORE INTO archive (entry) VALUES (?)", entries)
            conn.commit()
            added = conn.total_changes - before
    finally:
        conn.close()
    return added


def _has_existing_archive(user: str | None, content_root: Path = CONTENT_ROOT) -> bool:
    if not user:
        return False
    user_dir = content_root / resolve_disk_dir_name(content_root, user)
    if not user_dir.is_dir():
        return False
    return any(
        f.is_file() and f.name not in (MANIFEST_FILENAME, ".DS_Store")
        for f in user_dir.iterdir()
    )


def run_gallery_dl(
    url: str,
    config_path: Path = CONFIG_FILE,
    extra_args: list[str] | None = None,
    cwd: Path = BASE_DIR,
) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-m", "gallery_dl", "-c", str(config_path)]
    tokens = load_tokens(TOKENS_FILE, config_path)
    if tokens["auth_token"]:
        cmd.extend(["-o", f"extractor.twitter.cookies.auth_token={tokens['auth_token']}"])
    if tokens["ct0"]:
        cmd.extend(["-o", f"extractor.twitter.cookies.ct0={tokens['ct0']}"])
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(url)
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True)


def fetch_target(
    raw_target: str,
    config_path: Path = CONFIG_FILE,
    extra_args: list[str] | None = None,
    record_target: bool = True,
    organize: bool = True,
    incremental: bool = True,
    abort_after: int = 20,
    sync_db: bool = True,
) -> dict:
    if sync_db:
        synced_entries = sync_disk_to_archive_db(CONTENT_ROOT, ARCHIVE_DB_FILE)
        if synced_entries > 0:
            append_log(f"[去重校验] 已将磁盘上 {synced_entries} 个已有媒体补录进 archive.sqlite3")

    url, detected_user = parse_input(raw_target)
    if detected_user and record_target:
        detected_user = save_target(TARGETS_FILE, detected_user, CONTENT_ROOT)
        append_log(f"[历史列表] 已登记主账号: {detected_user}")

    args_to_pass = list(extra_args or [])
    has_abort_flag = any(a in ("-A", "--abort") or a.startswith("--abort=") for a in args_to_pass)
    if incremental and not has_abort_flag and abort_after > 0 and _has_existing_archive(detected_user):
        args_to_pass = ["--abort", str(abort_after), *args_to_pass]
        append_log(f"[增量模式] {detected_user} 已有本地归档，启用 --abort {abort_after} 仅抓取最新内容")

    append_log(f"[开始抓取] {url}")
    proc = run_gallery_dl(url, config_path=config_path, extra_args=args_to_pass)
    if proc.stdout:
        for line in proc.stdout.strip().splitlines()[-10:]:
            append_log(f"  {line}")
    if proc.returncode != 0 and proc.stderr:
        for line in proc.stderr.strip().splitlines()[-10:]:
            append_log(f"  [stderr] {line}")

    org_summary = None
    if organize:
        org_summary = auto_organize(
            CONTENT_ROOT,
            TARGETS_FILE,
            hint_target=detected_user,
            refresh_manifests=True,
        )
        append_log(
            f"[自动整理] 移动文件 {org_summary['moved_files']} 个，"
            f"刷新清单 {org_summary['manifests_refreshed']} 个"
        )
    elif detected_user:
        refresh_user_manifest(CONTENT_ROOT / resolve_disk_dir_name(CONTENT_ROOT, detected_user))

    return {
        "target": detected_user or raw_target,
        "url": url,
        "returncode": proc.returncode,
        "organize": org_summary,
    }


def run_batch_targets(
    targets: list[str],
    config_path: Path = CONFIG_FILE,
    extra_args: list[str] | None = None,
    incremental: bool = True,
    abort_after: int = 20,
    record_target: bool = True,
    mode_label: str = "批量抓取",
    organize: bool = True,
) -> dict:
    clean_targets = [t.strip() for t in targets if t and t.strip()]
    started_at = datetime.now(timezone.utc).isoformat()
    results: list[dict] = []
    completed_users: list[str] = []
    pending_users = list(clean_targets)
    ok_count = 0
    fail_count = 0

    append_log(f"=== 开始{mode_label}（共 {len(clean_targets)} 个目标） ===")
    with sync_lock(SYNC_LOCK_FILE, non_blocking=True):
        synced_entries = sync_disk_to_archive_db(CONTENT_ROOT, ARCHIVE_DB_FILE)
        if synced_entries > 0:
            append_log(f"[去重校验] 预扫描补录 {synced_entries} 条记录到 archive.sqlite3")

        state = {
            "running": True,
            "mode": mode_label,
            "started_at": started_at,
            "total": len(clean_targets),
            "completed": 0,
            "current_target": None,
            "queue": list(clean_targets),
            "completed_users": completed_users,
            "pending_users": pending_users,
            "results": results,
        }
        save_sync_state(state)

        try:
            for idx, t in enumerate(clean_targets, start=1):
                state["current_target"] = t
                save_sync_state(state)
                try:
                    res = fetch_target(
                        t,
                        config_path=config_path,
                        extra_args=extra_args,
                        record_target=record_target,
                        organize=organize,
                        incremental=incremental,
                        abort_after=abort_after,
                        sync_db=False,
                    )
                    ok = res["returncode"] == 0
                    if ok:
                        ok_count += 1
                        completed_users.append(t)
                        if t in pending_users:
                            pending_users.remove(t)
                    else:
                        fail_count += 1
                    results.append({
                        "user": res["target"],
                        "raw_target": t,
                        "returncode": res["returncode"],
                        "ok": ok,
                    })
                except Exception as exc:
                    fail_count += 1
                    append_log(f"[错误] 同步 {t} 失败: {exc}")
                    results.append({
                        "user": t,
                        "raw_target": t,
                        "returncode": -1,
                        "ok": False,
                        "error": str(exc),
                    })

                state["completed"] = idx
                state["completed_users"] = completed_users
                state["pending_users"] = pending_users
                state["results"] = results
                save_sync_state(state)
        except KeyboardInterrupt:
            append_log(f"[中断] 用户中断了{mode_label}，已保留未完成列表 ({len(pending_users)} 个) 以便继续")
            state["running"] = False
            state["interrupted"] = True
            state["current_target"] = None
            state["finished_at"] = datetime.now(timezone.utc).isoformat()
            save_sync_state(state)
            raise

        org_summary = (
            auto_organize(CONTENT_ROOT, TARGETS_FILE, refresh_manifests=True)
            if organize
            else {"moved_files": 0, "manifests_refreshed": refresh_all_manifests(CONTENT_ROOT)}
        )
        append_log(
            f"[{mode_label}整理完成] 移动文件 {org_summary['moved_files']} 个，"
            f"刷新清单 {org_summary['manifests_refreshed']} 个"
        )

        final_state = {
            "running": False,
            "mode": mode_label,
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "total": len(clean_targets),
            "completed": len(clean_targets),
            "ok_count": ok_count,
            "fail_count": fail_count,
            "current_target": None,
            "queue": list(clean_targets),
            "completed_users": completed_users,
            "pending_users": pending_users,
            "results": results,
            "organize": {
                "moved_files": org_summary["moved_files"],
                "manifests_refreshed": org_summary["manifests_refreshed"],
            },
        }
        save_sync_state(final_state)
        append_log(
            f"=== {mode_label}结束: 成功 {ok_count}, 失败 {fail_count}, 待继续 {len(pending_users)} ==="
        )
        return final_state


def sync_all_targets(
    config_path: Path = CONFIG_FILE,
    extra_args: list[str] | None = None,
    incremental: bool = True,
    abort_after: int = 20,
) -> dict:
    targets = load_targets(TARGETS_FILE, CONTENT_ROOT)
    return run_batch_targets(
        targets,
        config_path=config_path,
        extra_args=extra_args,
        incremental=incremental,
        abort_after=abort_after,
        record_target=True,
        mode_label="全量增量同步",
    )


def get_pending_resume_targets() -> list[str]:
    state = load_sync_state()
    pending = state.get("pending_users")
    if isinstance(pending, list) and pending:
        return [str(x) for x in pending if str(x).strip()]
    queue = state.get("queue") or []
    done = {str(x).lower() for x in (state.get("completed_users") or [])}
    return [str(x) for x in queue if str(x).strip() and str(x).lower() not in done]


def resume_previous_sync(
    config_path: Path = CONFIG_FILE,
    extra_args: list[str] | None = None,
    incremental: bool = True,
    abort_after: int = 20,
) -> dict:
    pending = get_pending_resume_targets()
    if not pending:
        raise ValueError("没有待继续的未完成列表")
    return run_batch_targets(
        pending,
        config_path=config_path,
        extra_args=extra_args,
        incremental=incremental,
        abort_after=abort_after,
        record_target=True,
        mode_label="继续上次未完成列表",
    )


def estimate_sync_workload(
    targets: list[str] | None = None,
    incremental: bool = True,
    content_root: Path = CONTENT_ROOT,
) -> dict:
    """预估增量或全量同步的账号数、推文/媒体量与磁盘占用。"""
    target_list = targets if targets is not None else load_targets(TARGETS_FILE, content_root)
    profiles_data = _read_json(BASE_DIR / "profiles.json", {}).get("profiles", {})
    by_name = {
        (v.get("current") or {}).get("name", "").lower(): (v.get("current") or {})
        for v in profiles_data.values()
        if (v.get("current") or {}).get("name")
    }

    existing_accounts = 0
    new_accounts = 0
    local_files = 0
    local_bytes = 0
    est_media_to_fetch = 0
    est_tweets_to_scan = 0

    for t in target_list:
        _, username = parse_input(t)
        uname = (username or t).lstrip("@").strip()
        resolved = resolve_disk_dir_name(content_root, uname)
        user_dir = content_root / resolved
        manifest = _read_json(user_dir / MANIFEST_FILENAME, {})
        present = int(manifest.get("present_files") or 0) if isinstance(manifest, dict) else 0
        if present > 0:
            existing_accounts += 1
            local_files += present
            for f in manifest.get("files", []):
                if f.get("present_on_disk", True):
                    local_bytes += int(f.get("size") or 0)
        else:
            new_accounts += 1

        prof = by_name.get(uname.lower(), {})
        total_statuses = int(prof.get("statuses_count") or 0)
        total_media = int(prof.get("media_count") or 0)

        if incremental and present > 0:
            est_tweets_to_scan += 25
            est_media_to_fetch += 10
        else:
            est_tweets_to_scan += total_statuses if total_statuses > 0 else 100
            est_media_to_fetch += max(0, total_media - (present // 3)) if total_media > 0 else 40

    avg_mb = 1.2
    est_mb = round(est_media_to_fetch * avg_mb, 1)
    return {
        "mode": "增量拉取" if incremental else "全量回溯",
        "total_accounts": len(target_list),
        "existing_accounts": existing_accounts,
        "new_accounts": new_accounts,
        "local_files": local_files,
        "local_mb": round(local_bytes / (1024 * 1024), 1),
        "est_tweets_to_scan": est_tweets_to_scan,
        "est_media_to_fetch": est_media_to_fetch,
        "est_download_mb": est_mb,
    }


def get_targets_summary(
    content_root: Path = CONTENT_ROOT,
    targets_file: Path = TARGETS_FILE,
) -> list[dict]:
    """返回所有已登记主账号及磁盘目录的统计摘要，供勾选同步与管理删除使用。"""
    targets = load_targets(targets_file, content_root)
    target_set = {t.lower() for t in targets}
    disk_dirs = (
        {p.name.lower(): p.name for p in content_root.iterdir() if p.is_dir() and p.name != "comments"}
        if content_root.exists()
        else {}
    )

    all_names: list[str] = list(targets)
    for low, dname in sorted(disk_dirs.items()):
        if low not in target_set:
            all_names.append(dname)

    rows: list[dict] = []
    for name in all_names:
        resolved = resolve_disk_dir_name(content_root, name)
        user_dir = content_root / resolved
        manifest = _read_json(user_dir / MANIFEST_FILENAME, {})
        present = int(manifest.get("present_files") or 0) if isinstance(manifest, dict) else 0
        total_bytes = sum(
            int(f.get("size") or 0)
            for f in (manifest.get("files") or [])
            if isinstance(f, dict) and f.get("present_on_disk", True)
        ) if isinstance(manifest, dict) else 0
        rows.append({
            "username": resolved,
            "in_targets": name.lower() in target_set,
            "has_dir": user_dir.is_dir(),
            "present_files": present,
            "size_mb": round(total_bytes / (1024 * 1024), 1),
            "updated_at": manifest.get("updated_at") if isinstance(manifest, dict) else None,
        })
    return rows


def delete_account_everywhere(
    username: str,
    delete_files: bool = False,
    content_root: Path = CONTENT_ROOT,
    targets_file: Path = TARGETS_FILE,
    archive_db: Path = ARCHIVE_DB_FILE,
) -> dict:
    """从更新列表、断点记忆、关注档案中彻底删除指定账号（可选同时删除本地文件与 sqlite 记忆）。"""
    clean = username.lstrip("@").strip()
    if not clean:
        raise ValueError("用户名不能为空")
    low = clean.lower()

    with sync_lock(SYNC_LOCK_FILE, non_blocking=True):
        # 1. 从 archive_targets.json 移除
        with _TARGETS_LOCK:
            targets = load_targets(targets_file, content_root)
            new_targets = [t for t in targets if t.lower() != low]
            removed_target = len(new_targets) != len(targets)
            if removed_target:
                _write_json(targets_file, new_targets)

        # 2. 从 sync_state.json 队列记忆移除
        with _STATE_LOCK:
            st = load_sync_state(SYNC_STATE_FILE)
            if st:
                for k in ("queue", "completed_users", "pending_users"):
                    if isinstance(st.get(k), list):
                        st[k] = [x for x in st[k] if str(x).lstrip("@").strip().lower() != low]
                save_sync_state(st, SYNC_STATE_FILE)

        # 3. 从 profiles.json 移除
        removed_profiles = 0
        profiles_path = BASE_DIR / "profiles.json"
        with _PROFILES_LOCK:
            pdata = _read_json(profiles_path, {})
            if isinstance(pdata, dict) and isinstance(pdata.get("profiles"), dict):
                to_del = [
                    k for k, v in pdata["profiles"].items()
                    if (v.get("current") or {}).get("name", "").lower() == low
                    or any((h.get("name") or "").lower() == low for h in (v.get("history") or []))
                ]
                for k in to_del:
                    pdata["profiles"].pop(k, None)
                removed_profiles = len(to_del)
                if removed_profiles:
                    _write_json(profiles_path, pdata)

        # 4. 可选：删除本地 ./content/<账号> 目录及 archive.sqlite3 中对应 tweet_id 记录
        deleted_dir = False
        removed_db_rows = 0
        resolved = resolve_disk_dir_name(content_root, clean)
        user_dir = content_root / resolved
        if delete_files and user_dir.is_dir():
            tweet_ids: set[str] = set()
            for f in user_dir.rglob("*"):
                if f.is_file():
                    m = TWEET_ID_RE.search(f.stem)
                    if m:
                        tweet_ids.add(m.group(1))
            shutil.rmtree(user_dir)
            deleted_dir = True

            if tweet_ids and archive_db.exists():
                conn = sqlite3.connect(str(archive_db), timeout=30.0)
                try:
                    before = conn.total_changes
                    for tid in tweet_ids:
                        conn.execute("DELETE FROM archive WHERE entry LIKE ?", (f"twitter{tid}_%",))
                    conn.commit()
                    removed_db_rows = conn.total_changes - before
                finally:
                    conn.close()

        append_log(
            f"[删除账号] {resolved}: 列表移除={removed_target}, 档案移除={removed_profiles}, "
            f"删除目录={deleted_dir}, 清理数据库={removed_db_rows}"
        )
        return {
            "username": resolved,
            "removed_target": removed_target,
            "removed_profiles": removed_profiles,
            "deleted_dir": deleted_dir,
            "removed_db_rows": removed_db_rows,
        }
