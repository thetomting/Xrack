import argparse
import os
import plistlib
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from archive_core import (
    ARCHIVE_DB_FILE,
    BASE_DIR,
    CONTENT_ROOT,
    LOGS_DIR,
    SYNC_LOCK_FILE,
    SYNC_LOG_FILE,
    TARGETS_FILE,
    _read_json,
    _write_json,
    append_log,
    auto_organize,
    fetch_target,
    load_sync_state,
    load_targets,
    resolve_disk_dir_name,
    save_sync_state,
    sync_disk_to_archive_db,
    sync_lock,
)

PLIST_LABEL = "com.gallerydl.autosync"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{PLIST_LABEL}.plist"
SCHEDULE_CONFIG_FILE = BASE_DIR / "schedule_config.json"
DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_")


def analyze_user_posting_frequency(username: str, content_root: Path = CONTENT_ROOT) -> dict:
    """根据本地已归档推文时间戳分析发帖频率，并推荐智能跟踪间隔。"""
    resolved = resolve_disk_dir_name(content_root, username)
    user_dir = content_root / resolved
    if not user_dir.is_dir():
        return {
            "username": resolved,
            "sample_count": 0,
            "posts_per_day": 0.0,
            "last_post_at": None,
            "tier": "新账号",
            "recommended_hours": 6.0,
        }

    timestamps: list[datetime] = []
    for f in user_dir.glob("*.json"):
        m = DATE_PREFIX_RE.match(f.name)
        if not m:
            continue
        try:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d_%H-%M-%S").replace(tzinfo=timezone.utc)
            timestamps.append(dt)
        except ValueError:
            continue

    if not timestamps:
        return {
            "username": resolved,
            "sample_count": 0,
            "posts_per_day": 0.0,
            "last_post_at": None,
            "tier": "未知",
            "recommended_hours": 6.0,
        }

    timestamps.sort(reverse=True)
    recent = timestamps[:40]
    newest = recent[0]
    oldest = recent[-1]
    span_days = max(1.0, (newest - oldest).total_seconds() / 86400.0)
    posts_per_day = round(len(recent) / span_days, 2)
    days_since_last = max(0.0, (datetime.now(timezone.utc) - newest).total_seconds() / 86400.0)

    if days_since_last > 30:
        tier, rec_hours = "低频/休眠", 72.0
    elif posts_per_day >= 2.0:
        tier, rec_hours = "高频活跃", 2.0
    elif posts_per_day >= 0.3:
        tier, rec_hours = "中频日常", 6.0
    elif posts_per_day >= 0.05:
        tier, rec_hours = "低频周更", 24.0
    else:
        tier, rec_hours = "极低频", 48.0

    return {
        "username": resolved,
        "sample_count": len(timestamps),
        "posts_per_day": posts_per_day,
        "last_post_at": newest.isoformat(),
        "tier": tier,
        "recommended_hours": rec_hours,
    }


def load_schedule_config(path: Path = SCHEDULE_CONFIG_FILE) -> dict:
    data = _read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    return {
        "mode": data.get("mode") or "smart",  # "smart" | "custom" | "daily"
        "custom_interval_hours": float(data.get("custom_interval_hours") or 6.0),
        "daily_time": data.get("daily_time") or "03:00",
        "enabled_targets": data.get("enabled_targets"),  # None 表示全部 archive_targets
        "user_overrides": data.get("user_overrides") or {},
        "last_sync_by_user": data.get("last_sync_by_user") or {},
        "next_run_by_user": data.get("next_run_by_user") or {},
        "max_workers": int(data.get("max_workers") or 3),
    }


def save_schedule_config(cfg: dict, path: Path = SCHEDULE_CONFIG_FILE) -> dict:
    _write_json(path, cfg)
    return cfg


def update_schedule_config(
    mode: str | None = None,
    custom_interval_hours: float | None = None,
    daily_time: str | None = None,
    enabled_targets: list[str] | None = None,
    user_overrides: dict | None = None,
    max_workers: int | None = None,
    path: Path = SCHEDULE_CONFIG_FILE,
) -> dict:
    cfg = load_schedule_config(path)
    if mode in ("smart", "custom", "daily"):
        cfg["mode"] = mode
    if custom_interval_hours is not None and custom_interval_hours > 0:
        cfg["custom_interval_hours"] = float(custom_interval_hours)
    if daily_time is not None:
        cfg["daily_time"] = daily_time.strip()
    if enabled_targets is not None:
        cfg["enabled_targets"] = [str(x).lstrip("@").strip() for x in enabled_targets if str(x).strip()]
    if user_overrides is not None:
        cfg["user_overrides"] = user_overrides
    if max_workers is not None and max_workers >= 1:
        cfg["max_workers"] = int(max_workers)
    return save_schedule_config(cfg, path)


