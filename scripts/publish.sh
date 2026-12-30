#!/usr/bin/env bash
# 階段 ③：無代理純腳本發布（Bash + Python，不含任何 LLM 呼叫）
#
# 0. 殘留草稿補發掃描（pipeline/qa.py scan）：
#    掃描 staging/ 內尚未發布的草稿；超過時間窗口（預設 48 小時）的舊草稿與已發布過的 slug 會移到
#    var/staging-backup/ 而不發布；其餘草稿先備份到 var/staging-backup/<時間>/ 再發布。
# 對每一篇草稿：
#   1. YAML frontmatter 與排版 QA（pipeline/qa.py check）
#   2. 不通過 → 移到 rejected/<slug>/，並寫入 reasons.txt
#   3. 通過 → 複製到發布目標的文章與封面目錄
#      預設：site/src/content/posts/<slug>.md 與 site/public/covers/<slug>.svg
#      .env 設定 TARGET_SITE_DIR 時：TARGET_SITE_DIR/TARGET_POSTS_REL/<slug>.md 與 TARGET_SITE_DIR/TARGET_COVERS_REL/<slug>.svg
#   4. git commit，push 到本地 bare repo（var/remote.git）
#      發布到外部目標（TARGET_SITE_DIR 指向其他網站）時預設跳過，除非 TARGET_GIT_COMMIT=1
#   5. 同步到 Supabase；未設定時寫入本地 SQLite（var/articles.sqlite）
#   6. 階段 ④：有設定 DEPLOY_HOOK_URL 就呼叫 Deploy Hook，否則執行本地 Astro build 模擬
#
# 退出碼（對應 Siami 設計）：
#   0 = 成功
#   3 = YAML frontmatter 錯誤
#   4 = 缺少必填欄位／結構或寫作規範不符
#   6 = Git 失敗
#   7 = Supabase／SQLite 同步失敗
#   8 = 抄襲／照抄原文
# 多篇草稿出現不同錯誤時，回傳第一個失敗的退出碼。
#
# 遠端 push（例如 GitHub）預設關閉，需在 .env 設 PUBLISH_PUSH_REMOTE=1 並設定 PUBLISH_REMOTE_URL。
set -u
set -o pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if [ -x "$ROOT/.venv/bin/python" ]; then
  PY="$ROOT/.venv/bin/python"
else
  PY="$(command -v python3)"
fi

env_get() {
  if [ -f "$ROOT/.env" ]; then
    sed -n "s/^[[:space:]]*\(export[[:space:]][[:space:]]*\)\{0,1\}$1=//p" "$ROOT/.env" | tail -n 1 | sed 's/^"//; s/"$//; s/^'"'"'//; s/'"'"'$//'
  fi
}
DEPLOY_HOOK_URL="${DEPLOY_HOOK_URL:-$(env_get DEPLOY_HOOK_URL)}"
PUBLISH_PUSH_REMOTE="${PUBLISH_PUSH_REMOTE:-$(env_get PUBLISH_PUSH_REMOTE)}"
PUBLISH_REMOTE_URL="${PUBLISH_REMOTE_URL:-$(env_get PUBLISH_REMOTE_URL)}"

TARGET_SITE_DIR="${TARGET_SITE_DIR:-$(env_get TARGET_SITE_DIR)}"
TARGET_POSTS_REL="${TARGET_POSTS_REL:-$(env_get TARGET_POSTS_REL)}"
TARGET_COVERS_REL="${TARGET_COVERS_REL:-$(env_get TARGET_COVERS_REL)}"
TARGET_GIT_COMMIT="${TARGET_GIT_COMMIT:-$(env_get TARGET_GIT_COMMIT)}"

