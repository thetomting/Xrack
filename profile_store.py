import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from archive_core import (
    BASE_DIR,
    CONFIG_FILE,
    CONTENT_ROOT,
    NON_USER_SEGMENTS,
    SYNC_LOCK_FILE,
    TOKENS_FILE,
    _PROFILES_LOCK,
    _read_json,
    _write_json,
    append_log,
    load_tokens,
    parse_input,
    save_sync_state,
    sync_lock,
)

PROFILES_FILE = BASE_DIR / "profiles.json"
DEFAULT_FOLLOWING_ACCOUNT = ""

HANDLE_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9_]{1,15})")
URL_RE = re.compile(r"https?://[^\s<>\"'{}|\\^`\[\]]+")
TRACKED_DIFF_FIELDS = (
    "name",
    "nick",
    "description",
    "location",
    "url",
    "profile_image",
    "profile_banner",
    "verified",
    "protected",
)


def _extract_links(description: str, url_field: str, self_handle: str) -> tuple[list[str], list[str]]:
    text = f"{description or ''}\n{url_field or ''}"
    self_low = (self_handle or "").lower()

    handles: list[str] = []
    seen_h: set[str] = set()
    urls: list[str] = []
    seen_u: set[str] = set()

    for m in HANDLE_RE.finditer(text):
        h = m.group(1)
        low = h.lower()
        if low != self_low and low not in seen_h:
            seen_h.add(low)
            handles.append(h)

    for m in URL_RE.finditer(text):
        u = m.group(0).rstrip(".,;:!?)")
        if u not in seen_u:
            seen_u.add(u)
            urls.append(u)
        parsed = urlparse(u)
        if "x.com" in parsed.netloc.lower() or "twitter.com" in parsed.netloc.lower():
            parts = [p for p in parsed.path.split("/") if p]
            if parts and parts[0].lower() not in NON_USER_SEGMENTS:
                cand = parts[0].lstrip("@")
                if re.match(r"^[A-Za-z0-9_]{1,15}$", cand):
                    low = cand.lower()
                    if low != self_low and low not in seen_h:
                        seen_h.add(low)
                        handles.append(cand)

    return handles, urls


def _normalize_user_snapshot(raw: dict) -> dict:
    # 兼容两种结构：
    # 1. gallery-dl _transform_user() 扁平结构（name, nick, description, profile_image...）
    # 2. X GraphQL User 嵌套结构（core.screen_name, profile_bio.description, avatar.image_url, rest_id...）
    core = raw.get("core") if isinstance(raw.get("core"), dict) else {}
    bio_obj = raw.get("profile_bio") if isinstance(raw.get("profile_bio"), dict) else {}
    avatar_obj = raw.get("avatar") if isinstance(raw.get("avatar"), dict) else {}
    banner_obj = raw.get("banner") if isinstance(raw.get("banner"), dict) else {}
    rel_counts = raw.get("relationship_counts") if isinstance(raw.get("relationship_counts"), dict) else {}
    tweet_counts = raw.get("tweet_counts") if isinstance(raw.get("tweet_counts"), dict) else {}
    verif_obj = raw.get("verification") if isinstance(raw.get("verification"), dict) else {}
    priv_obj = raw.get("privacy") if isinstance(raw.get("privacy"), dict) else {}
    loc_raw = raw.get("location")
    if isinstance(loc_raw, dict):
        location = str(loc_raw.get("location") or "").strip()
    else:
        location = str(loc_raw or "").strip()

    name = str(
        core.get("screen_name")
        or raw.get("screen_name")
        or raw.get("name")
        or ""
    ).lstrip("@").strip()
    nick = str(core.get("name") or raw.get("nick") or name).strip()
    desc = str(bio_obj.get("description") or raw.get("description") or "").strip()

    # 优先提取 profile_bio.entities.url.urls 中的 expanded_url（还原 t.co 短链）
    url_field = ""
    url_entities = (
        bio_obj.get("entities", {}).get("url", {}).get("urls")
        if isinstance(bio_obj.get("entities"), dict)
        else None
    )
    if isinstance(url_entities, list) and url_entities and isinstance(url_entities[0], dict):
        url_field = str(url_entities[0].get("expanded_url") or url_entities[0].get("url") or "").strip()
    if not url_field:
        website_obj = raw.get("website") if isinstance(raw.get("website"), dict) else {}
        url_field = str(website_obj.get("url") or raw.get("url") or "").strip()

    linked_handles, linked_urls = _extract_links(desc, url_field, name)

    raw_id = raw.get("rest_id") or raw.get("id") or ""
    user_id = str(raw_id).strip() if str(raw_id).isdigit() else ""

    profile_img = str(
        avatar_obj.get("image_url")
        or raw.get("profile_image")
        or raw.get("profile_image_url_https")
        or ""
    ).strip()
    profile_banner = str(
        banner_obj.get("image_url")
        or raw.get("profile_banner")
        or raw.get("profile_banner_url")
        or ""
    ).strip()

    return {
        "user_id": user_id,
        "name": name,
        "nick": nick,
        "description": desc,
        "location": location,
        "url": url_field,
        "homepage_url": f"https://x.com/{name}" if name else "",
        "profile_image": profile_img,
        "profile_banner": profile_banner,
        "followers_count": rel_counts.get("followers", raw.get("followers_count")),
        "following_count": rel_counts.get("following", raw.get("following_count")),
        "statuses_count": tweet_counts.get("tweets", raw.get("statuses_count")),
        "media_count": tweet_counts.get("media_tweets", raw.get("media_count")),
        "verified": bool(verif_obj.get("verified", raw.get("verified", raw.get("is_blue_verified", False)))),
        "protected": bool(priv_obj.get("protected", raw.get("protected", False))),
        "created_at": str(core.get("created_at") or raw.get("date") or raw.get("created_at") or "").strip(),
        "linked_handles": linked_handles,
        "linked_urls": linked_urls,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }


