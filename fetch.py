import argparse
import sys
from pathlib import Path

from archive_core import (
    CONFIG_FILE,
    get_token_status,
    parse_targets_batch,
    resume_previous_sync,
    run_batch_targets,
    save_tokens,
    sync_all_targets,
)


def main():
    parser = argparse.ArgumentParser(
        description="增量抓取（只加不删）+ 批量/断点续传 + Token 管理 + 自动目录整理"
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="一个或多个用户名（如 Lucy_Y888 / @Lucy_Y888）或完整链接",
    )
    parser.add_argument(
        "-f", "--file",
        default=None,
        help="从文本文件读取批量目标列表（支持换行/逗号/空格分隔）",
    )
    parser.add_argument("--all", action="store_true", help="增量抓取 archive_targets.json 中全部主账号")
    parser.add_argument("--resume", action="store_true", help="继续抓取上次未完成或失败的账号列表")
    parser.add_argument("--full", action="store_true", help="关闭增量早停（扫描完整历史）")
    parser.add_argument("--abort", type=int, default=20, help="增量模式下连续跳过多少个已归档文件后停止（默认 20）")
    parser.add_argument("-c", "--config", default=str(CONFIG_FILE), help="gallery-dl 配置文件路径")
    parser.add_argument("--no-record", action="store_true", help="不写入主账号历史列表")
    parser.add_argument("--no-organize", action="store_true", help="抓取后跳过自动目录整理")
    parser.add_argument("--token-status", action="store_true", help="查看当前 X Token/Cookie 配置状态")
    parser.add_argument("--set-token", nargs=2, metavar=("AUTH_TOKEN", "CT0"), help="保存/更新 auth_token 与 ct0 到 tokens.json")
    parser.add_argument("--profiles-only", action="store_true", help="仅轻量抓取目标账号的主页档案（不下载推文与媒体）")
    parser.add_argument("--import-following", metavar="MY_USER", help="导入指定账号的关注列表（/following）基础档案")
    args, extra_args = parser.parse_known_args()

    if args.set_token:
        st = save_tokens(args.set_token[0], args.set_token[1])
        print(f"Token 已保存: auth_token={st['auth_token_masked']}, ct0={st['ct0_masked']}")
        return

    if args.token_status:
        st = get_token_status()
        print(
            f"Token 状态: {'已配置' if st['configured'] else '未配置'} "
            f"(来源: {st['source']}, auth_token={st['auth_token_masked'] or '-'}, ct0={st['ct0_masked'] or '-'})"
        )
        return

    if args.import_following:
        from profile_store import import_following_profiles
        res = import_following_profiles(args.import_following, config_path=Path(args.config))
        print(f"关注列表导入完成: 账号={res['account']}, 获取={res['imported']}, 变更={res['changed']}, 总档案={res['total_profiles']}")
        return

    config_path = Path(args.config)
    incremental = not args.full

    if args.resume:
        try:
            state = resume_previous_sync(
                config_path=config_path,
                extra_args=extra_args,
                incremental=incremental,
                abort_after=args.abort,
            )
            sys.exit(0 if state.get("fail_count", 0) == 0 else 1)
        except ValueError as exc:
            print(f"[提示] {exc}")
            sys.exit(0)

    if args.all:
        state = sync_all_targets(
            config_path=config_path,
            extra_args=extra_args,
            incremental=incremental,
            abort_after=args.abort,
        )
        sys.exit(0 if state.get("fail_count", 0) == 0 else 1)

    batch_targets: list[str] = []
    for t in args.targets:
        batch_targets.extend(parse_targets_batch(t))
    if args.file:
        fp = Path(args.file)
        if not fp.is_file():
            parser.error(f"目标列表文件不存在: {fp}")
        batch_targets.extend(parse_targets_batch(fp.read_text(encoding="utf-8")))

    seen: set[str] = set()
    unique_targets: list[str] = []
    for t in batch_targets:
        if t.lower() not in seen:
            seen.add(t.lower())
            unique_targets.append(t)

    if not unique_targets:
        parser.error("请提供至少一个 target，或使用 --file / --all / --resume / --import-following")

    if args.profiles_only:
        from profile_store import fetch_profiles_online
        res = fetch_profiles_online(unique_targets, config_path=config_path)
        print(f"名片抓取完成: 更新={res['updated']}, 变更={res['changed']}, 总档案={res['total_profiles']}")
        sys.exit(0 if not res["errors"] else 1)

    label = f"抓取 {unique_targets[0]}" if len(unique_targets) == 1 else "批量抓取"
    state = run_batch_targets(
        unique_targets,
        config_path=config_path,
        extra_args=extra_args,
        incremental=incremental,
        abort_after=args.abort,
        record_target=not args.no_record,
        mode_label=label,
        organize=not args.no_organize,
    )
    sys.exit(0 if state.get("fail_count", 0) == 0 else 1)


if __name__ == "__main__":
    main()
