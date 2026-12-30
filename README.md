# news-pipeline：自動新聞撰寫流程（本地原型）

這是一個「自動抓新聞、選題、撰寫、發布」的本地原型。核心設計是把**需要思考的步驟**和**純 I/O 的發布步驟**拆開：

| 階段 | 內容 | 指令 | 預定頻率 |
| --- | --- | --- | --- |
| ① 三層跨源抓取 | 英文社群熱度、英文主流媒體 RSS → 去重、領域判定、加權評分 | `./pipeline.sh fetch` | 每 6 小時 |
| ② LLM 代理選題與撰寫 | 選題、防重複、抓原文、延伸研究、產生封面、寫繁中 Markdown | `./pipeline.sh write` | 每 2 小時 |
| ③ 無代理純腳本發布 | YAML 與排版 QA → 複製到網站 → git push → 同步資料庫 | `./pipeline.sh publish` | 接在 ② 之後 |
| ④ 自動建置與上線 | git push 或 Deploy Hook 觸發 Cloudflare Pages 建置 | 包含在 `publish` 內 | 發布後 |

發布階段（`scripts/publish.sh` + `pipeline/qa.py`）只有 Bash 和 Python，**不會用 LLM 產生任何文字**。唯一用到的模型是逐句翻譯檢查的 `bge-m3`，它在本機執行，只比較句子意思。

目前所有東西都在本機執行：網站是專案內的 Astro 靜態網站，git push 推到本地 bare repo，Supabase 以本地 SQLite 代替，Deploy Hook 以本地 Astro build 代替。遠端 push、Supabase、Deploy Hook 預設都關閉。

## 環境需求

- Node.js 26（`.nvmrc` 已指定 26；用 nvm 的話在專案目錄執行 `nvm use`）
- Python 3.9 以上，唯一的額外套件是 PyYAML
- git、curl

## 安裝

```bash
cd ~/PhpstormProjects/news-pipeline
nvm use                 # 切到 Node 26
./pipeline.sh setup     # 建立 .venv、安裝 PyYAML、安裝網站依賴，並從 .env.example 複製出 .env
```

## 執行

```bash
./pipeline.sh run                 # 一次跑完 ① → ② → ③④
./pipeline.sh run --llm mock      # 強制使用 mock 模式
./pipeline.sh run --llm ollama    # 強制使用本機 Ollama

./pipeline.sh fetch               # 只跑階段 ①
./pipeline.sh write               # 只跑階段 ②（--count 2 可一次寫兩篇）
./pipeline.sh publish             # 只跑階段 ③④

./pipeline.sh preview             # 預覽網站：http://localhost:4321
./pipeline.sh status              # 查看各階段輸出、SQLite 內容與 site 的 git log
```

## 輸出位置

| 路徑 | 內容 |
| --- | --- |
| `data/feeds.json` | 原始來源池：每個來源是否成功、錯誤訊息、抓到的原始項目 |
| `data/hot.json` | 去重、判定、評分後的統一候選清單（含分數明細） |
| `staging/<slug>/` | 階段 ② 寫好、等待發布的文章：`index.md`、`cover.svg`、`research.json`（選題理由、原文與延伸研究紀錄）、`source_text.txt`（只供 QA 比對是否照抄，不會發布） |
| `published/<slug>/` | 已發布文章的原始檔 |
| `rejected/<slug>/` | QA 不通過的文章，`reasons.txt` 列出原因 |
| `site/src/content/posts/<slug>.md` | 發布到網站的 Markdown |
| `site/public/covers/<slug>.svg` | 發布到網站的封面 |
| `site/dist/` | 本地建置結果 |
| `var/remote.git` | 本地 bare repo，代替 GitHub |
| `var/articles.sqlite` | 本地 SQLite，代替 Supabase |
| `var/build.log` | 最近一次 Astro build 的紀錄 |

## 階段說明

### ① 三層跨源抓取（`pipeline/fetch.py`）

預設來源都是不需要金鑰的公開來源，可在 `config/pipeline.json` 修改：

- 社群熱度：Hacker News 官方 RSS（https://news.ycombinator.com/rss）、Hacker News（Algolia API）首頁，以及近 3 天的 AI 熱門文章
- 主流媒體 RSS：Ars Technica、The Verge、TechCrunch、MIT Technology Review
- 目前只使用英文網站來源；中文 RSS 與中文搜尋已移除，sources.search 保留為空陣列。

流程：

