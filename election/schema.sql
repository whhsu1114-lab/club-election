-- 社團幹部選舉系統 資料表
-- 設計重點：「誰投了票」(members) 與「投了什麼」(ballots / ballot_items) 完全分開，
-- 兩邊之間沒有任何欄位可以互相對應，藉此達成無記名投票。

PRAGMA foreign_keys = ON;

-- 社員名冊：只記錄「是否已投票」與「投票時間」，不記錄投給誰
CREATE TABLE IF NOT EXISTS members (
    student_id   TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    code_hash    TEXT NOT NULL,          -- 投票碼的雜湊值（不存明碼）
    voted_at     TEXT,                   -- 投票時間 (ISO 8601, Asia/Taipei)；NULL = 尚未投票
    checked_in_at TEXT,                  -- 現場簽到時間；NULL = 尚未簽到
    login_at     TEXT,                   -- 此次登入時間（計算個人投票時限用）
    code_expired_at TEXT                 -- 投票碼因逾時被作廢的時間；補發新碼後清空
);

-- 選舉職位，例如 社長、副社長
CREATE TABLE IF NOT EXISTS positions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL UNIQUE,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    round       INTEGER NOT NULL DEFAULT 1,  -- 第幾輪投票的職位（2 以上 = 同票決選）
    runoff_of   INTEGER                      -- 決選職位：原本同票的是哪個職位
);

-- 候選人
CREATE TABLE IF NOT EXISTS candidates (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id  INTEGER NOT NULL REFERENCES positions(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    intro        TEXT NOT NULL DEFAULT '',
    priority     INTEGER NOT NULL DEFAULT 0,   -- 1 = 推薦（例如上任社長推薦）：最高票同票時優先當選
    UNIQUE (position_id, name)
);

-- 選票：用隨機 ID 當主鍵，並使用 WITHOUT ROWID，
-- 讓資料在檔案中依隨機 ID 排序，而不是依寫入順序 → 無法用「第幾張票」對應「第幾個投票的人」。
-- 刻意不存時間欄位，避免用投票時間反推是誰投的。
CREATE TABLE IF NOT EXISTS ballots (
    ballot_id  TEXT PRIMARY KEY,
    round      INTEGER NOT NULL DEFAULT 1    -- 第幾輪的選票
) WITHOUT ROWID;

-- 進入決選前，把上一輪的簽到／投票時間紀錄存在這裡（一樣不含投給誰）
CREATE TABLE IF NOT EXISTS vote_history (
    round          INTEGER NOT NULL,
    student_id     TEXT NOT NULL,
    name           TEXT NOT NULL,
    checked_in_at  TEXT,
    voted_at       TEXT,
    PRIMARY KEY (round, student_id)
);

-- 每張選票在各職位的選擇；candidate_id 為 NULL 表示該職位投廢票／棄權
CREATE TABLE IF NOT EXISTS ballot_items (
    ballot_id     TEXT NOT NULL REFERENCES ballots(ballot_id) ON DELETE CASCADE,
    position_id   INTEGER NOT NULL REFERENCES positions(id),
    candidate_id  INTEGER REFERENCES candidates(id),
    PRIMARY KEY (ballot_id, position_id)
) WITHOUT ROWID;

-- 系統設定：選舉狀態 (pending / open / closed)、選舉名稱等
CREATE TABLE IF NOT EXISTS settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

INSERT OR IGNORE INTO settings (key, value) VALUES ('status', 'pending');
INSERT OR IGNORE INTO settings (key, value) VALUES ('title', '社團幹部選舉');
INSERT OR IGNORE INTO settings (key, value) VALUES ('opened_at', '');
INSERT OR IGNORE INTO settings (key, value) VALUES ('closed_at', '');
INSERT OR IGNORE INTO settings (key, value) VALUES ('ends_at', '');          -- 投票截止時間（倒數用）；空白 = 不限時
INSERT OR IGNORE INTO settings (key, value) VALUES ('require_checkin', '0'); -- 1 = 必須先現場簽到才能投票
INSERT OR IGNORE INTO settings (key, value) VALUES ('vote_time_limit', '5'); -- 登入後幾分鐘內要投完；0 = 不限
INSERT OR IGNORE INTO settings (key, value) VALUES ('codes_invalidated_at', ''); -- 投票結束時全部投票碼作廢的時間；產生新碼後清空
INSERT OR IGNORE INTO settings (key, value) VALUES ('codes_file', 'codes.csv'); -- 投票碼 Excel 檔（系統會自動更新）
INSERT OR IGNORE INTO settings (key, value) VALUES ('round', '1');                -- 目前第幾輪投票（2 以上 = 決選）
INSERT OR IGNORE INTO settings (key, value) VALUES ('hide_live_results', '1');    -- 1 = 投票進行中不公開各候選人票數（防止反推投票者選擇）