def load_profiles_store(path: Path = PROFILES_FILE) -> dict:
    with _PROFILES_LOCK:
        data = _read_json(path, {})
        if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
            return {"updated_at": None, "owner_account": DEFAULT_FOLLOWING_ACCOUNT, "profiles": {}}
        if not data.get("owner_account"):
            data["owner_account"] = DEFAULT_FOLLOWING_ACCOUNT
        return data


def save_profiles_store(store: dict, path: Path = PROFILES_FILE) -> None:
    with _PROFILES_LOCK:
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        _write_json(path, store)


def upsert_profile(
    store: dict,
    raw_user: dict,
    is_following: bool | None = None,
) -> tuple[str, bool]:
    """更新或新增账号档案；核心字段变化时把旧版本归入 history，只增不删。"""
    snap = _normalize_user_snapshot(raw_user)
    if not snap["name"] and not snap["user_id"]:
        return "", False

    profiles: dict = store.setdefault("profiles", {})
    key = f"id:{snap['user_id']}" if snap["user_id"] else f"handle:{snap['name'].lower()}"

    # 若之前按 handle 存储、现在拿到了 user_id，自动合并迁移到 id:<user_id>
    if snap["user_id"] and key not in profiles and snap["name"]:
        old_key = f"handle:{snap['name'].lower()}"
        if old_key in profiles:
            profiles[key] = profiles.pop(old_key)
            profiles[key]["key"] = key

    # 若按 handle 查找已有记录且同 user_id
    if key not in profiles and snap["name"]:
        for k, entry in profiles.items():
            cur = entry.get("current", {})
            if cur.get("name", "").lower() == snap["name"].lower() and not cur.get("user_id"):
                key = k
                break

    now_entry = profiles.get(key)
    changed = False

    if now_entry is None:
        profiles[key] = {
            "key": key,
            "user_id": snap["user_id"],
            "note": "",
            "tags": [],
            "is_following": bool(is_following) if is_following is not None else False,
            "current": snap,
            "history": [],
        }
        return key, True

    if is_following is not None:
        now_entry["is_following"] = bool(is_following)
    if snap["user_id"] and not now_entry.get("user_id"):
        now_entry["user_id"] = snap["user_id"]

    old_cur = now_entry.get("current") or {}
    diff = any(old_cur.get(f) != snap.get(f) for f in TRACKED_DIFF_FIELDS)
    if diff:
        history: list = now_entry.setdefault("history", [])
        hist_snap = {k: old_cur.get(k) for k in (*TRACKED_DIFF_FIELDS, "recorded_at", "followers_count", "following_count")}
        history.insert(0, hist_snap)
        changed = True

    # 保留最新数据（即使仅粉丝数变化也更新 current）
    now_entry["current"] = snap
    return key, changed