1. 同時抓取所有來源，失敗會重試 2 次。任何一個來源失敗只會記錄在 `feeds.json`，不會中斷。
2. 去掉超過 `max_age_hours`（預設 96 小時）的舊項目。
3. 去重：網址相同，或標題相似度超過門檻的項目合併成一組，並記錄出現在哪些來源。
4. 領域判定：用主題關鍵詞規則判斷相關度與領域（`ai` / `tech` / `other`）。這裡的「AI 領域判定」指判斷是否屬於 AI／科技領域，用的是規則而不是 LLM，之後可以換成模型分類。
5. 加權評分：相關度、社群熱度（分數與留言）、新鮮度、跨來源程度、來源層級，權重在 `config/pipeline.json` 的 `scoring`。
6. 取前 40 名寫入 `hot.json`。

要換主題，修改 `config/pipeline.json` 裡的 `topic`（名稱、搜尋關鍵字、關鍵詞）。

### ② 選題與撰寫（`pipeline/write.py`）

1. 讀取 `hot.json`。
2. 防重複：和已發布（網站內容、`published/`、SQLite）、暫存中、被退回的文章比對候選 ID、來源網址與標題相似度。
3. 選題：LLM 從前 12 名未重複的候選中挑一篇；mock 模式直接取最高分。
4. 抓原文：Google 新聞的轉址會先還原成原始媒體網址，再擷取正文。如果選中的候選抓不到原文（例如只連到 X 貼文），會改試下一名，最多 3 個。
5. 延伸研究：從 `feeds.json` 找出相關報導，能讀取的就讀取內文。
6. 圖片：產生本地 SVG 封面（標題＋日期）。**不會下載或轉載媒體的版權圖片**。`licensed_image_lookup()` 是之後接入合法授權圖庫（例如 Wikimedia Commons、Openverse）的擴充點，目前固定回傳空值。
7. 撰寫：要求模型用台灣繁體中文寫原創摘要與評論，包含「事件摘要」「背景與延伸」「觀察與影響」，並附上資料來源連結。輸出到 `staging/<slug>/`。
8. 避免照抄：用和發布階段相同的規則比對原文與引述，不合格就請模型改寫，最多 2 次；仍不合格的話交給發布階段 QA 退回。抓不到足夠原文（少於 200 字）的候選會直接略過，因為無法比對。

### LLM 設定

`LLM_PROVIDER` 可設為：

- `manual`（預設）：不呼叫任何模型。請交由 Grok Bot 從 `data/hot.json` 選題撰寫文章，放入 `staging/<slug>/`（包含 `index.md`、`cover.svg`、`research.json`、`source_text.txt`，frontmatter 設 `generatedBy: grok-bot`、`mock: false`），再執行 `./pipeline.sh publish`。
- `auto`：`.env` 有 `OPENAI_API_KEY` 就用 OpenAI 相容 API；否則本機 Ollama 有在跑就用 Ollama；都沒有就用 mock。
- `openai`：任何 OpenAI 相容 API，設定 `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`OPENAI_MODEL`。
- `ollama`：本機 Ollama，不需要金鑰。`OLLAMA_MODEL` 留空時使用已下載的第一個模型。
- `mock`：離線模板，不呼叫任何模型。

也可以在指令加上 `--llm mock` 等方式臨時覆寫。

**mock 模式的文章會明確標記**：標題前面有「［MOCK］」，frontmatter 有 `mock: true` 和 `generatedBy: mock:template`，內文開頭有 MOCK 模擬稿說明，封面和網站上也會顯示「MOCK 模擬稿」。如果指定了 `ollama` 或 `openai` 但連不上或產生失敗，流程會直接失敗，不會偷偷改用 mock。

### ③ 發布（`scripts/publish.sh`）

對 `staging/` 中的每篇文章做 QA：

- frontmatter 可以解析，必填欄位齊全（title、description、pubDate、slug、lang、sources、cover、generatedBy、mock）
- 標題與描述長度、slug 是英文小寫格式且與資料夾一致、pubDate 有時區、lang 為 zh-TW、sources 有有效網址
- mock 標記前後一致，mock 文章內文必須寫出 MOCK
- 排版：沒有一級標題、至少 2 個二級標題、程式碼區塊有關閉、沒有 script/iframe、沒有未完成的模板字樣、沒有外部圖片、有「資料來源」段落和來源連結、內文長度合理、以中文為主
- 封面存在
- 有原文可比對：`source_text.txt` 不存在或少於 200 字就退回（mock 文章除外）。手動撰寫時，請放入所有參考來源的完整內文
- 不照抄：忽略標點與格式後，和原文連續 30 個中文字或 10 個英文單字相同就退回；中文連續 20～29 字相同只顯示警告
- 引述：單段超過 60 字，或引述總量超過正文 10%，就退回。各種引號與 `>` 引用區塊都算；少於 10 字的視為用語，不算引述

- 逐句翻譯：連續 3 句以上的意思與順序都和原文相同時，顯示警告但不退回，請人工確認。需要本機 Ollama 與 `ollama pull bge-m3`（約 1.2 GB）；無法使用時會警告「未檢查」，不影響發布。設定在 `config/pipeline.json` 的 `translation_check`，`enabled` 設為 `false` 可關閉

修改規則後請執行 `.venv/bin/python -m unittest discover -s pipeline`。

通過的文章會複製到網站、commit，並 push 到 `var/remote.git`，然後同步資料庫。不通過的移到 `rejected/<slug>/`，原因寫在 `reasons.txt`。

### ④ 建置

- 沒有設定 `DEPLOY_HOOK_URL` 時，執行本地 `npm run build` 模擬 Cloudflare Pages 建置。
- 有設定時，改為 POST 該 Deploy Hook。

## 排程範例（僅供參考，原型沒有安裝任何排程）

crontab 範例：

```cron
# 每 6 小時抓取一次
0 */6 * * * cd $HOME/news-pipeline && ./pipeline.sh fetch >> logs/fetch.log 2>&1
# 每 2 小時選題撰寫並發布一次
30 */2 * * * cd $HOME/news-pipeline && ./pipeline.sh write >> logs/write.log 2>&1 && ./pipeline.sh publish >> logs/publish.log 2>&1
```

cron 的環境很精簡，nvm 可能不會載入；腳本會在 Node 版本不符時嘗試載入 nvm，若仍失敗，請在 cron 裡寫 Node 26 的完整路徑。

## 之後接上真實服務需要準備什麼

### 真實 LLM

- 雲端 API：在 `.env` 填 `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`OPENAI_MODEL`，並設 `LLM_PROVIDER=openai`。
- 本機 Ollama：確認 `ollama serve` 有在跑、已下載模型，並加上 `--llm ollama`（或將 `LLM_PROVIDER` 設為 `ollama`）。預設關閉思考模式（`OLLAMA_THINK=false`）。
- 請自行確認模型輸出的事實正確性；QA 只能檢查格式、長度與是否照抄，無法查證內容，逐句翻譯檢查也只是提醒，仍需人工確認。