def _compute_per_user_schedule(cfg: dict, content_root: Path = CONTENT_ROOT) -> list[dict]:
    all_targets = load_targets(TARGETS_FILE, content_root)
    enabled_set = (
        {t.lower() for t in cfg["enabled_targets"]}
        if isinstance(cfg.get("enabled_targets"), list)
        else None
    )
    now = datetime.now(timezone.utc)
    rows: list[dict] = []

    for t in all_targets:
        freq = analyze_user_posting_frequency(t, content_root)
        uname = freq["username"]
        low = uname.lower()
        enabled = True if enabled_set is None else (low in enabled_set)

        override = cfg.get("user_overrides", {}).get(uname) or cfg.get("user_overrides", {}).get(low)
        if override:
            interval_hours = float(override)
        elif cfg["mode"] == "smart":
            interval_hours = freq["recommended_hours"]
        elif cfg["mode"] == "daily":
            interval_hours = 24.0
        else:
            interval_hours = float(cfg.get("custom_interval_hours") or 6.0)

        last_iso = cfg.get("last_sync_by_user", {}).get(uname) or cfg.get("last_sync_by_user", {}).get(low)
        next_iso = cfg.get("next_run_by_user", {}).get(uname) or cfg.get("next_run_by_user", {}).get(low)

        if not next_iso and last_iso:
            try:
                last_dt = datetime.fromisoformat(last_iso)
                next_iso = (last_dt + timedelta(hours=interval_hours)).isoformat()
            except Exception:
                next_iso = None

        is_due = True
        if next_iso:
            try:
                is_due = now >= datetime.fromisoformat(next_iso)
            except Exception:
                is_due = True

        rows.append({
            **freq,
            "enabled": enabled,
            "interval_hours": interval_hours,
            "last_sync_at": last_iso,
            "next_run_at": next_iso,
            "is_due": is_due if enabled else False,
        })
    return rows


def run_due_smart_sync(
    force_all: bool = False,
    max_workers: int | None = None,
    content_root: Path = CONTENT_ROOT,
) -> dict:
    """多线程按各自时间差抓取已到期的账号，自动整理并更新下次倒计时。"""
    cfg = load_schedule_config()
    per_user = _compute_per_user_schedule(cfg, content_root)
    due_rows = [
        r for r in per_user
        if r["enabled"] and (force_all or r["is_due"])
    ]

    if not due_rows:
        append_log("[智能定时] 当前没有到期需要同步的账号")
        return {"ran": 0, "ok_count": 0, "fail_count": 0, "due_users": []}

    workers = max(1, int(max_workers or cfg.get("max_workers") or 3))
    started_at = datetime.now(timezone.utc).isoformat()
    ok_count = 0
    fail_count = 0
    results: list[dict] = []

    append_log(f"=== 开始智能多线程定时同步（到期 {len(due_rows)} 个账号，并发 {workers}） ===")
    with sync_lock(SYNC_LOCK_FILE, non_blocking=True):
        synced_entries = sync_disk_to_archive_db(content_root, ARCHIVE_DB_FILE)
        if synced_entries > 0:
            append_log(f"[去重校验] 预扫描补录 {synced_entries} 条记录到 archive.sqlite3")

        save_sync_state({
            "running": True,
            "mode": "智能定时同步",
            "started_at": started_at,
            "total": len(due_rows),
            "completed": 0,
            "current_target": None,
        })

        def _worker(row: dict) -> dict:
            uname = row["username"]
            res = fetch_target(
                uname,
                record_target=True,
                organize=False,
                incremental=True,
                abort_after=20,
                sync_db=False,
            )
            return {"row": row, "res": res}

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(_worker, r): r for r in due_rows}
                for idx, fut in enumerate(as_completed(futures), start=1):
                    row = futures[fut]
                    uname = row["username"]
                    now_dt = datetime.now(timezone.utc)
                    try:
                        out = fut.result()
                        ok = out["res"]["returncode"] == 0
                        if ok:
                            ok_count += 1
                            cfg["last_sync_by_user"][uname] = now_dt.isoformat()
                            cfg["next_run_by_user"][uname] = (
                                now_dt + timedelta(hours=row["interval_hours"])
                            ).isoformat()
                        else:
                            fail_count += 1
                        results.append({"user": uname, "ok": ok, "returncode": out["res"]["returncode"]})
                    except Exception as exc:
                        fail_count += 1
                        append_log(f"[定时错误] {uname}: {exc}")
                        results.append({"user": uname, "ok": False, "error": str(exc)})

                    save_schedule_config(cfg)
                    save_sync_state({
                        "running": True,
                        "mode": "智能定时同步",
                        "started_at": started_at,
                        "total": len(due_rows),
                        "completed": idx,
                        "current_target": uname,
                    })

            org_summary = auto_organize(content_root, TARGETS_FILE, refresh_manifests=True)
            append_log(
                f"[智能定时整理] 移动文件 {org_summary['moved_files']} 个，"
                f"刷新清单 {org_summary['manifests_refreshed']} 个"
            )
        finally:
            save_schedule_config(cfg)
            save_sync_state({
                "running": False,
                "mode": "智能定时同步",
                "started_at": started_at,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "total": len(due_rows),
                "completed": len(due_rows),
                "ok_count": ok_count,
                "fail_count": fail_count,
                "current_target": None,
                "results": results,
            })

    append_log(f"=== 智能定时结束: 成功 {ok_count}, 失败 {fail_count} ===")
    return {"ran": len(due_rows), "ok_count": ok_count, "fail_count": fail_count, "results": results}


