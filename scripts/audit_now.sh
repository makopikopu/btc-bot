#!/usr/bin/env bash
# 緊急ボタンの直後に、安全管理部の見回りを1回だけ動かす（全部決済・新しい運用期間の開始がここで行われる）
set -euo pipefail
NET=$(printf '%s' "${BOT_NETWORK:-}" | tr -d '[:space:]')  # 貼り付けで入った改行・空白を取る
NET=${NET:-paper}
echo "{\"network\": \"$NET\", \"require_state\": true, \"settings_path\": \"settings.json\"}" > config.json
if [ "$NET" = "paper" ]; then python bot.py --audit-only --state state
else python bot.py --audit-only --live --state state; fi
