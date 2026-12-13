import argparse
import json
import mimetypes
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from archive_core import (
    BASE_DIR,
    CONTENT_ROOT,
    MANIFEST_FILENAME,
    MEDIA_EXTS,
    SYNC_LOCK_FILE,
    SYNC_LOG_FILE,
    TARGETS_FILE,
    TWEET_ID_RE,
    VIDEO_EXTS,
    auto_organize,
    delete_account_everywhere,
    estimate_sync_workload,
    get_pending_resume_targets,
    get_targets_summary,
    get_token_status,
    load_sync_state,
    parse_targets_batch,
    refresh_user_manifest,
    resolve_disk_dir_name,
    resume_previous_sync,
    run_batch_targets,
    save_tokens,
    sync_all_targets,
    sync_lock,
)
from schedule_sync import (
    get_schedule_status,
    install_schedule,
    run_due_smart_sync,
    uninstall_schedule,
    update_schedule_config,
)
from profile_store import (
    fetch_profiles_online,
    import_following_profiles,
    list_profiles_for_api,
    purge_non_following_profiles,
    refresh_all_profiles_online,
    sync_profiles_from_local,
    update_profile_note,
)

WEB_DIR = BASE_DIR / "web"

CHAIN_COLORS = [
    "#1d9bf0",
    "#00ba7c",
    "#f91880",
    "#ff7a00",
    "#7856ff",
    "#ffd400",
    "#00d4ff",
    "#f4212e",
]


