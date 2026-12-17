"""
投票碼 Excel 檔（CSV）自動同步。

系統的資料庫只存投票碼的「雜湊值」（安全起見不存明碼），
所以每當系統產生新的投票碼或作廢投票碼時，就直接把結果寫進這個 CSV 檔，
讓工作人員用 Excel 打開就能看到「目前有效」的投票碼，不需要手動修改。

注意：如果 Excel 正開著這個檔案，Windows 會鎖住檔案導致無法寫入，
這時會改寫到一個備份檔（codes_備份_時間.csv），並在畫面上提醒。
"""
import csv
import os
import sqlite3
from typing import Dict, Optional, Tuple

from . import clock

HEADER = ["student_id", "name", "code", "updated_at"]
VOID_CLOSED = "（已作廢：投票已結束）"
VOID_TIMEOUT = "（已作廢：登入逾時，請到簽到處補發）"
VOID_RESET = "（已作廢：選舉已重設，請到簽到處重新領取）"

# 最近一次寫檔的結果，給網頁 / 指令顯示提醒用
LAST = {"ok": True, "path": "", "message": ""}


def codes_path(conn: sqlite3.Connection) -> str:
    """投票碼檔案位置：跟資料庫放在同一個資料夾，檔名記在設定 codes_file（預設 codes.csv）。"""
    row = conn.execute("SELECT value FROM settings WHERE key = 'codes_file'").fetchone()
    name = (row[0] if row else "") or "codes.csv"
    if os.path.isabs(name):
        return name
    db_file = ""
    for r in conn.execute("PRAGMA database_list"):
        if r[1] == "main":
            db_file = r[2] or ""
    folder = os.path.dirname(os.path.abspath(db_file)) if db_file else os.getcwd()
    return os.path.join(folder, name)


def _read(path: str) -> Dict[str, list]:
    """讀取現有檔案。Excel 存檔可能是 UTF-8 或 Big5（cp950），兩種都試。"""
    if not os.path.exists(path):
        return {}
    for enc in ("utf-8-sig", "cp950"):
        try:
            with open(path, encoding=enc, newline="") as f:
                rows = list(csv.reader(f))
            break
        except UnicodeDecodeError:
            continue
    else:
        return {}
    result = {}
    for r in rows[1:]:
        if r and r[0].strip():
            r = (r + ["", "", "", ""])[:4]
            result[r[0].strip()] = r
    return result


def update(conn: sqlite3.Connection, changes: Dict[str, Tuple[str, str]],
           replace_all: bool = False) -> bool:
    """
    更新投票碼檔案。changes = {學號: (姓名, 投票碼或作廢說明)}。
    replace_all=True 時整份重寫（例如替全部社員產生新投票碼）。
    回傳是否成功寫到正式檔案。
    """
    path = codes_path(conn)
    rows = {} if replace_all else _read(path)
    now = clock.display(clock.now_iso())
    for sid, (name, code) in changes.items():
        rows[sid] = [sid, name, code, now]
    ordered = [rows[k] for k in sorted(rows)]

    def write(p):
        with open(p, "w", encoding="utf-8-sig", newline="") as f:  # utf-8-sig：Excel 打開中文不會亂碼
            w = csv.writer(f)
            w.writerow(HEADER)
            w.writerows(ordered)

    try:
        write(path)
        LAST.update(ok=True, path=path, message="")
        return True
    except OSError:
        backup = os.path.join(os.path.dirname(path),
                              f"codes_備份_{clock.now().strftime('%Y%m%d_%H%M%S')}.csv")
        try:
            write(backup)
            msg = (f"無法更新 {os.path.basename(path)}（可能 Excel 正開著這個檔案）。"
                   f"最新投票碼已另存到 {os.path.basename(backup)}，請關閉 Excel 後改看這個檔案。")
            LAST.update(ok=False, path=backup, message=msg)
        except OSError:
            LAST.update(ok=False, path="", message=f"無法寫入投票碼檔案 {path}")
        return False


def mark_all(conn: sqlite3.Connection, text: str, only: Optional[set] = None) -> bool:
    """把檔案裡（全部或指定學號）的投票碼改成作廢說明。"""
    members = conn.execute("SELECT student_id, name FROM members").fetchall()
    changes = {m[0]: (m[1], text) for m in members if only is None or m[0] in only}
    if not changes:
        return True
    return update(conn, changes)