def update_profile_note(key: str, note: str, tags: list[str], path: Path = PROFILES_FILE) -> dict:
    with _PROFILES_LOCK:
        store = load_profiles_store(path)
        entry = store["profiles"].get(key)
        if not entry:
            raise KeyError(f"未找到账号档案: {key}")
        entry["note"] = note.strip()
        entry["tags"] = [t.strip() for t in tags if t and t.strip()]
        save_profiles_store(store, path)
        return entry


def sync_profiles_from_local(
    content_root: Path = CONTENT_ROOT,
    profiles_file: Path = PROFILES_FILE,
) -> dict:
    """从本地 ./content 已有 JSON 中回溯提取所有账号与互动人基础档案。"""
    store = load_profiles_store(profiles_file)
    scanned = 0
    changed_count = 0

    if content_root.exists():
        for jf in content_root.rglob("*.json"):
            if jf.name == "archive_manifest.json":
                continue
            data = _read_json(jf, None)
            if not isinstance(data, dict):
                continue
            scanned += 1
            for field in ("user", "author"):
                u = data.get(field)
                if isinstance(u, dict) and (u.get("name") or u.get("id")):
                    _, ch = upsert_profile(store, u)
                    if ch:
                        changed_count += 1

    save_profiles_store(store, profiles_file)
    return {
        "scanned_json": scanned,
        "total_profiles": len(store["profiles"]),
        "changed": changed_count,
    }


def _run_gallery_dl_dump_json(url: str, config_path: Path = CONFIG_FILE) -> list:
    cmd = [sys.executable, "-m", "gallery_dl", "-c", str(config_path), "-j"]
    tokens = load_tokens(TOKENS_FILE, config_path)
    if tokens["auth_token"]:
        cmd.extend(["-o", f"extractor.twitter.cookies.auth_token={tokens['auth_token']}"])
    if tokens["ct0"]:
        cmd.extend(["-o", f"extractor.twitter.cookies.ct0={tokens['ct0']}"])
    cmd.append(url)
    proc = subprocess.run(cmd, cwd=str(BASE_DIR), capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"gallery-dl 获取档案失败 ({proc.returncode}): {err[-300:]}")
    try:
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else []
    except Exception as exc:
        raise RuntimeError(f"解析 gallery-dl JSON 输出失败: {exc}") from exc


def _extract_users_from_dump(items: list) -> list[dict]:
    users: list[dict] = []
    for entry in items:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        # Message.Directory: [1, user_dict] or Message.Queue: [6, url, user_dict]
        candidate = entry[-1]
        if not isinstance(candidate, dict):
            continue
        core = candidate.get("core") if isinstance(candidate.get("core"), dict) else {}
        if core.get("screen_name") or candidate.get("name") or candidate.get("rest_id") or candidate.get("id"):
            users.append(candidate)
    return users


def fetch_profiles_online(
    raw_targets: list[str],
    config_path: Path = CONFIG_FILE,
    profiles_file: Path = PROFILES_FILE,
) -> dict:
    """轻量获取指定账号的个人主页资料（不下载推文与媒体）。"""
    store = load_profiles_store(profiles_file)
    updated = 0
    changed = 0
    errors: list[dict] = []

    for raw in raw_targets:
        try:
            _, username = parse_input(raw)
            if not username:
                raise ValueError(f"无法识别用户名: {raw}")
            info_url = f"https://x.com/{username}/info"
            append_log(f"[名片抓取] {info_url}")
            items = _run_gallery_dl_dump_json(info_url, config_path=config_path)
            users = _extract_users_from_dump(items)
            for u in users:
                _, ch = upsert_profile(store, u)
                updated += 1
                if ch:
                    changed += 1
        except Exception as exc:
            append_log(f"[名片失败] {raw}: {exc}")
            errors.append({"target": raw, "error": str(exc)})

    save_profiles_store(store, profiles_file)
    return {
        "updated": updated,
        "changed": changed,
        "total_profiles": len(store["profiles"]),
        "errors": errors,
    }


