# X/Twitter 本地归档、关注档案与智能同步系统

基于 `gallery-dl` 的 X/Twitter 本地归档、目录自动整理、只增不减增量同步、关注账号历史档案库与智能定时调度系统。

## 功能特性
- **三合一耦合流水线**：抓取 (`fetch.py`) → 目录自动整理 (`comments/` 隔离互动人) → `archive_manifest.json`（只增不减）自动联动。
- **批量抓取与断点续传**：支持多账号/链接、文件列表（`-f`）、增量早停（`--abort 20` 只抓最新）与 `--resume` 断点续传。
- **智能定时调度（macOS `launchd`）**：自动分析各账号发帖频率，高频/中频/低频分级跟踪，支持多线程并发与实时倒计时。
- **独立 Web 控制台**：
  - `/`：类 X 本地时间线展示（推文 / 回复对话链同色递增编号 / 3 列媒体网格 + 206 视频流）
  - `/profiles`：关注档案库（导入 `/following`、自动解析简介关联账号与链接、历史曾用名/旧简介留存）
  - `/manage`：账号与记忆管理（支持移除更新列表、断点记忆及本地数据）

## 快速开始

### 1. 安装依赖
```bash
uv sync
```

### 2. 配置配置与 Token
```bash
cp config.example.json config.json
cp tokens.example.json tokens.json
```
在 `tokens.json` 中填入你的 X `auth_token` 与 `ct0`（或通过环境变量 `X_AUTH_TOKEN` / `X_CT0`，或在 Web 界面左侧栏直接保存）。

### 3. 启动 Web 控制台
```bash
uv run python viewer_server.py
```
浏览器打开 `http://127.0.0.1:8765`。

### 4. 常用 CLI 命令
```bash
# 抓取单个或多个账号（自动整理并更新清单）
uv run python fetch.py user1 user2

# 增量同步全部已登记账号
uv run python fetch.py --all

# 继续上次未完成的列表
uv run python fetch.py --resume

# 导入 X 关注列表基础档案（不下载推文与媒体）
uv run python fetch.py --import-following your_handle

# 分析发帖频率并启用智能定时跟踪
uv run python schedule_sync.py analyze
uv run python schedule_sync.py install --mode smart
```
# Xrack
