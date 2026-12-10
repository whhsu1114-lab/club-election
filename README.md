# 社團幹部選舉系統

以 Python（Flask + SQLite）開發的線上投票系統，適合社團幹部改選現場使用：社員用手機投票，開票結果即時投影在大螢幕上。

## 功能對照

| 需求 | 實作方式 |
|---|---|
| 1. 身分驗證 | 社員用 **學號 + 8 碼投票碼** 登入。投票碼由管理員匯入名冊時隨機產生，資料庫只存雜湊值；登入失敗過多次會暫時鎖定。可開啟 **現場簽到**：工作人員核對學生證後簽到，沒簽到的人無法投票，防止投票碼外流被冒用 |
| 2. 無記名投票 | 「誰投了票」（`members`）和「投了什麼」（`ballots`）分成兩張表，中間**沒有任何欄位能互相對應**。選票只有隨機 ID、不存時間，且以隨機 ID 排序儲存，無法用先後順序反推投票者 |
| 3. 防重複投票 | 在同一個資料庫排他交易中「標記已投票」＋「寫入選票」，兩步一起成功或一起失敗。測試中 20 個請求同時以同一身分投票，只有 1 票成功 |
| 4. 即時開票 | 每張票寫入後立即可統計，並檢查「已投票人數 = 選票張數」 |
| 5. 即時看板 | `/board` 深色大字投影頁，每 2 秒自動更新得票長條圖、投票率 |
| 6. 時鐘 | 每頁顯示**伺服器時間**（台灣時間），所有裝置時間一致；每位社員的簽到、投票時間精確到毫秒，可在後台查看或匯出 CSV |
| 倒數計時 | 開始投票時設定時長，所有頁面顯示倒數，最後 1 分鐘變紅；時間到**伺服器自動截止**，可隨時延長 |
| 當選與遞補 | 投票結束自動算出當選人；無人參選或無人得票的職位，由其他職位落選者依得票數高低遞補 |
| 7. GitHub | 本專案為 Git repository，`.gitignore` 已排除資料庫與投票碼 |
| 8. Python | Python 3.6 以上、Flask |

> 第 2 點與第 6 點的平衡：系統記錄「**誰在何時投票**」，但**不記錄**「這張票是何時投的」，所以時間紀錄無法用來對應票的內容。

## 安裝

```bash
git clone <你的 repo 網址>
cd club-election
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## 使用流程

### 1. 準備名冊與候選人

`members.csv`（社員名冊）：
```csv
student_id,name
410012345,王小明
410012346,李美華
```

`candidates.csv`（職位與候選人，`intro` 可留空）：
```csv
position,name,intro
社長,王小明,資工二｜辦好每一次社課
社長,李美華,電機三｜擴大校際交流
副社長,陳志豪,資工一
```

範例檔放在 `examples/`。**無人參選的職位**：`name` 留空（例如 `公關,,`），投票時不會出現在選票上，結束後自動遞補。

### 遞補規則

1. 候補名單 = 其他職位「有得票但落選」的人，依得票數由高到低排序；同票時，原參選職位排序較前者優先
2. 最高票同票的職位會標示「需另行處理」，該職位候選人不列入候補；已當選者也不列入
3. 空缺職位依職位順序，由候補名單依序遞補，每人最多遞補一個職位；沒有人可遞補就標示「從缺」

如果社團章程規定不同，可以修改 `election/db.py` 裡的 `_decide_results`。

### 2. 匯入資料

```bash
python manage.py init
python manage.py title "第 12 屆幹部選舉"
python manage.py import-candidates candidates.csv
python manage.py import-members members.csv      # 會產生 codes.csv
```

`codes.csv` 內含每位社員的投票碼，**只會出現這一次**。請個別發放（紙條、私訊）後刪除這個檔案。社員忘記投票碼時：

```bash
python manage.py reset-code 410012345
```

### 3. 啟動伺服器

```bash
# macOS / Linux
export ADMIN_PASSWORD='請設定一組強密碼'
export SECRET_KEY='一串隨機文字'
python run.py

# Windows PowerShell
$env:ADMIN_PASSWORD='請設定一組強密碼'
$env:SECRET_KEY='一串隨機文字'
python run.py
```

同一個 Wi-Fi 下的手機用 `http://<這台電腦的IP>:5000` 連線。

| 網址 | 用途 |
|---|---|
| `/` | 社員登入、投票 |
| `/board` | 即時看板（接投影機） |
| `/admin` | 管理後台：開始／延長／結束投票、簽到設定、得票與當選結果、時間紀錄、下載 CSV |
| `/admin/checkin` | 現場簽到（給簽到處工作人員） |

### 4. 當天流程

1. 進入 `/admin` 登入，按「開啟簽到要求」（建議）
2. 簽到處開啟 `/admin/checkin`：核對學生證 → 輸入學號簽到
3. 在後台填投票時長（分鐘）→ 按「開始投票」
4. 投影機開啟 `/board`，會顯示大字倒數
5. 社員簽到後用手機投票
6. 時間到系統自動截止（需要時可按「延長 5／10 分鐘」），看板顯示 🏆 當選者與遞補結果
7. 下載「開票結果 CSV」與「簽到／投票時間紀錄 CSV」存檔

### 試玩

```bash
ELECTION_DB=demo.db python manage.py demo   # 建立 10 位測試社員，投票碼在 demo_codes.csv
ELECTION_DB=demo.db ADMIN_PASSWORD=test python run.py
```

## 測試

```bash
pytest
```

30 個測試涵蓋：身分驗證、現場簽到、投票碼不存明碼、選票與投票者無關聯、重複投票（含同時送出）、非法選票、倒數截止與延長、開票統計、當選與遞補、時間記錄、後台權限。

## 專案結構

```
club-election/
├── election/
│   ├── app.py          # 網頁路由
│   ├── db.py           # 投票核心邏輯（無記名、防重複投票、開票）
│   ├── clock.py        # 系統時鐘（台灣時間）
│   ├── schema.sql      # 資料表設計
│   ├── templates/      # 頁面
│   └── static/         # CSS、時鐘與看板的 JS
├── tests/              # pytest 測試
├── examples/           # 範例 CSV
├── manage.py           # 管理指令
└── run.py              # 啟動伺服器
```

## 安全注意事項

- **絕對不要**把 `election.db`、`codes.csv` 上傳到 GitHub（`.gitignore` 已排除）
- 一定要設定 `ADMIN_PASSWORD` 和 `SECRET_KEY`
- 如果要放到網際網路上，請架在 HTTPS 後面（例如 nginx 反向代理），不要直接開放 5000 port
- 管理員能看到「誰投了票」，但系統本身沒有任何方法查出「誰投給誰」
- 投票結束後要保存或銷毀資料庫，請依社團規定處理