def refresh_all_profiles_online(
    only_following: bool = True,
    max_workers: int = 4,
    config_path: Path = CONFIG_FILE,
    profiles_file: Path = PROFILES_FILE,
) -> dict:
    """多线程并发刷新已保存档案的线上最新主页资料（不下载推文与媒体），自动留存变更历史与现场保护。"""
    store = load_profiles_store(profiles_file)
    targets: list[str] = [
        (entry.get("current") or {}).get("name")
        for entry in store["profiles"].values()
        if (not only_following or entry.get("is_following")) and (entry.get("current") or {}).get("name")
    ]

    started_at = datetime.now(timezone.utc).isoformat()
    updated = 0
    changed = 0
    errors: list[dict] = []

    append_log(f"=== 开始多线程刷新档案资料（共 {len(targets)} 个账号，并发 {max_workers}） ===")
    with sync_lock(SYNC_LOCK_FILE, non_blocking=True):
        state = {
            "running": True,
            "mode": "刷新档案资料",
            "started_at": started_at,
            "total": len(targets),
            "completed": 0,
            "current_target": None,
        }
        save_sync_state(state)

        def _fetch_one(uname: str) -> tuple[str, list[dict]]:
            items = _run_gallery_dl_dump_json(f"https://x.com/{uname}/info", config_path=config_path)
            return uname, _extract_users_from_dump(items)

        try:
            with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
                futures = {pool.submit(_fetch_one, uname): uname for uname in targets}
                for idx, fut in enumerate(as_completed(futures), start=1):
                    uname = futures[fut]
                    try:
                        _, users = fut.result()
                        with _PROFILES_LOCK:
                            for u in users:
                                _, ch = upsert_profile(store, u)
                                updated += 1
                                if ch:
                                    changed += 1
                    except Exception as exc:
                        append_log(f"[名片失败] {uname}: {exc}")
                        errors.append({"target": uname, "error": str(exc)})

                    state["completed"] = idx
                    state["current_target"] = uname
                    if idx % 20 == 0:
                        save_profiles_store(store, profiles_file)
                    save_sync_state(state)
        finally:
            save_profiles_store(store, profiles_file)
            final_state = {
                "running": False,
                "mode": "刷新档案资料",
                "started_at": started_at,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "total": len(targets),
                "completed": updated + len(errors),
                "ok_count": updated,
                "fail_count": len(errors),
                "current_target": None,
            }
            save_sync_state(final_state)

        append_log(f"=== 档案刷新完成: 更新 {updated}, 历史变更 {changed}, 失败 {len(errors)} ===")
        return {
            "updated": updated,
            "changed": changed,
            "errors": errors,
            "total_profiles": len(store["profiles"]),
        }


def import_following_from_json_file(
    json_path: Path,
    owner_account: str = "",
    profiles_file: Path = PROFILES_FILE,
) -> dict:
    """从本地 gallery-dl -j 导出的 following JSON 文件直接导入关注档案。"""
    raw_text = json_path.read_text(encoding="utf-8").strip()
    try:
        items = json.loads(raw_text)
    except json.JSONDecodeError:
        items = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    users = _extract_users_from_dump(items if isinstance(items, list) else [])
    if owner_account:
        owner_clean = owner_account.lstrip("@").strip()
        users = [
            u for u in users
            if _normalize_user_snapshot(u)["name"].lower() != owner_clean.lower()
        ]
    imported = 0
    changed = 0
    with _PROFILES_LOCK:
        store = load_profiles_store(profiles_file)
        if owner_account:
            store["owner_account"] = owner_account.lstrip("@").strip()
        seen_keys: set[str] = set()
        for u in users:
            k, ch = upsert_profile(store, u, is_following=True)
            if k:
                seen_keys.add(k)
                imported += 1
            if ch:
                changed += 1
        if seen_keys:
            for k, entry in store["profiles"].items():
                if k not in seen_keys and entry.get("is_following"):
                    entry["is_following"] = False
        save_profiles_store(store, profiles_file)
        total_profiles = len(store["profiles"])
    return {
        "account": owner_account,
        "imported": imported,
        "changed": changed,
        "total_profiles": total_profiles,
    }


