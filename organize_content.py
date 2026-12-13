import argparse
from pathlib import Path

from archive_core import CONTENT_ROOT, TARGETS_FILE, auto_organize


def main():
    parser = argparse.ArgumentParser(description="全自动检测并整理 ./content 目录结构")
    parser.add_argument("--content-dir", default=str(CONTENT_ROOT), help="内容根目录")
    parser.add_argument("--targets-file", default=str(TARGETS_FILE), help="主账号历史记录文件路径")
    parser.add_argument("--target", default=None, help="可选：指定兜底主账号名")
    parser.add_argument("--no-manifest", action="store_true", help="整理后不刷新 archive_manifest.json")
    args = parser.parse_args()

    summary = auto_organize(
        content_root=Path(args.content_dir),
        targets_file=Path(args.targets_file),
        hint_target=args.target,
        refresh_manifests=not args.no_manifest,
    )
    print(
        f"自动整理完成：主账号 {len(summary['targets'])} 个，"
        f"移动文件 {summary['moved_files']} 个，"
        f"刷新清单 {summary['manifests_refreshed']} 个"
    )
    if summary["moved_dirs"]:
        for d in summary["moved_dirs"]:
            print(f"  - 归类目录: {d}")


if __name__ == "__main__":
    main()
