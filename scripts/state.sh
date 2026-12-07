#!/usr/bin/env bash
# 状態ファイル（安全管理部の停止の記録・監査記録・ボットの進み具合）を bot-state ブランチに保存する。
# main の履歴を汚さないように、状態は別のブランチに置く。
#   scripts/state.sh pull   … state/ に取り出す（ブランチが無ければ空で作る）
#   scripts/state.sh push   … state/ の変更を保存する
set -euo pipefail
BR=bot-state
case "${1:-}" in
  pull)
    git config user.name "karakkaze-bot"
    git config user.email "karakkaze-bot@users.noreply.github.com"
    if git ls-remote --exit-code --heads origin "$BR" >/dev/null 2>&1; then
      git fetch --depth=1 origin "$BR:refs/remotes/origin/$BR"
      git worktree add -B "$BR" state "origin/$BR"
    else
      git worktree add --orphan -b "$BR" state
      echo "状態のブランチが無いので、空で作りました（初めは safety.yml の init を実行してください）"
    fi
    ;;
  push)
    cd state
    git config user.name "karakkaze-bot"
    git config user.email "karakkaze-bot@users.noreply.github.com"
    git add -A
    if git diff --cached --quiet; then echo "変更なし"; exit 0; fi
    git commit -q -m "state $(date -u +%Y-%m-%dT%H:%MZ)"
    for i in 1 2 3 4; do
      if git push -q origin "$BR"; then exit 0; fi
      sleep $((i * 5)); git pull -q --rebase origin "$BR" || true
    done
    echo "状態を保存できませんでした"; exit 1
    ;;
  *) echo "使い方: $0 pull|push"; exit 2 ;;
esac