BARE="$ROOT/var/remote.git"
# 發布目標：預設是專案內的本地展示網站 site/。
# 在 .env 設定 TARGET_SITE_DIR 後，改為發布到該網站（例如個人部落格 blog-jim-to-do）。
EXTERNAL_TARGET=0
if [ -n "${TARGET_SITE_DIR:-}" ]; then
  case "$TARGET_SITE_DIR" in
    /*) SITE="${TARGET_SITE_DIR%/}" ;;
    "~/"*) SITE="$HOME/${TARGET_SITE_DIR#\~/}" ;;
    *) SITE="$ROOT/$TARGET_SITE_DIR" ;;
  esac
  if [ ! -d "$SITE" ] || [ ! -f "$SITE/package.json" ]; then
    printf '%s\n' "[publish] TARGET_SITE_DIR 不是有效的網站目錄：$SITE" >&2
    exit 6
  fi
  CONTENT="$SITE/${TARGET_POSTS_REL:-src/content/news}"
  COVERS="$SITE/${TARGET_COVERS_REL:-public/covers}"
  if [ "$(cd "$SITE" && pwd -P)" != "$(cd "$ROOT/site" 2>/dev/null && pwd -P)" ]; then
    EXTERNAL_TARGET=1
  fi
else
  SITE="$ROOT/site"
  CONTENT="$SITE/src/content/posts"
  COVERS="$SITE/public/covers"
fi
# 外部目標預設不做任何 git commit／push，避免在沒有使用者指示時動到該 repo 的版本紀錄。
# 只有明確設定 TARGET_GIT_COMMIT=1 時才會 commit（仍只在目標 repo 本地，且不會 push 到 GitHub，除非 PUBLISH_PUSH_REMOTE=1）。
DO_GIT=1
if [ "$EXTERNAL_TARGET" = "1" ] && [ "${TARGET_GIT_COMMIT:-0}" != "1" ]; then
  DO_GIT=0
fi
mkdir -p "$CONTENT" "$COVERS" "$ROOT/rejected" "$ROOT/published" "$ROOT/var" "$ROOT/staging"

log() { printf '%s\n' "$*" >&2; }

final_rc=0
note_failure() {
  if [ "$final_rc" -eq 0 ]; then final_rc="$1"; fi
}

# ---------- 準備 site 的 git repo 與本地 bare remote ----------
if [ "$DO_GIT" = "1" ]; then
  if [ ! -d "$BARE" ]; then
    if ! git init -q --bare "$BARE"; then log "[publish] 無法建立本地 bare repo"; exit 6; fi
    git -C "$BARE" symbolic-ref HEAD refs/heads/main
    log "[publish] 建立本地 bare repo：var/remote.git"
  fi
  if [ ! -d "$SITE/.git" ] || ! git -C "$SITE" rev-parse -q --verify HEAD >/dev/null 2>&1; then
    if [ ! -d "$SITE/.git" ]; then
      git -C "$SITE" init -q || exit 6
    fi
    git -C "$SITE" symbolic-ref HEAD refs/heads/main
    git -C "$SITE" config user.name "news-pipeline"
    git -C "$SITE" config user.email "news-pipeline@localhost"
    if ! git -C "$SITE" remote get-url origin >/dev/null 2>&1; then
      git -C "$SITE" remote add origin "$BARE"
    fi
    git -C "$SITE" add -A
    git -C "$SITE" commit -q -m "初始化本地展示網站" || true
    if ! git -C "$SITE" push -q -u origin main; then log "[publish] 初始化 push 失敗"; exit 6; fi
    log "[publish] 初始化 site/ git repo，origin 指向本地 bare repo"
  fi
  if ! git -C "$SITE" remote get-url origin >/dev/null 2>&1; then
    git -C "$SITE" remote add origin "$BARE"
  fi

else
  log "[publish] 發布目標：${SITE}（文章 → ${CONTENT#$SITE/}，封面 → ${COVERS#$SITE/}）；不對目標網站做 git commit／push"
fi

use_node() {
  want="$(tr -d '[:space:]' < "$ROOT/.nvmrc" 2>/dev/null || echo 26)"
  have="$(node -v 2>/dev/null | sed 's/^v//' | cut -d. -f1 || true)"
  if [ "$have" != "$want" ] && [ -s "${NVM_DIR:-$HOME/.nvm}/nvm.sh" ]; then
    export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
    # shellcheck disable=SC1090
    . "$NVM_DIR/nvm.sh" >/dev/null 2>&1 || true
    nvm use "$want" >/dev/null 2>&1 || true
  fi
  if [ "$(node -v 2>/dev/null | sed 's/^v//' | cut -d. -f1)" != "$want" ] && [ -x /tmp/node26/node-v26.15.1-linux-x64/bin/node ]; then
    export PATH="/tmp/node26/node-v26.15.1-linux-x64/bin:$PATH"
  fi
  log "[publish] Node $(node -v 2>/dev/null || echo '未安裝')"
}

# ---------- 殘留草稿補發掃描 ----------
log "[publish] 殘留草稿補發掃描 staging/ …"
if ! scan_out="$("$PY" "$ROOT/pipeline/qa.py" scan)"; then
  log "[publish] 草稿掃描失敗"
  exit 1
fi
drafts=()
while IFS= read -r line; do
  [ -n "$line" ] && drafts+=("$line")
done <<< "$scan_out"
if [ "${#drafts[@]}" -eq 0 ]; then
  log "[publish] staging/ 沒有待發布的草稿"
fi

published_count=0
rejected_count=0
commit_sha=""

for dir in "${drafts[@]+"${drafts[@]}"}"; do
  dir="${dir%/}"
  [ -d "$dir" ] || continue
  [ -f "$dir/index.md" ] || continue
  slug="$(basename "$dir")"

  reasons="$("$PY" "$ROOT/pipeline/qa.py" check "$dir" 2>&1)"
  rc=$?
  if [ "$rc" -eq 0 ]; then
    log "[publish] QA 通過：$slug"
    if [ -n "$reasons" ]; then printf '%s\n' "$reasons" | sed 's/^/    - /' >&2; fi
  else
    dest="$ROOT/rejected/$slug"
    rm -rf "$dest"
    mv "$dir" "$dest"
    {
      printf '退回時間：%s\n' "$(date '+%Y-%m-%d %H:%M:%S %z')"
      printf 'QA 退出碼：%s\n' "$rc"
      printf '原因：\n'
      printf '%s\n' "$reasons" | sed 's/^/- /'
    } > "$dest/reasons.txt"
    log "[publish] QA 不通過（exit ${rc}），已移到 rejected/${slug}："
    printf '%s\n' "$reasons" | sed 's/^/    - /' >&2
    rejected_count=$((rejected_count + 1))
    case "$rc" in
      3|4|8) note_failure "$rc" ;;
      *) note_failure 4 ;;
    esac
    continue
  fi

  cp "$dir/index.md" "$CONTENT/$slug.md" || { log "[publish] 複製文章失敗"; note_failure 6; continue; }
  if [ -f "$dir/cover.svg" ]; then
    cp "$dir/cover.svg" "$COVERS/$slug.svg"
  fi

  if [ "$DO_GIT" = "1" ]; then
    if ! git -C "$SITE" add -A; then
      log "[publish] git add 失敗：$slug"; note_failure 6; continue
    fi
    if git -C "$SITE" diff --cached --quiet; then
      log "[publish] 內容沒有變更，不建立 commit"
    elif ! git -C "$SITE" commit -q -m "發布文章：$slug"; then
      log "[publish] git commit 失敗：$slug"; note_failure 6; continue
    fi
    commit_sha="$(git -C "$SITE" rev-parse --short HEAD)"
    if git -C "$SITE" push -q origin main; then
      log "[publish] 已 push 到本地 bare repo origin（var/remote.git）@ $commit_sha"
    else
      log "[publish] push 到本地 bare repo 失敗：$slug"
      note_failure 6
    fi

    if [ "${PUBLISH_PUSH_REMOTE:-0}" = "1" ] && [ -n "${PUBLISH_REMOTE_URL:-}" ]; then
      if ! git -C "$SITE" remote get-url github >/dev/null 2>&1; then
        git -C "$SITE" remote add github "$PUBLISH_REMOTE_URL"
      fi
      if git -C "$SITE" push -q github main; then
        log "[publish] 已 push 到遠端 github"
      else
        log "[publish] 遠端 push 失敗"
        note_failure 6
      fi
    else
      log "[publish] 遠端 push 未啟用（預設關閉）"
    fi
  else
    log "[publish] 已複製到 $CONTENT/$slug.md（未 commit、未 push）"
  fi

  if "$PY" "$ROOT/pipeline/qa.py" sync "$CONTENT/$slug.md" "$commit_sha" >&2; then
    :
  else
    log "[publish] 同步失敗（exit 7）：$slug"
    note_failure 7
  fi

  dest="$ROOT/published/$slug"
  rm -rf "$dest"
  mv "$dir" "$dest"
  published_count=$((published_count + 1))
done

log "[publish] 發布 $published_count 篇，退回 $rejected_count 篇"

# ---------- 階段 ④：建置 ----------
if [ "$published_count" -gt 0 ] || [ "${FORCE_BUILD:-0}" = "1" ]; then
  if [ -n "${DEPLOY_HOOK_URL:-}" ]; then
    code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$DEPLOY_HOOK_URL" || echo 000)"
    log "[deploy] 已呼叫 Deploy Hook，HTTP $code"
  else
    log "[deploy] 未設定 DEPLOY_HOOK_URL，改用本地 Astro build 模擬部署"
    use_node
    if [ ! -d "$SITE/node_modules" ]; then
      (cd "$SITE" && npm install --no-audit --no-fund >/dev/null)
    fi
    if (cd "$SITE" && npm run build > "$ROOT/var/build.log" 2>&1); then
      pages="$(find "$SITE/dist" -name '*.html' | wc -l | tr -d ' ')"
      log "[deploy] 本地建置成功，$SITE/dist 共 $pages 個 HTML 頁面"
    else
      log "[deploy] 本地建置失敗，詳見 var/build.log"
      tail -n 30 "$ROOT/var/build.log" >&2 || true
      note_failure 1
    fi
  fi
else
  log "[deploy] 沒有新發布的文章，略過建置"
fi

log "[publish] 結束，退出碼 $final_rc"
exit "$final_rc"