def extract_text(raw: dict, fallback_txt: str) -> str:
    for key in ("content", "text", "full_text", "tweet"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return fallback_txt.strip() if fallback_txt.strip() else ""


def extract_author(raw: dict, default_name: str) -> dict:
    author = raw.get("author")
    if isinstance(author, dict):
        handle = author.get("name") or author.get("screen_name") or default_name
        nick = author.get("nick") or handle
        return {"handle": str(handle), "nick": str(nick)}
    if isinstance(author, str) and author:
        return {"handle": author, "nick": author}
    return {"handle": default_name, "nick": default_name}


def to_file_url(rel_posix: str) -> str:
    return "/files/" + "/".join(quote(part) for part in rel_posix.split("/"))


def _collect_files_from_manifest(user_dir: Path) -> tuple[list[Path], list[Path]]:
    """优先从 archive_manifest.json 读取在盘文件；若无则自动扫描并生成清单。"""
    manifest_path = user_dir / MANIFEST_FILENAME
    manifest_data = None
    if manifest_path.exists():
        try:
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest_data = None

    if not manifest_data or not isinstance(manifest_data.get("files"), list):
        manifest_data = refresh_user_manifest(user_dir) or {"files": []}

    all_media: list[Path] = []
    json_files: list[Path] = []
    for item in manifest_data.get("files", []):
        if not item.get("present_on_disk", True):
            continue
        rel = item.get("rel_in_user")
        if not rel:
            continue
        fp = user_dir / rel
        if not fp.is_file():
            continue
        ext = fp.suffix.lower()
        if ext == ".json":
            json_files.append(fp)
        elif ext in MEDIA_EXTS:
            all_media.append(fp)

    all_media.sort(key=lambda p: p.name)
    return all_media, json_files


def build_archive_data(user_dir: Path) -> dict:
    if not user_dir.exists() or not user_dir.is_dir():
        return {"items": [], "thread_replies": {}, "disk_media_count": 0, "disk_json_count": 0}

    content_root = user_dir.parent
    all_media, json_files = _collect_files_from_manifest(user_dir)

    media_by_tweet_id: dict[str, list[Path]] = {}
    media_by_dir_stem: dict[tuple[Path, str], list[Path]] = {}
    for mf in all_media:
        m = TWEET_ID_RE.search(mf.stem)
        if m:
            media_by_tweet_id.setdefault(m.group(1), []).append(mf)
        stem_prefix = mf.stem.rsplit("_", 1)[0] if "_" in mf.stem else mf.stem
        media_by_dir_stem.setdefault((mf.parent, mf.stem), []).append(mf)
        media_by_dir_stem.setdefault((mf.parent, stem_prefix), []).append(mf)

    items = []
    used_media: set[Path] = set()

    for jf in json_files:
        try:
            raw = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            raw = {}

        rel_parts = jf.relative_to(user_dir).parts
        is_comment = len(rel_parts) >= 3 and rel_parts[0] == "comments"
        folder_speaker = rel_parts[1] if is_comment else user_dir.name

        tweet_id = str(raw.get("tweet_id") or raw.get("id") or "")
        if not tweet_id and "_" in jf.stem:
            tail = jf.stem.rsplit("_", 1)[-1]
            if tail.isdigit():
                tweet_id = tail

        parent_id_raw = (
            raw.get("reply_id")
            or raw.get("in_reply_to_status_id")
            or raw.get("reply_to_tweet_id")
        )
        parent_tweet_id = str(parent_id_raw) if parent_id_raw else ""
        reply_to_user = str(raw.get("reply_to") or "")

        txt_file = jf.with_suffix(".txt")
        txt_content = ""
        if txt_file.is_file():
            try:
                txt_content = txt_file.read_text(encoding="utf-8")
            except Exception:
                pass

        matched_files: list[Path] = []
        seen_mf: set[Path] = set()
        if tweet_id and tweet_id in media_by_tweet_id:
            for mf in media_by_tweet_id[tweet_id]:
                rp = mf.resolve()
                if rp not in seen_mf:
                    seen_mf.add(rp)
                    matched_files.append(mf)
        for mf in media_by_dir_stem.get((jf.parent, jf.stem), []):
            rp = mf.resolve()
            if rp not in seen_mf:
                seen_mf.add(rp)
                matched_files.append(mf)

        media_list = []
        for mf in matched_files:
            used_media.add(mf.resolve())
            rel_posix = mf.relative_to(content_root).as_posix()
            media_list.append({
                "url": to_file_url(rel_posix),
                "is_video": mf.suffix.lower() in VIDEO_EXTS,
                "name": mf.name,
                "rel": rel_posix,
            })

        author_info = extract_author(raw, folder_speaker)
        items.append({
            "id": tweet_id or jf.stem,
            "tweet_id": tweet_id,
            "handle": author_info["handle"],
            "nick": author_info["nick"],
            "folder_speaker": folder_speaker,
            "is_comment": is_comment,
            "is_reply": bool(parent_tweet_id or reply_to_user or is_comment),
            "parent_tweet_id": parent_tweet_id,
            "reply_to_user": reply_to_user,
            "date": str(raw.get("date") or jf.name[:19].replace("_", " ")),
            "sort_key": jf.name,
            "content": extract_text(raw, txt_content),
            "media": media_list,
            "rel_file": jf.relative_to(content_root).as_posix(),
            "favorite_count": raw.get("favorite_count"),
            "retweet_count": raw.get("retweet_count"),
            "reply_count": raw.get("reply_count"),
            "view_count": raw.get("view_count"),
        })

    for mf in sorted(all_media, key=lambda p: p.name, reverse=True):
        if mf.resolve() in used_media:
            continue
        rel_parts = mf.relative_to(user_dir).parts
        is_comment = len(rel_parts) >= 3 and rel_parts[0] == "comments"
        folder_speaker = rel_parts[1] if is_comment else user_dir.name
        rel_posix = mf.relative_to(content_root).as_posix()
        items.append({
            "id": f"media_{rel_posix}",
            "tweet_id": "",
            "handle": folder_speaker,
            "nick": folder_speaker,
            "folder_speaker": folder_speaker,
            "is_comment": is_comment,
            "is_reply": False,
            "parent_tweet_id": "",
            "reply_to_user": "",
            "date": mf.name[:19].replace("_", " "),
            "sort_key": mf.name,
            "content": "",
            "media": [{
                "url": to_file_url(rel_posix),
                "is_video": mf.suffix.lower() in VIDEO_EXTS,
                "name": mf.name,
                "rel": rel_posix,
            }],
            "rel_file": rel_posix,
            "favorite_count": None,
            "retweet_count": None,
            "reply_count": None,
            "view_count": None,
        })

    items.sort(key=lambda x: x["sort_key"], reverse=True)

    by_tweet_id = {it["tweet_id"]: it for it in items if it["tweet_id"]}
    children_map: dict[str, list[dict]] = {}
    for it in items:
        pid = it["parent_tweet_id"]
        if pid and pid != it["tweet_id"]:
            children_map.setdefault(pid, []).append(it)
    for pid in children_map:
        children_map[pid].sort(key=lambda x: x["sort_key"])

    thread_replies = {}

    def walk_chain(node: dict, chain_id: int, color: str, step: int, parent_handle: str, out_list: list, visited: set[str]):
        tid = node.get("tweet_id") or node.get("id")
        if tid in visited:
            return
        visited.add(tid)
        entry = dict(node)
        entry["chain_id"] = chain_id
        entry["chain_color"] = color
        entry["chain_step"] = step
        entry["reply_target_handle"] = parent_handle
        out_list.append(entry)

        for idx, kid in enumerate(children_map.get(node["tweet_id"], []) if node["tweet_id"] else []):
            if idx == 0:
                walk_chain(kid, chain_id, color, step + 1, node["handle"], out_list, visited)
            else:
                sub_id = chain_id * 100 + idx
                walk_chain(kid, sub_id, CHAIN_COLORS[sub_id % len(CHAIN_COLORS)], 1, node["handle"], out_list, visited)

    for root in items:
        rid = root["tweet_id"]
        if not rid or (root["parent_tweet_id"] and root["parent_tweet_id"] in by_tweet_id):
            continue
        direct_kids = children_map.get(rid, [])
        if not direct_kids:
            continue
        flat_list: list[dict] = []
        visited = {rid}
        for c_idx, first_reply in enumerate(direct_kids, start=1):
            walk_chain(first_reply, c_idx, CHAIN_COLORS[(c_idx - 1) % len(CHAIN_COLORS)], 1, root["handle"], flat_list, visited)
        flat_list.sort(key=lambda x: (x["chain_id"], x["chain_step"], x["sort_key"]))
        thread_replies[rid] = flat_list

    return {
        "items": items,
        "thread_replies": thread_replies,
        "disk_media_count": len(all_media),
        "disk_json_count": len(json_files),
    }


class TaskManager:
    """管理 Web 端触发的后台抓取/批量/续传任务状态。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.running = False
        self.task_name = ""
        self.last_result: dict | None = None
        self.last_error: str | None = None

    def _spawn(self, label: str, fn) -> tuple[bool, str]:
        with self._lock:
            if self.running:
                return False, f"已有任务运行中: {self.task_name}"
            self.running = True
            self.task_name = label
            self.last_error = None

        def _runner():
            try:
                res = fn()
                with self._lock:
                    self.last_result = res
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
            finally:
                with self._lock:
                    self.running = False

        threading.Thread(target=_runner, daemon=True).start()
        return True, f"已开始后台{label}"

    def start_fetch(self, raw_target: str, incremental: bool = True) -> tuple[bool, str]:
        targets = parse_targets_batch(raw_target)
        if not targets:
            return False, "请输入至少一个用户名或链接"
        label = f"抓取 {targets[0]}" if len(targets) == 1 else f"批量抓取 ({len(targets)} 个)"
        return self._spawn(label, lambda: run_batch_targets(targets, incremental=incremental, mode_label=label))

    def start_sync_all(self, incremental: bool = True) -> tuple[bool, str]:
        return self._spawn("全量增量同步", lambda: sync_all_targets(incremental=incremental))

    def start_resume(self, incremental: bool = True) -> tuple[bool, str]:
        pending = get_pending_resume_targets()
        if not pending:
            return False, "没有待继续的未完成列表"
        return self._spawn(f"继续上次 ({len(pending)} 个)", lambda: resume_previous_sync(incremental=incremental))

    def start_profile_fetch(self, raw_target: str) -> tuple[bool, str]:
        targets = parse_targets_batch(raw_target)
        if not targets:
            return False, "请输入至少一个用户名"
        label = f"获取名片 ({len(targets)} 个)"
        return self._spawn(label, lambda: fetch_profiles_online(targets))

    def start_following_import(self, account: str) -> tuple[bool, str]:
        clean = account.strip()
        if not clean:
            return False, "请输入要导入关注列表的 X 账号"
        return self._spawn(f"导入 {clean} 关注列表", lambda: import_following_profiles(clean))

    def start_refresh_all_profiles(self, only_following: bool = True) -> tuple[bool, str]:
        label = "刷新已关注资料" if only_following else "刷新全部档案资料"
        return self._spawn(label, lambda: refresh_all_profiles_online(only_following=only_following))

    def start_due_smart_sync(self, force_all: bool = False) -> tuple[bool, str]:
        label = "执行全部定时列表" if force_all else "执行到期智能同步"
        return self._spawn(label, lambda: run_due_smart_sync(force_all=force_all))

    def status(self) -> dict:
        logs = []
        if SYNC_LOG_FILE.exists():
            try:
                logs = SYNC_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
            except Exception:
                pass
        with self._lock:
            return {
                "running": self.running,
                "task_name": self.task_name,
                "last_result": self.last_result,
                "last_error": self.last_error,
                "sync_state": load_sync_state(),
                "pending_resume": get_pending_resume_targets(),
                "recent_logs": logs,
            }


def _parse_range_header(range_header: str, file_size: int) -> tuple[int, int] | None:
    if not range_header or not range_header.startswith("bytes="):
        return None
    spec = range_header[len("bytes="):].split(",")[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if not start_s:
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start, end = max(0, file_size - suffix), file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else file_size - 1
        if start < 0 or start >= file_size or end < start:
            return None
        return start, min(end, file_size - 1)
    except ValueError:
        return None


def make_handler(content_root: Path, task_mgr: TaskManager):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                self._handle_get()
            except (BrokenPipeError, ConnectionResetError):
                return

        def do_POST(self):
            try:
                self._handle_post()
            except (BrokenPipeError, ConnectionResetError):
                return

        def _handle_get(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/":
                self._serve_file_direct(WEB_DIR / "index.html", "text/html; charset=utf-8")
                return

            if path == "/profiles":
                self._serve_file_direct(WEB_DIR / "profiles.html", "text/html; charset=utf-8")
                return

            if path == "/manage":
                self._serve_file_direct(WEB_DIR / "manage.html", "text/html; charset=utf-8")
                return

            if path.startswith("/static/"):
                rel = path[len("/static/"):]
                target = (WEB_DIR / rel).resolve()
                if WEB_DIR.resolve() not in target.parents or not target.is_file():
                    self.send_error(404)
                    return
                ctype, _ = mimetypes.guess_type(str(target))
                if target.suffix == ".js":
                    ctype = "application/javascript; charset=utf-8"
                elif target.suffix == ".css":
                    ctype = "text/css; charset=utf-8"
                self._serve_file_direct(target, ctype or "application/octet-stream")
                return

            if path == "/api/users":
                users = sorted([p.name for p in content_root.iterdir() if p.is_dir() and p.name != "comments"])
                self._send_json(users)
                return

            if path == "/api/data":
                user = qs.get("user", [""])[0]
                resolved = resolve_disk_dir_name(content_root, user)
                self._send_json(build_archive_data(content_root / resolved))
                return

            if path == "/api/sync-status":
                self._send_json(task_mgr.status())
                return

            if path == "/api/schedule":
                self._send_json(get_schedule_status())
                return

            if path == "/api/tokens":
                self._send_json(get_token_status())
                return

            if path == "/api/profiles":
                self._send_json(list_profiles_for_api(content_root))
                return

            if path == "/api/targets":
                self._send_json(get_targets_summary(content_root))
                return

            if path.startswith("/files/"):
                rel = unquote(path[len("/files/"):])
                target = (content_root / rel).resolve()
                if content_root.resolve() not in target.parents or not target.is_file():
                    self.send_error(404)
                    return
                self._serve_media_with_range(target)
                return

            self.send_error(404)

        def _handle_post(self):
            path = urlparse(self.path).path
            body = self._read_json_body()

            if path == "/api/fetch":
                target = str(body.get("target") or "").strip()
                if not target:
                    self._send_json({"error": "缺少 target 参数"}, status=400)
                    return
                ok, msg = task_mgr.start_fetch(target, incremental=not bool(body.get("full", False)))
                self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
                return

            if path == "/api/resume":
                ok, msg = task_mgr.start_resume(incremental=not bool(body.get("full", False)))
                self._send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if path == "/api/sync-all":
                ok, msg = task_mgr.start_sync_all(incremental=not bool(body.get("full", False)))
                self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
                return

            if path == "/api/organize":
                try:
                    with sync_lock(SYNC_LOCK_FILE, non_blocking=True):
                        self._send_json(auto_organize(content_root, TARGETS_FILE, refresh_manifests=True))
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, status=409)
                return

            if path == "/api/estimate":
                raw_target = str(body.get("target") or "").strip()
                targets = parse_targets_batch(raw_target) if raw_target else None
                incremental = not bool(body.get("full", False))
                self._send_json(estimate_sync_workload(targets=targets, incremental=incremental, content_root=content_root))
                return

            if path == "/api/tokens":
                auth = str(body.get("auth_token") or "").strip()
                ct0 = str(body.get("ct0") or "").strip()
                if not auth or not ct0:
                    self._send_json({"error": "auth_token 和 ct0 不能为空"}, status=400)
                    return
                self._send_json(save_tokens(auth, ct0))
                return

            if path == "/api/profiles/sync-local":
                self._send_json(sync_profiles_from_local(content_root))
                return

            if path == "/api/profiles/purge-non-following":
                self._send_json(purge_non_following_profiles())
                return

            if path == "/api/targets/delete":
                username = str(body.get("username") or "").strip()
                delete_files = bool(body.get("delete_files", False))
                try:
                    self._send_json(delete_account_everywhere(username, delete_files=delete_files, content_root=content_root))
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, status=409)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/profiles/fetch":
                target = str(body.get("target") or "").strip()
                ok, msg = task_mgr.start_profile_fetch(target)
                self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
                return

            if path == "/api/profiles/following":
                account = str(body.get("account") or "").strip()
                ok, msg = task_mgr.start_following_import(account)
                self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
                return

            if path == "/api/profiles/refresh-all":
                only_following = bool(body.get("only_following", True))
                ok, msg = task_mgr.start_refresh_all_profiles(only_following=only_following)
                self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
                return

            if path == "/api/profiles/note":
                key = str(body.get("key") or "").strip()
                note = str(body.get("note") or "")
                raw_tags = body.get("tags") or []
                if isinstance(raw_tags, str):
                    tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
                elif isinstance(raw_tags, list):
                    tags = [str(t).strip() for t in raw_tags if str(t).strip()]
                else:
                    tags = []
                try:
                    self._send_json(update_profile_note(key, note, tags))
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                return

            if path == "/api/schedule":
                action = body.get("action")
                try:
                    if action == "save_config":
                        update_schedule_config(
                            mode=body.get("mode"),
                            custom_interval_hours=float(body["interval_hours"]) if body.get("interval_hours") else None,
                            daily_time=body.get("daily_time"),
                            enabled_targets=body.get("enabled_targets"),
                            user_overrides=body.get("user_overrides"),
                            max_workers=int(body["max_workers"]) if body.get("max_workers") else None,
                        )
                        self._send_json(get_schedule_status())
                    elif action == "install":
                        st = install_schedule(
                            mode=str(body.get("mode") or "smart"),
                            interval_hours=float(body.get("interval_hours", 6.0)),
                            daily_time=body.get("daily_time"),
                            enabled_targets=body.get("enabled_targets"),
                        )
                        self._send_json(st)
                    elif action == "uninstall":
                        self._send_json(uninstall_schedule())
                    elif action == "run_due":
                        ok, msg = task_mgr.start_due_smart_sync(force_all=bool(body.get("force_all", False)))
                        self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
                    else:
                        self._send_json({"error": "未知 action"}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            self.send_error(404)

        def _serve_file_direct(self, target: Path, content_type: str):
            if not target.is_file():
                self.send_error(404)
                return
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _serve_media_with_range(self, target: Path):
            ctype, _ = mimetypes.guess_type(str(target))
            file_size = target.stat().st_size
            range_hdr = self.headers.get("Range")
            byte_range = _parse_range_header(range_hdr, file_size) if range_hdr else None

            if range_hdr and byte_range is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return

            if byte_range:
                start, end = byte_range
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", ctype or "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                self._stream_file(target, start, length)
            else:
                self.send_response(200)
                self.send_header("Content-Type", ctype or "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(file_size))
                self.end_headers()
                self._stream_file(target, 0, file_size)

        def _stream_file(self, path: Path, start: int, length: int):
            chunk_size = 64 * 1024
            remaining = length
            with open(path, "rb") as f:
                f.seek(start)
                while remaining > 0:
                    data = f.read(min(chunk_size, remaining))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _send_json(self, payload, status: int = 200):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            return

    return Handler


def main():
    parser = argparse.ArgumentParser(description="本地推文/回复/媒体展示与同步服务")
    parser.add_argument("--content-dir", default=str(CONTENT_ROOT))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    root = Path(args.content_dir)
    root.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(root, TaskManager()))
    print(f"启动成功，浏览器访问: http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
