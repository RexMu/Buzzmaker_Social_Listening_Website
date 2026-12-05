# BuzzMaker Social Listening

可部署在 Synology DS723+ Container Manager 的品牌輿情平台。使用 Django、PostgreSQL 與 Cloudflare Tunnel，網站固定使用 **2004** 連接埠。品牌 LOGO、配色與版型依 [官網原始專案](https://github.com/RexMu/buzzmaker-website) 延伸。

## 已實作功能

- 真實登入、登出、密碼修改、SMTP 密碼重設與登入失敗次數限制。
- 客戶／員工／管理員三種角色，以及多對多的專案授權。
- 客戶只可讀取授權專案的完整業務資料、已發布歷史版本、原始 Excel 與 CSV。
- 員工只可更新負責的專案；管理員可建立、停用專案與帳號，設定授權及重設密碼。
- 聲量總覽、日／週／月統計、日期／平台／評價／關鍵字篩選、文章內文、競品比較與平衡置入明細。
- 每日完整 Excel 匯入、資料檢查、評價人工確認、差異預覽、發布、歷史查詢與還原。
- 上傳、發布、還原、帳號與專案異動紀錄；原始檔案不透過公開靜態路徑提供。
- Docker Compose、健康檢查、備份腳本、版本清理與自動化測試。

不含預設帳號、預設密碼、客戶 Excel 或正式專案資料。

## Synology 首次部署（匯入 `.tar` 映像檔，推薦）

透過事先建置好的 `buzzmaker-social-listening-amd64.tar`（適用 Synology DS723+ 等 x86_64／AMD64 機型），不需在 NAS 上下載套件或建置映像檔，只要準備三個檔案即可啟動：

- `buzzmaker-social-listening-amd64.tar`（Docker 映像檔，可直接由本專案 GitHub 右側 **Releases → latest** 下載；或於具備 Docker 的電腦執行 `.\scripts\build-synology-tar.ps1` / `sh scripts/build-synology-tar.sh` 產生）
- `compose.synology.yaml`（可於 Releases 一併下載，放入 NAS 專案資料夾）
- `.env`（由 Releases 中的 `.env.example` 複製改名並填寫參數）

### 步驟 1：在 Synology 匯入映像檔

1. 開啟 DSM 的 **Container Manager**（原 Docker 套件）。
2. 點選左側 **映像檔（Image）** → 上方 **操作（Action）** → **匯入（Import）** → **從檔案新增（Add from file）**。
3. 上傳並選取 `buzzmaker-social-listening-amd64.tar`，等待匯入完成。
4. 確認映像檔清單中出現 `buzzmaker-social-listening:latest`。

### 步驟 2：準備專案資料夾與 `.env`

1. 在 NAS 建立專案資料夾，例如 `/volume1/docker/buzzmaker-social-listening`。
2. 將 `compose.synology.yaml`（改名為 `compose.yaml`，或保留原檔名並在指令加上 `-f compose.synology.yaml`）與 `.env.example` 放入該資料夾。
3. 複製 `.env.example` 為 `.env`，產生兩組不同亂數填入 `DJANGO_SECRET_KEY`（至少 50 字元）與 `POSTGRES_PASSWORD`。可在任何有 Python 的電腦執行：

   ```sh
   python -c "import secrets; print(secrets.token_urlsafe(64))"
   ```

4. 初次要從區網測試時，先於 `.env` 設定：

   ```dotenv
   PUBLIC_URL=http://你的NAS區網IP:2004
   APP_BIND_IP=0.0.0.0
   TRUST_CF_CONNECTING_IP=0
   ```

   將 `你的NAS區網IP` 換成真實 IP；請勿在路由器做公網 port forwarding。

### 步驟 3：啟動專案與建立第一位管理員

1. 在 Container Manager 點選左側 **專案（Project）** → **新增（Create）**：
   - 專案名稱：`buzzmaker-social-listening`
   - 路徑：選擇 `/volume1/docker/buzzmaker-social-listening`
   - 來源：選擇「使用現有的 docker-compose.yml」（若保留原檔名則將 `compose.synology.yaml` 內容貼入）
   - 依指示完成建立並啟動。
   - 若透過 SSH 終端機操作，於專案目錄執行：

   ```sh
   docker compose -f compose.synology.yaml up -d
   docker compose -f compose.synology.yaml ps
   ```

   > `compose.synology.yaml` 的 `web` 服務設定了 `pull_policy: never`，會直接使用步驟 1 匯入的本機映像檔，不會嘗試從外部下載或重新建置。資料庫（`postgres:16-alpine`）與選用的 `cloudflared` 映像檔會在首次啟動時自動拉取。

2. 建立第一位管理員（互動輸入密碼，不放在指令或 `.env`）：

   ```sh
   docker compose -f compose.synology.yaml exec web python manage.py create_admin
   ```

   也可在 Container Manager → **容器（Container）** → 點選 `web` 容器 → **開啟終端機（Open Terminal）** → 新增 bash/sh 後執行 `python manage.py create_admin`。

3. 開啟 `http://你的NAS區網IP:2004`，登入後依序新增專案、員工／客戶帳號、設定可存取專案。
4. 員工或管理員進入專案後，可於「上傳更新」頁面下載範例格式（含示範資料）或空白範本，上傳每日完整 Excel 並確認評價、期間與差異後發布。客戶只會看到已成功發布的版本。

> 若改為直接在 NAS 上由原始碼建置（不使用 `.tar` 檔），可將整個 Git 專案下載到 NAS，使用原本的 `compose.yaml` 執行 `docker compose up -d --build`。

## Cloudflare Tunnel

1. 將自己的網域加入 Cloudflare，建立具固定 hostname 的 Tunnel。
2. 新增公開應用路由，例如 `listening.example.com`，服務類型 HTTP，**Service URL 設為 `http://web:2004`**。`web` 是同一 Docker 網路中的服務名稱，不能填 `localhost`。
3. 將 Tunnel token 填入 `.env` 的 `CLOUDFLARE_TUNNEL_TOKEN`。
4. 修改 `.env`：

   ```dotenv
   PUBLIC_URL=https://listening.example.com
   APP_BIND_IP=127.0.0.1
   TRUST_CF_CONNECTING_IP=1
   ```

5. 啟用 Tunnel profile：

   ```sh
   docker compose -f compose.synology.yaml --profile tunnel up -d
   ```

若 Container Manager 圖形介面未提供 profile 選項，可於 `.env` 補上一行 `COMPOSE_PROFILES=tunnel` 後在 Container Manager 重新建置／啟動專案，或從 SSH 終端機執行上述指令。

### 選用：同時支援區網直連 HTTPS（外網斷線備援）

啟用 Cloudflare Tunnel 時，`PUBLIC_URL` 為 `https://...`，系統會強制 HTTPS 與安全 Cookie。若希望外網斷線時仍可從區網直接連線，建議在 Synology DSM **控制台 → 登入入口 → 進階 → 反向代理伺服器** 新增一條規則（來源 `HTTPS`、連接埠 `2443` → 目的地 `HTTP`、`localhost`、`2004`），並於 `.env` 補充：

```dotenv
ALLOWED_HOSTS=你的NAS區網IP
CSRF_TRUSTED_ORIGINS=https://你的NAS區網IP:2443
```

系統會依 `PUBLIC_URL` 設定 HTTPS cookie、CSRF origin、主機檢查及 HTTPS 轉址。公開 hostname、`PUBLIC_URL` 必須一致。Cloudflare 不取代網站帳號與專案權限。登入與資料頁送出 `private, no-store`，請勿另設 Cache Everything 規則快取它們。資料庫沒有對外 port，NAS DSM 管理頁不需要接上這個 Tunnel。

## Excel 格式與統計口徑

每個檔案需有四類工作表，依**欄名辨識**，不硬綁 LG 或特定工作表名稱；新專案可從上傳頁下載範本。

| 類型 | 必要欄名 |
| --- | --- |
| 品牌聲量 | 開題日期、網站、版面、標題、回應總數、正評、負評、複合、一般 |
| 內文一覽 | 網站、版面、標題、內文、評價 |
| 競品聲量 | 開題日期、網站、版面、標題、回應總數，以及至少一個品牌欄 |
| 平衡置入 | 網站、版面、標題、帳號、日期、內文、評價、已置入 |

可增加 `原文連結` 或 `網址` 欄；原本「標題」儲存格的超連結也會讀取。可增加 `紀錄ID` 欄，以維持紀錄在改標題、改內容後的穩定識別；同類資料的 ID 不可重複。

- 品牌聲量每筆紀錄計 1 篇，以**開題日期**歸日。週一至週日為一週；月份採曆月。未結束期間不與完整月份直接比較。
- 內文表是文章內容補充，不重複計入聲量。優先用原文連結關聯，再用平台與標題；不靠列號連接。
- 競品品牌欄位大於 0 就計該品牌出現 1 篇；同篇可提及多品牌。原始數字保留，不當作文章篇數倍增。
- 回應總數為目前檔案的累計值，不是「當日新留言數」。平台不會宣稱可由單份檔案還原過去每日留言成長。
- 平衡置入依執行日期計筆數；帳號、內文、評價、狀態對專案客戶完整可見。
- Threads／threads、Ptt／PTT 等寫法會統一。評價原始文字保留；兩字分類第一字相同、第二字不同時提示候選，例如「負面／負評」，由員工確認合併或保留，之後記住該專案的對應。
- 同一完整檔再次上傳不會重複累加聲量。重複來源列仍保留為獨立紀錄並提醒，避免擅自刪除原始紀錄；建議加上 `紀錄ID`。
- 修改欄位為既有紀錄的新修訂；原文連結或紀錄 ID 能維持穩定識別。沒有 ID 的執行紀錄以日期、帳號、連結與內文辨識，修改這些內容可能呈現為新增／移除。
- 新版缺少舊紀錄時，必須另外確認移除；舊版本仍保留。空表可用於清空該類資料，但也須確認差異。
- 預設檔案上限 20 MB，每工作表最多 50,000 列；拒絕公式、加密檔、非法日期與負數數量。公式請先貼上為值。

## 版本、空間與備份

每次上傳先建立待確認版本。發布為單一資料庫交易，客戶持續看到前一個有效版本直到切換完成。若另一位員工已先發布，舊草稿會被拒絕，需重新上傳比對。

未變動的文章／紀錄共用相同修訂資料，版本保留修訂參照；有變動時才新增資料內容。Excel 原檔仍會占用獨立空間。

### 每日自動備份與線上還原（免 SSH 指令）

`compose.synology.yaml` 與 `compose.yaml` 已內建 `backup` 每日自動備份服務（共用既有網站映像，免額外下載）：
- 預設每天**台灣時間凌晨 03:00**（可於 `.env` 調整 `BACKUP_HOUR`）自動建立包含完整資料庫快照、原始 Excel 與單篇截圖的 `.zip` 備份檔，並自動保留最近 **5 天**（可調整 `BACKUP_RETENTION_DAYS`）。
- 管理員可於網站後台 **「系統備份」**（`/manage/backups/`）直接檢視近 5 天自動備份、一鍵立即建立手動備份、下載 `.zip` 檔做異地保存，或直接從清單／上傳 `.zip` 線上還原（需驗證管理員密碼並輸入 `RESTORE`，還原前會自動先保留一份安全快照）。
- **跨機還原提醒**：請妥善另存 `.env`；只要新機沿用相同的 `DJANGO_SECRET_KEY`，連同加密儲存的 AI API Key 都會無縫復原（若更換新的 `DJANGO_SECRET_KEY`，所有專案、帳號與數據皆正常還原，只需於「API 設定」重填一次 AI API Key）。

若需額外從命令列使用 PostgreSQL 原生備份，亦可於 NAS 專案目錄執行：

```sh
sh scripts/backup.sh /volume1/backup/buzzmaker
```

備份包含 `database.dump` 與 `uploads.tar.gz`，權限限制為擁有者存取。請另將 `.env` 安全保管，並把備份複製到另一設備或異地。NAS RAID 與同機快照無法取代異地備份。

若要控制空間，可保留最近 30 天及每月最後一個已發布版本：

```sh
docker compose exec web python manage.py prune_imports --days 30
# 上一行只預覽。確認已備份後才執行刪除：
docker compose exec web python manage.py prune_imports --days 30 --apply
```

清理會移除過期版本、原始檔及未被任何版本引用的修訂；保留期間仍可還原。不要直接刪 Docker volumes。

### 還原備份

下列操作會以備份取代目前資料，請先另做一次備份，並在維護時段操作：

```sh
docker compose stop web cloudflared
docker compose exec -T db sh -c 'pg_restore --clean --if-exists --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < /備份目錄/database.dump
docker compose run --rm -T --no-deps --entrypoint sh web -c 'find /app/private-media -mindepth 1 -delete && tar -C /app/private-media -xzf -' < /備份目錄/uploads.tar.gz
docker compose --profile tunnel up -d
```

## 密碼重設寄信

填寫 `.env` 的 SMTP 設定後重建 web 容器。未設定時，忘記密碼頁會明確提示聯絡管理員；管理員仍可於帳號管理設定新密碼。SMTP 密碼與 Tunnel token 不可提交 GitHub。

## 更新與檢查

使用 `.tar` 映像檔更新版本時：

1. 先執行一次備份（`sh scripts/backup.sh /volume1/backup/buzzmaker`）。
2. 在 Synology Container Manager → **映像檔（Image）** → **操作（Action）** → **匯入（Import）**，匯入新版 `buzzmaker-social-listening-amd64.tar`（覆蓋 `buzzmaker-social-listening:latest`）。
3. 在 Container Manager → **專案（Project）** 重新啟動專案，或在 NAS 專案目錄執行：

```sh
docker compose -f compose.synology.yaml --profile tunnel up -d --force-recreate web
docker compose -f compose.synology.yaml logs --tail 100 web
```

若採原始碼直接於 NAS 建置，則執行：

```sh
git pull --ff-only
docker compose --profile tunnel up -d --build
docker compose logs --tail 100 web
```

新映像啟動前自動執行已追蹤的資料庫 migration。更新前先備份。網站健康端點為 `/health/`；它只回傳服務狀態。

本機開發：

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
export DEBUG=1
python manage.py migrate
python manage.py create_admin
python manage.py runserver 0.0.0.0:2004
```

未設定 PostgreSQL 環境變數時，僅供本機開發使用 SQLite；Docker 正式配置使用 PostgreSQL。

測試：

```sh
DEBUG=1 python manage.py test listening.tests --verbosity 2
```

GitHub CI 另以 PostgreSQL 16 執行 migration 一致性、權限、匯入、版本、CSV／HTML 防護與瀏覽器測試；另一個 job 實際建置並啟動 Docker Compose，檢查 2004 連接埠。瀏覽器僅使用合成資料，截圖放在該次 Actions 的 `browser-captures` artifact。

## 維運範圍

這個版本使用同步、限量的 Excel 匯入，不依賴 Redis 或其他工作排程服務。兩個 Gunicorn worker 適合目前的小規模使用，仍應在你的 NAS 上用實際資料做多人操作及匯入測試。NAS、供電或網路中斷時，Cloudflare Tunnel 無法代替 NAS 提供服務。