def import_following_profiles(
    my_account: str = DEFAULT_FOLLOWING_ACCOUNT,
    config_path: Path = CONFIG_FILE,
    profiles_file: Path = PROFILES_FILE,
) -> dict:
    """导入指定账号的关注列表（https://x.com/<USER>/following），带锁与现场保护。"""
    target_input = (my_account or load_profiles_store(profiles_file).get("owner_account") or "").strip()
    if not target_input:
        raise ValueError("请提供要导入关注列表的 X 用户名或链接")
    _, username = parse_input(target_input)
    if not username:
        raise ValueError(f"无法识别账号名: {target_input}")

    following_url = f"https://x.com/{username}/following"
    started_at = datetime.now(timezone.utc).isoformat()
    append_log(f"[导入关注列表] {following_url}")

    with sync_lock(SYNC_LOCK_FILE, non_blocking=True):
        save_sync_state({
            "running": True,
            "mode": f"导入关注列表 @{username}",
            "started_at": started_at,
            "total": 1,
            "completed": 0,
            "current_target": following_url,
        })
        imported = 0
        changed = 0
        try:
            items = _run_gallery_dl_dump_json(following_url, config_path=config_path)
            users = _extract_users_from_dump(items)
            with _PROFILES_LOCK:
                store = load_profiles_store(profiles_file)
                store["owner_account"] = username
                seen_keys: set[str] = set()
                for u in users:
                    k, ch = upsert_profile(store, u, is_following=True)
                    if k:
                        seen_keys.add(k)
                    imported += 1
                    if ch:
                        changed += 1
                # 将本次未出现在 /following 列表中的旧关注标记为已取消关注
                if seen_keys:
                    for k, entry in store["profiles"].items():
                        if k not in seen_keys and entry.get("is_following"):
                            entry["is_following"] = False
                save_profiles_store(store, profiles_file)
                total_profiles = len(store["profiles"])
        finally:
            save_sync_state({
                "running": False,
                "mode": f"导入关注列表 @{username}",
                "started_at": started_at,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "total": 1,
                "completed": 1 if imported > 0 else 0,
                "ok_count": imported,
                "fail_count": 0 if imported > 0 else 1,
                "current_target": None,
            })

    append_log(f"[关注导入完成] 获取 {imported} 个账号，资料变更 {changed} 个，档案总数 {total_profiles}")
    return {
        "account": username,
        "following_url": following_url,
        "imported": imported,
        "changed": changed,
        "total_profiles": total_profiles,
    }


def purge_non_following_profiles(profiles_file: Path = PROFILES_FILE) -> dict:
    """清理非关注列表来源的账号（如评论区路人），仅保留通过 /following 导入的关注对象。"""
    with _PROFILES_LOCK:
        store = load_profiles_store(profiles_file)
        before = len(store["profiles"])
        store["profiles"] = {
            k: v for k, v in store["profiles"].items()
            if v.get("is_following")
        }
        after = len(store["profiles"])
        save_profiles_store(store, profiles_file)
        return {"before": before, "after": after, "removed": before - after}


def list_profiles_for_api(
    content_root: Path = CONTENT_ROOT,
    profiles_file: Path = PROFILES_FILE,
    only_following: bool = True,
) -> dict:
    store = load_profiles_store(profiles_file)
    archived_dirs = {
        p.name.lower(): p.name
        for p in content_root.iterdir()
        if p.is_dir() and p.name != "comments"
    } if content_root.exists() else {}

    out: list[dict] = []
    for entry in store["profiles"].values():
        if only_following and not entry.get("is_following"):
            continue
        cur = entry.get("current") or {}
        name = cur.get("name", "")
        archived_dir = archived_dirs.get(name.lower())
        item = dict(entry)
        item["archived_user"] = archived_dir
        out.append(item)

    out.sort(
        key=lambda x: (
            0 if x.get("archived_user") else 1,
            (x.get("current") or {}).get("name", "").lower(),
        )
    )
    return {
        "updated_at": store.get("updated_at"),
        "owner_account": store.get("owner_account") or DEFAULT_FOLLOWING_ACCOUNT,
        "total": len(out),
        "profiles": out,
    }
