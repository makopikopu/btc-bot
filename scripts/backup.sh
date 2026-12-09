#!/usr/bin/env bash
# 1日に1回（日本時間の朝7時の区切りで）、状態の写しを bot-state-backup ブランチに残し、
# 要約を GitHub の Issue に書く（社長にメールで届くので、GitHub の外にも写しが残る）。
# bot.yml の最後に動く。失敗してもボットの処理には影響しない。秘密の値は書かない。
#   必要: state/（scripts/state.sh pull で取り出した状態）、GH_TOKEN、OWNER（通知する持ち主）
set -euo pipefail
DAY=$(TZ=Asia/Tokyo date -d '-7 hours' +%F)
BR=bot-state-backup
if git ls-remote --exit-code --heads origin "$BR" >/dev/null 2>&1; then
  git fetch -q --depth=1 origin "$BR:refs/remotes/origin/$BR"
  if [ "$(git show "origin/$BR:BACKUP_DAY" 2>/dev/null || true)" = "$DAY" ]; then
    echo "今日の写しはもうあります（$DAY）"; exit 0
  fi
  git worktree add -q -B "$BR" backup "origin/$BR"
else
  git worktree add -q --orphan -b "$BR" backup
fi
rm -rf backup/state && mkdir -p backup/state
find state -maxdepth 1 -type f ! -name .git -exec cp {} backup/state/ \;
echo "$DAY" > backup/BACKUP_DAY
SUMMARY=$(SAFETY_STATE_DIR=state python safety.py summary)
# 今日・明日の重要な経済指標（情報部の econ-data ブランチ。取れなくても要約は出す）
ECON=$( (git fetch -q --depth=1 origin econ-data:refs/remotes/origin/econ-data \
         && mkdir -p "${RUNNER_TEMP:-/tmp}/econ" \
         && git show origin/econ-data:events.json > "${RUNNER_TEMP:-/tmp}/econ/events.json" \
         && { git show origin/econ-data:status.json > "${RUNNER_TEMP:-/tmp}/econ/status.json" || true; } \
         && python econ/econ.py upcoming --data "${RUNNER_TEMP:-/tmp}/econ") 2>/dev/null \
       || echo "- 取得失敗：経済指標の予定を読めませんでした。予定が無いという意味ではありません（ボットには影響ありません）")
SUMMARY=$(printf '%s\n\n### 今日・明日の重要な経済指標（日本時間。表示だけで、売買は変えません）\n%s\n' "$SUMMARY" "$ECON")
printf '%s\n' "$SUMMARY" > backup/SUMMARY.md

# 要約を Issue に書く（Issue の番号は写しのブランチに覚えておく）
NUM=$(cat backup/ISSUE 2>/dev/null || true)
if [ -z "$NUM" ]; then
  URL=$(gh issue create --title "からっかぜ 毎日の記録" \
        --body "毎朝の要約を、ここにコメントで書きます（安全管理部の状態ファイルの写しは bot-state-backup ブランチ）。")
  NUM=${URL##*/}
  echo "$NUM" > backup/ISSUE
fi
gh issue comment "$NUM" --body "$(printf '@%s からっかぜ 毎日の記録（%s）\n\n%s\n' "$OWNER" "$DAY" "$SUMMARY")"

cd backup
git config user.name "karakkaze-bot"
git config user.email "karakkaze-bot@users.noreply.github.com"
git add -A
git commit -q -m "backup $DAY"
for i in 1 2 3 4; do
  if git push -q origin "$BR"; then echo "写しを残しました（$DAY）"; exit 0; fi
  sleep $((i * 5)); git pull -q --rebase origin "$BR" || true
done
echo "写しを残せませんでした"; exit 1
