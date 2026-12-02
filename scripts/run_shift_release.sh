#!/usr/bin/env bash
# 2026-12-02 北区新版排序当班放行：从回收规则发布入口到放行回执与同批回读。
#
# 流程：
#   1. cli seed     写入当班档案与旧版排序 sort-v1-diversity（cursor=1）
#   2. cli publish   晚到补录 bk-late-01（cursor=2，预约时间更早但到达 updated=13500）
#   3. cli publish   发布新版排序 sort-v2-density 与趟车 profile（cursor=3）
#   4. shift_release 历史试算(不落账) + A/B 放行闸门 + 正式装车单(幂等) + 回读 + 回执
#   5. cli load-plan 用同一批工单经决策入口重放，核对与编排回执一致
#
# 产物在 ops/shift-20261202/out/；运行台账在 state/decisions.sqlite（gitignore）。
set -euo pipefail

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$ROOT"

if [ -x "$ROOT/.venv/bin/python" ]; then
  PY="$ROOT/.venv/bin/python"
else
  PY="$(command -v python3)"
fi
export PYTHONPATH="$ROOT/src"

PKG="ops/shift-20261202"
DB="${DB:-$ROOT/state/decisions.sqlite}"
ACTOR="${ACTOR:-lift-desk}"
ROLE="${ROLE:-logistics}"

mkdir -p "$(dirname "$DB")" "$PKG/out/cli_sheets"

# 当班台账以数据包为唯一事实源，默认重建，保证 cursor 序列固定为 1/2/3。
if [ "${RESET_DB:-1}" = "1" ]; then
  rm -f "$DB" "$DB-wal" "$DB-shm"
fi

echo "== [1/5] seed 当班档案 + 旧版排序（发布入口 cli seed） =="
"$PY" -m liftshare.cli --db "$DB" --actor "$ACTOR" --role "$ROLE" \
  seed --sample "$PKG/seed_shift.json"

echo "== [2/5] publish 晚到补录（cursor 1 -> 2） =="
"$PY" -m liftshare.cli --db "$DB" --actor "$ACTOR" --role "$ROLE" \
  publish "$PKG/publish_backfill.json"

echo "== [3/5] publish 新版排序 sort-v2-density（cursor 2 -> 3） =="
"$PY" -m liftshare.cli --db "$DB" --actor "$ACTOR" --role "$ROLE" \
  publish "$PKG/publish_v2.json"

echo "== [4/5] 试算 / 放行闸门 / 正式装车单 / 同批回读 / 当班放行回执 =="
"$PY" -m liftshare.shift_release --db "$DB" --dir "$PKG" --actor "$ACTOR" --role "$ROLE"

echo "== [5/5] 同一批预约经 cli load-plan 回读正式工单 =="
for ticket in "$PKG"/tickets/*.json; do
  name="$(basename "$ticket" .json)"
  "$PY" -m liftshare.cli --db "$DB" --actor "$ACTOR" --role "$ROLE" \
    load-plan "$ticket" > "$PKG/out/cli_sheets/$name.json"
  echo "  replayed $name -> $PKG/out/cli_sheets/$name.json"
done

"$PY" -m liftshare.cli --db "$DB" --actor "$ACTOR" --role "$ROLE" versions \
  > "$PKG/out/versions_cli.json"

echo
echo "完成。当班放行回执：$PKG/out/shift_release_receipt.json"
echo "可读版：              $PKG/out/shift_release_receipt.md"
echo "同批回读：            $PKG/out/readback_report.json"