def _run_launchctl(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _is_loaded() -> tuple[bool, int | None]:
    proc = _run_launchctl(["list", PLIST_LABEL])
    if proc.returncode != 0:
        return False, None
    pid = None
    for line in proc.stdout.splitlines():
        if '"PID"' in line:
            parts = line.strip().rstrip(";").split("=")
            if len(parts) == 2 and parts[1].strip().isdigit():
                pid = int(parts[1].strip())
    return True, pid


def get_schedule_status() -> dict:
    installed = PLIST_PATH.exists()
    loaded, pid = _is_loaded() if installed else (False, None)
    cfg = load_schedule_config()
    per_user = _compute_per_user_schedule(cfg)

    schedule_desc = "未配置系统定时"
    interval_hours = None
    daily_time = None

    if installed:
        try:
            with open(PLIST_PATH, "rb") as f:
                plist = plistlib.load(f)
            if "StartInterval" in plist:
                secs = int(plist["StartInterval"])
                interval_hours = round(secs / 3600, 2)
                if cfg["mode"] == "smart":
                    schedule_desc = f"智能跟踪（每 {interval_hours:g}h 检查到期账号）"
                else:
                    schedule_desc = f"自定义间隔（每 {interval_hours:g} 小时）"
            elif "StartCalendarInterval" in plist:
                cal = plist["StartCalendarInterval"]
                h, m = int(cal.get("Hour", 0)), int(cal.get("Minute", 0))
                daily_time = f"{h:02d}:{m:02d}"
                schedule_desc = f"每天 {daily_time} 自动同步"
        except Exception as exc:
            schedule_desc = f"配置读取失败: {exc}"

    recent_logs = []
    if SYNC_LOG_FILE.exists():
        try:
            recent_logs = SYNC_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
        except Exception:
            pass

    next_candidates = [r["next_run_at"] for r in per_user if r["enabled"] and r.get("next_run_at")]
    nearest_next_run = min(next_candidates) if next_candidates else None

    return {
        "label": PLIST_LABEL,
        "plist_path": str(PLIST_PATH),
        "installed": installed,
        "loaded": loaded,
        "pid": pid,
        "schedule_desc": schedule_desc,
        "interval_hours": interval_hours,
        "daily_time": daily_time,
        "config": cfg,
        "per_user": per_user,
        "nearest_next_run": nearest_next_run,
        "due_count": sum(1 for r in per_user if r["is_due"]),
        "sync_state": load_sync_state(),
        "recent_logs": recent_logs,
    }


def install_schedule(
    mode: str = "smart",
    interval_hours: float = 6.0,
    daily_time: str | None = None,
    enabled_targets: list[str] | None = None,
    run_at_load: bool = False,
) -> dict:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)

    update_schedule_config(
        mode=mode,
        custom_interval_hours=interval_hours,
        daily_time=daily_time,
        enabled_targets=enabled_targets,
    )

    python_bin = str(Path(sys.executable).resolve())
    sched_script = str(BASE_DIR / "schedule_sync.py")

    plist_data: dict = {
        "Label": PLIST_LABEL,
        "ProgramArguments": [python_bin, sched_script, "run-due"],
        "WorkingDirectory": str(BASE_DIR),
        "StandardOutPath": str(LOGS_DIR / "launchd_stdout.log"),
        "StandardErrorPath": str(LOGS_DIR / "launchd_stderr.log"),
        "RunAtLoad": bool(run_at_load),
    }

    if mode == "daily" or daily_time:
        t_str = (daily_time or "03:00").strip()
        parts = t_str.split(":")
        if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
            raise ValueError("daily_time 格式应为 HH:MM，例如 03:30")
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("小时需在 0-23，分钟需在 0-59")
        plist_data["StartCalendarInterval"] = {"Hour": hour, "Minute": minute}
    elif mode == "smart":
        # 智能跟踪模式下，launchd 每 1 小时唤醒一次检查各账号是否到达各自频率倒计时
        plist_data["StartInterval"] = 3600
    else:
        if interval_hours <= 0:
            raise ValueError("interval_hours 必须大于 0")
        plist_data["StartInterval"] = max(60, int(interval_hours * 3600))

    uid = os.getuid()
    _run_launchctl(["bootout", f"gui/{uid}", str(PLIST_PATH)])
    _run_launchctl(["unload", str(PLIST_PATH)])

    with open(PLIST_PATH, "wb") as f:
        plistlib.dump(plist_data, f)

    boot = _run_launchctl(["bootstrap", f"gui/{uid}", str(PLIST_PATH)])
    if boot.returncode != 0:
        load_proc = _run_launchctl(["load", "-w", str(PLIST_PATH)])
        if load_proc.returncode != 0:
            err = (boot.stderr or load_proc.stderr or "").strip()
            raise RuntimeError(f"launchctl 加载失败: {err}")

    return get_schedule_status()