### GitHub

1. 建立一個新的 repo 放這個網站（不要用 `JimRoid/blog`）。
2. 在 `.env` 設定 `PUBLISH_REMOTE_URL=git@github.com:<帳號>/<repo>.git` 和 `PUBLISH_PUSH_REMOTE=1`。
3. 發布時會另外 push 到名為 `github` 的 remote。

### Supabase

1. 在 Supabase 的 SQL Editor 執行 `supabase/schema.sql`。
2. 在 `.env` 填 `SUPABASE_URL` 和 `SUPABASE_SERVICE_ROLE_KEY`（service role key 只能放在伺服器端，不要提交到 git）。
3. 兩者都有填時，發布會改寫入 Supabase 的 `articles` 表（以 slug 做 upsert）。

### Cloudflare Pages

1. 在 Cloudflare Pages 連接上面的 GitHub repo：建置指令 `npm run build`，輸出目錄 `dist`，根目錄依 repo 結構設定，Node 版本 26。
2. 若不想依賴 Git 整合，可以建立 Deploy Hook，把網址填到 `.env` 的 `DEPLOY_HOOK_URL`。
3. 把 `site/astro.config.mjs` 的 site 網址改成正式網址。

## 已知限制

- 領域判定與評分使用關鍵詞規則，可能有誤判。
- 去重以標題相似度為主，同一事件的中英文標題不會被合併。
- 部分網站（例如 X）無法擷取正文；Google 新聞偶爾會回應 503，已加重試。
- 延伸研究只從本輪抓到的來源池找相關報導，不會另外上網搜尋。
- 封面是本地產生的 SVG，使用系統字型顯示中文。

## 參考 Siami 的調整（2026-12-29）

網站品牌為「News / Tech Digest」，是個人閱讀用的整理站。

### 來源

`config/pipeline.json` 的來源分成三層，全部實際測試過可以抓取：

- 社群熱度：Hacker News 官方 RSS（https://news.ycombinator.com/rss）、Hacker News 首頁、近 3 天 AI 熱門、近 3 天 150 分以上的科技熱門（Algolia API），以及 Lobsters
- 主流媒體、官方部落格與個人部落格：Ars Technica、TechCrunch AI、The Verge、WIRED、The Register、The Next Platform、Axios、404 Media、Reuters（官方 RSS 已停，改用 Google 新聞的 `site:reuters.com` 索引）、CNBC、The Guardian AI、BBC、NYT、MIT Technology Review、The Decoder、The Hacker News、BleepingComputer、SecurityWeek、IEEE Spectrum、Simon Willison、Latent Space、OpenAI、Google、DeepMind、Google Research、NVIDIA、Cloudflare、Hugging Face、GitHub、Microsoft Research、Meta、Apple ML、AWS ML
- 目前只使用英文網站來源；中文 RSS 與中文搜尋已移除，sources.search 保留為空陣列。

