#!/usr/bin/env bash
# 觀察 FBF ENGINE 新功能有沒有在這個專案真的運作。
#
# 用途：改完引擎後，確認「跑中的 session」用的是**新版**程式碼，
# 以及新功能（30 分鐘規則、WI、結案後詢問）有沒有真的出現在派工提示詞裡。
#
# 用法：
#   bash watch_fbf.sh <專案路徑>          # 掃描一次
#   bash watch_fbf.sh <專案路徑> --loop   # 每 20 秒掃一次
set -uo pipefail

PROJECT="${1:-}"
if [ -z "$PROJECT" ]; then
  echo "用法：bash watch_fbf.sh <專案路徑> [--loop]"
  exit 1
fi
DB="$PROJECT/fbf_engine.db"
if [ ! -f "$DB" ]; then
  echo "找不到正本：$DB"
  exit 1
fi

PY=/opt/homebrew/bin/python3.10
ENGINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

scan() {
  echo "──────── $(date '+%H:%M:%S') ────────"
  $PY - "$DB" "$ENGINE_DIR" <<'PYEOF'
import sqlite3, sys, json, os, subprocess
db, engine_dir = sys.argv[1], sys.argv[2]
c = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
c.row_factory = sqlite3.Row

def q(sql, args=()):
    try:
        return c.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []

print("【引擎行程】")
try:
    out = subprocess.run(["ps", "-o", "pid,lstart,command", "-ax"],
                         capture_output=True, text=True).stdout
    rows = [l for l in out.splitlines() if "fbf_engine.mcp_server" in l or "coordinator" in l]
    for l in rows:
        pid = l.split()[0]
        started = l.split()[2:6]
        print("  pid %-7s 啟動 %s" % (pid, " ".join(started)))
except Exception as e:
    print("  查不到：%s" % e)

print("【新表是否存在】")
tables = {r[0] for r in q("SELECT name FROM sqlite_master WHERE type='table'")}
for t in ("work_instructions", "post_close_reviews",
          "skill_improvements", "new_skill_requests"):
    print("  %-22s %s" % (t, "OK" if t in tables else "缺（新版尚未對此專案跑過）"))

print("【進行中的工單】")
for r in q("SELECT id,title,state,version FROM works WHERE state <> 'closed' ORDER BY id"):
    print("  %-6s %-34s %-12s v%s" % (r["id"], r["title"][:32], r["state"], r["version"]))

print("【派工提示詞：新功能有沒有出現】")
rows = q("SELECT o.id, o.status, o.recipient_role, t.stage, o.payload"
         " FROM outbox o LEFT JOIN tasks t ON t.id = o.task_id"
         " WHERE o.kind = 'dispatch' ORDER BY o.id DESC LIMIT 8")
for r in rows:
    p = r["payload"] or ""
    marks = []
    if "30 分鐘" in p:
        marks.append("30分鐘規則✓")
    if "先前同類工作的經驗" in p:
        marks.append("WI✓")
    if "message_id:" in p:
        marks.append("nonce✓")
    if "at least" in p or "範例：" in p:
        marks.append("舊版(帶範例)")
    print("  #%-4s %-10s %-22s %-10s %s" % (
        r["id"], r["status"], (r["stage"] or "-"), r["recipient_role"],
        " ".join(marks) if marks else "（無標記）"))

print("【新功能資料】")
for label, sql in (
    ("WI 筆數", "SELECT COUNT(*) FROM work_instructions"),
    ("結案後詢問", "SELECT state FROM post_close_reviews LIMIT 1"),
    ("SKILL 改善", "SELECT COUNT(*) FROM skill_improvements"),
    ("新 SKILL 需求", "SELECT COUNT(*) FROM new_skill_requests"),
):
    r = q(sql)
    print("  %-14s %s" % (label, (r[0][0] if r else 0) if r else "（表未建）"))

print("【最近事件】")
for r in q("SELECT ts,op,target_id FROM journal ORDER BY seq DESC LIMIT 5"):
    print("  %s %-18s %s" % (r["ts"], r["op"], r["target_id"]))
PYEOF
}

scan
if [ "${2:-}" = "--loop" ]; then
  while true; do sleep 20; scan; done
fi
