#!/usr/bin/env bash
set -euo pipefail

TARGET_USER="${1:-VirtualNetond}"
TOKEN_FILE="./tokens.json"
RAW_JSON="following_${TARGET_USER}.json"
USERS_TXT="following_${TARGET_USER}_users.txt"

if [ ! -f "$TOKEN_FILE" ]; then
  echo "❌ 未找到 $TOKEN_FILE"
  exit 1
fi

echo "⏳ 正在拉取 @${TARGET_USER} 的关注列表..."

uv run python - "$TARGET_USER" "$TOKEN_FILE" "$RAW_JSON" "$USERS_TXT" << 'PY'
import json
import subprocess
import sys
from pathlib import Path

target_user, token_file, raw_json, users_txt = sys.argv[1:5]
tokens = json.loads(Path(token_file).read_text(encoding="utf-8"))

auth_token = tokens.get("auth_token", "").strip()
ct0 = tokens.get("ct0", "").strip()
if not auth_token or not ct0:
    print("❌ tokens.json 中缺少 auth_token 或 ct0")
    sys.exit(1)

cmd = [
    "uv", "run", "gallery-dl",
    "-o", f"extractor.twitter.cookies.auth_token={auth_token}",
    "-o", f"extractor.twitter.cookies.ct0={ct0}",
    "-o", "extractor.twitter.sleep-request=[1.5, 3.0]",
    "-j", f"https://x.com/{target_user}/following",
]

with open(raw_json, "w", encoding="utf-8") as f:
    subprocess.run(cmd, stdout=f, check=True)

raw_text = Path(raw_json).read_text(encoding="utf-8").strip()
try:
    parsed = json.loads(raw_text)
    records = parsed if isinstance(parsed, list) else [parsed]
except json.JSONDecodeError:
    records = [json.loads(line) for line in raw_text.splitlines() if line.strip()]

users = []
seen = set()

for rec in records:
    # 兼容 gallery-dl 元组 [code, dict] 或直接 dict
    obj = rec[1] if isinstance(rec, list) and len(rec) >= 2 and isinstance(rec[1], dict) else rec
    if not isinstance(obj, dict):
        continue
    if obj.get("error"):
        print(f"❌ 接口返回错误: {obj.get('error')} - {obj.get('message')}")
        sys.exit(1)

    candidates = [obj]
    for k in ("user", "legacy", "core"):
        if isinstance(obj.get(k), dict):
            candidates.append(obj[k])

    for c in candidates:
        sn = c.get("screen_name") or c.get("name")
        if isinstance(sn, str) and sn.strip():
            clean = sn.strip().lstrip("@")
            if clean.lower() not in seen:
                seen.add(clean.lower())
                users.append(clean)
            break

Path(users_txt).write_text("\n".join(users) + ("\n" if users else ""), encoding="utf-8")
print(f"✅ 拉取完成！@{target_user} 共关注了 {len(users)} 人")
print(f"📄 完整数据: {raw_json}")
print(f"📋 用户名列表: {users_txt}")
PY