`reputation` 設定來源信譽：一手媒體與官方部落格優先，黑名單網域（內容農場、二手轉載站）在抓取時剔除。所有候選統一為 `category: news`，`data/hot.json` 只依綜合分數由高到低排序，不保留任何分類名額。

### 寫作規範

- 第三人稱客觀視角，引號外不出現「我」「我們」「筆者」
- 開頭有「> 編按：本文綜合整理自 …」來源說明；`require_editor_note` 為 true 時，正文第一個非空白行必須以「> 編按」開頭，否則以退出碼 4 失敗（mock 文章可在其前保留一行 MOCK 模擬稿提示）
- 正文至少 800 個中文字、至少 3 個 H2、至少 2 條 `---`
- 結尾固定三段：`## 為什麼這件事重要`、`## 數據解讀與質疑`、`## 觀點總結`
- 防重複以所有既有文章的原始來源網址為準（還原 Google 新聞轉址後會再比對一次），標題相似度只作輔助
- YAML frontmatter 統一寫 `category: news`；QA 也相容舊的 `ainews`、`futurology` 與省略 `category` 的文章
- 封面仍由本地產生 SVG，不轉載媒體圖片
- 模型產出不符合規範時，會把問題回饋給模型重寫，最多 `write.max_attempts` 次；不會偷偷改用 mock

### 發布退出碼

| 退出碼 | 意義 |
| --- | --- |
| 0 | 成功 |
| 3 | YAML frontmatter 錯誤 |
| 4 | 缺少必填欄位，或結構／寫作規範不符 |
| 6 | Git 失敗 |
| 7 | Supabase／SQLite 同步失敗 |
| 8 | 抄襲／照抄原文 |

發布前會先掃描 `staging/`：超過 `publish.stale_draft_window_hours`（預設 48 小時）的舊草稿、以及已經發布過的 slug，會移到 `var/staging-backup/` 而不發布；其餘草稿先備份到 `var/staging-backup/<時間>/` 再發布。

### 網站

- 預設深色，可用右上角按鈕切換淺色，選擇會記在 localStorage
- 左側欄：首頁 `/`、News `/news/`、關於 `/about/`，手機上變成抽屜選單
- 文章標準網址為 `/p/<slug>/`；舊的 `/posts/<slug>/` 會自動轉到 `/p/<slug>/`
- 列表可依「最新」或「熱度」排序

```bash
./pipeline.sh preview   # http://localhost:4321
```

## 發布到個人部落格 blog-jim-to-do

`.env` 目前設定：

```
LLM_PROVIDER=manual
PUBLISH_PUSH_REMOTE=0
TARGET_SITE_DIR=/path/to/blog-jim-to-do
TARGET_POSTS_REL=src/content/news
TARGET_COVERS_REL=public/covers
TARGET_GIT_COMMIT=0
```

- `./pipeline.sh publish` 會把 QA 通過的草稿複製到 `blog-jim-to-do/src/content/news/<slug>.md`，封面複製到 `blog-jim-to-do/public/covers/<slug>.svg`，同步本地 SQLite，然後在 `blog-jim-to-do` 執行 `npm run build` 驗證。
- 文章網址：`/p/<slug>/`；列表：`/news/`；RSS：`/news/rss.xml`。
- `TARGET_GIT_COMMIT=0`（預設）：不會在 `blog-jim-to-do` 做 git commit 或 push，請檢查後自行 commit。
- 撰寫階段的防重複比對與發布前的殘留草稿掃描，都會一併檢查 `TARGET_SITE_DIR/TARGET_POSTS_REL`。
- `./pipeline.sh preview` 會建置並預覽 `TARGET_SITE_DIR`。

## 優先使用部落格中的 QA 與來源清單

若 .env 或環境變數的 `TARGET_SITE_DIR` 指向的部落格含有以下檔案，pipeline 會優先使用：

- `tools/news/sources.json`：來源清單
- `tools/news/qa.json`：QA 規則
- `tools/news/qa.py`：文章檢查程式

缺少其中任一檔案時，該項目會各自退回本專案的 `config/pipeline.json` 或 `pipeline/qa.py`。本專案的原始設定與檢查程式仍保留作為備援；sync、scan 與 list-staging 仍由本專案執行。