def uninstall_schedule() -> dict:
    uid = os.getuid()
    if PLIST_PATH.exists():
        _run_launchctl(["bootout", f"gui/{uid}", str(PLIST_PATH)])
        _run_launchctl(["unload", str(PLIST_PATH)])
        PLIST_PATH.unlink()
    return get_schedule_status()


def main():
    parser = argparse.ArgumentParser(description="智能多线程定时同步与 launchd 管理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="查看定时任务、频率分析与倒计时状态")
    sub.add_parser("analyze", help="分析各账号发帖频率并输出推荐间隔")

    p_due = sub.add_parser("run-due", help="多线程执行当前到期的定时跟踪任务")
    p_due.add_argument("--force", action="store_true", help="忽略倒计时，强制执行全部已勾选账号")

    p_inst = sub.add_parser("install", help="安装并启用定时自动同步")
    p_inst.add_argument("--mode", choices=["smart", "custom", "daily"], default="smart", help="调度模式")
    p_inst.add_argument("--interval-hours", type=float, default=6.0, help="自定义间隔小时数")
    p_inst.add_argument("--daily", type=str, default=None, help="每天固定时间（HH:MM）")
    p_inst.add_argument("--run-at-load", action="store_true", help="加载后立即执行一次")

    sub.add_parser("uninstall", help="停用并移除定时任务")

    args = parser.parse_args()

    if args.cmd == "analyze":
        cfg = load_schedule_config()
        for r in _compute_per_user_schedule(cfg):
            print(
                f"@{r['username']:<18} | 样本:{r['sample_count']:<4} | "
                f"{r['posts_per_day']:>5}/天 | {r['tier']:<8} | 间隔:{r['interval_hours']:g}h | "
                f"到期:{'是' if r['is_due'] else '否'}"
            )
        return

    if args.cmd == "status":
        st = get_schedule_status()
        print(f"任务标识: {st['label']}")
        print(f"状态: {'已安装' if st['installed'] else '未安装'} / {'运行中' if st['loaded'] else '未加载'}")
        print(f"模式: {st['config']['mode']} | {st['schedule_desc']} | 到期账号: {st['due_count']}")
        return

    if args.cmd == "install":
        mode = "daily" if args.daily else args.mode
        st = install_schedule(mode=mode, interval_hours=args.interval_hours, daily_time=args.daily, run_at_load=args.run_at_load)
        print(f"定时任务已启用: {st['schedule_desc']} ({st['plist_path']})")
        return

    if args.cmd == "uninstall":
        uninstall_schedule()
        print("定时任务已停用并移除")
        return

    if args.cmd == "run-due":
        res = run_due_smart_sync(force_all=args.force)
        sys.exit(0 if res.get("fail_count", 0) == 0 else 1)


if __name__ == "__main__":
    main()
