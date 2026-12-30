#!/usr/bin/env bash
# news-pipeline 入口
#   ./pipeline.sh setup            安裝 Python 與 Node 依賴
#   ./pipeline.sh fetch            階段 ①：三層跨源抓取 → data/feeds.json、data/hot.json
#   ./pipeline.sh write [選項]     階段 ②：選題與撰寫 → staging/<slug>/   （--llm manual|auto|openai|ollama|mock、--count N）
#   ./pipeline.sh publish          階段 ③④：QA、發布、push、同步、建置
#   ./pipeline.sh run [選項]       依序執行 fetch → write → publish 一次
#   ./pipeline.sh preview [port]   預覽本地網站（預設 http://localhost:4321）
#   ./pipeline.sh status           顯示各階段輸出狀態
set -eu

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

py() {
  if [ -x "$ROOT/.venv/bin/python" ]; then
    echo "$ROOT/.venv/bin/python"
  else
    command -v python3
  fi
}

use_node() {
  want="$(tr -d '[:space:]' < "$ROOT/.nvmrc" 2>/dev/null || echo 26)"
  have="$(node -v 2>/dev/null | sed 's/^v//' | cut -d. -f1 || true)"
  if [ "$have" != "$want" ] && [ -s "${NVM_DIR:-$HOME/.nvm}/nvm.sh" ]; then
    export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
    # shellcheck disable=SC1090
    . "$NVM_DIR/nvm.sh" >/dev/null 2>&1 || true
    nvm use "$want" >/dev/null 2>&1 || true
  fi
}

cmd="${1:-help}"
if [ $# -gt 0 ]; then shift; fi

case "$cmd" in
  setup)
    if [ ! -x "$ROOT/.venv/bin/python" ]; then
      python3 -m venv "$ROOT/.venv"
    fi
    "$ROOT/.venv/bin/pip" install -q -r "$ROOT/requirements.txt"
    use_node
    echo "Node $(node -v)"
    (cd "$ROOT/site" && npm install --no-audit --no-fund)
    [ -f "$ROOT/.env" ] || cp "$ROOT/.env.example" "$ROOT/.env"
    echo "完成。接著執行 ./pipeline.sh run"
    ;;
  fetch)
    cd "$ROOT/pipeline" && "$(py)" fetch.py "$@"
    ;;
  write)
    cd "$ROOT/pipeline" && "$(py)" write.py "$@"
    ;;
  publish)
    bash "$ROOT/scripts/publish.sh" "$@"
    ;;
  run)
    echo "== ① 三層跨源抓取 =="
    (cd "$ROOT/pipeline" && "$(py)" fetch.py)
    echo "== ② 選題與撰寫 =="
    set +e
    (cd "$ROOT/pipeline" && "$(py)" write.py "$@")
    rc=$?
    set -e
    if [ $rc -eq 2 ]; then
      echo "沒有新文章可寫，仍檢查 staging 是否有待發布文章"
    elif [ $rc -ne 0 ]; then
      echo "撰寫階段失敗（exit ${rc}）"
      exit $rc
    fi
    echo "== ③④ 發布與建置 =="
    bash "$ROOT/scripts/publish.sh"
    ;;
  preview|serve)
    use_node
    port="${1:-4321}"
    target="$ROOT/site"
    if [ -f "$ROOT/.env" ]; then
      t="$(sed -n 's/^[[:space:]]*TARGET_SITE_DIR=//p' "$ROOT/.env" | tail -n 1 | sed 's/^"//; s/"$//')"
      [ -n "$t" ] && target="$t"
    fi
    echo "預覽網站：$target"
    (cd "$target" && npm run build)
    cd "$target" && npx astro preview --port "$port"
    ;;
  status)
    "$(py)" - "$ROOT" <<'PY'
import json, sqlite3, sys
from pathlib import Path
root = Path(sys.argv[1])
def count(p, pat):
    return len(list(p.glob(pat))) if p.exists() else 0
for name in ("feeds.json", "hot.json"):
    f = root / "data" / name
    if f.exists():
        d = json.loads(f.read_text(encoding="utf-8"))
        if name == "feeds.json":
            ok = sum(1 for s in d["sources"] if s["ok"])
            print(f"data/feeds.json：{d['generated_at']}，來源 {ok}/{len(d['sources'])} 成功，原始 {d['total_items']} 筆")
        else:
            print(f"data/hot.json：{d['generated_at']}，候選 {len(d['candidates'])} 筆")
    else:
        print(f"data/{name}：尚未產生")
print(f"staging/：{count(root/'staging', '*/index.md')} 篇待發布")
print(f"published/：{count(root/'published', '*/index.md')} 篇已發布")
print(f"rejected/：{count(root/'rejected', '*/index.md')} 篇被退回")
print(f"site/src/content/posts/：{count(root/'site/src/content/posts', '*.md')} 篇")
db = root / "var" / "articles.sqlite"
if db.exists():
    con = sqlite3.connect(db)
    for slug, title, gen, mock in con.execute("SELECT slug, title, generated_by, mock FROM articles ORDER BY published_at"):
        print(f"  SQLite：{slug} | {title} | {gen} | mock={bool(mock)}")
    con.close()
PY
    if [ -d "$ROOT/site/.git" ]; then
      echo "site/ git log："
      git -C "$ROOT/site" log --oneline -n 5 | sed 's/^/  /'
    fi
    ;;
  help|-h|--help)
    sed -n '2,10p' "$ROOT/pipeline.sh" | sed 's/^# \{0,1\}//'
    ;;
  *)
    echo "未知指令：$cmd"
    exit 2
    ;;
esac
