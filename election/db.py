"""資料庫存取層：投票的核心邏輯（身分驗證、無記名、防重複投票、開票、遞補）都在這裡。"""
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from werkzeug.security import check_password_hash, generate_password_hash

from . import clock, codesfile

SCHEMA = Path(__file__).with_name("schema.sql")

# 投票碼字元：去掉容易看錯的 0/O、1/I/L
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
_DUMMY_HASH = generate_password_hash("not-a-real-code")


class AlreadyVoted(Exception):
    """此社員已經投過票"""


class ElectionNotOpen(Exception):
    """選舉尚未開始或已經結束（包含倒數時間已到）"""


class InvalidBallot(Exception):
    """選票內容不合法（例如選了不屬於該職位的候選人）"""


class NotCheckedIn(Exception):
    """尚未完成現場簽到"""


class LoginExpired(Exception):
    """登入後超過投票時限仍未投票，投票碼已作廢"""


def connect(path: str) -> sqlite3.Connection:
    # isolation_level=None → 自己用 BEGIN / COMMIT 控制交易
    conn = sqlite3.connect(path, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    # 舊版資料庫升級：補上後來新增的欄位
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(members)")}
    for col in ("checked_in_at", "login_at", "code_expired_at"):
        if col not in cols:
            conn.execute(f"ALTER TABLE members ADD COLUMN {col} TEXT")


# ---------------------------------------------------------------- 設定 / 狀態 / 倒數
def get_setting(conn, key: str) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else ""


def set_setting(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (key, value),
    )


def _iso_after(minutes: float) -> str:
    return (clock.now() + timedelta(minutes=minutes)).isoformat(timespec="milliseconds")


def open_election(conn, minutes: Optional[float] = None) -> None:
    """開始投票。minutes = 投票時長（分鐘），None 表示不限時、由管理員手動結束。"""
    set_setting(conn, "status", "open")
    set_setting(conn, "opened_at", clock.now_iso())
    set_setting(conn, "closed_at", "")
    set_setting(conn, "ends_at", _iso_after(minutes) if minutes else "")


def extend_election(conn, minutes: float) -> None:
    """延長投票時間（從原本的截止時間往後加；已過期則從現在開始算）。"""
    ends_at = get_setting(conn, "ends_at")
    base = max(ends_at, clock.now_iso()) if ends_at else clock.now_iso()
    # base 是 ISO 字串，轉回時間再加
    dt = datetime.strptime(base[:23], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=clock.TZ)
    set_setting(conn, "ends_at", (dt + timedelta(minutes=minutes)).isoformat(timespec="milliseconds"))


def close_election(conn) -> None:
    set_setting(conn, "status", "closed")
    set_setting(conn, "closed_at", clock.now_iso())
    invalidate_all_codes(conn)


def invalidate_all_codes(conn) -> None:
    """
    投票結束時把所有人的投票碼作廢，避免舊投票碼被留到下一輪（例如同票重投）或下一次選舉使用。
    要再開放投票前，必須先用 regenerate_all_codes 產生新的投票碼並重新發放。
    """
    dead = generate_password_hash(secrets.token_hex(16))  # 沒有人知道的隨機值
    conn.execute("UPDATE members SET code_hash = ?, login_at = NULL", (dead,))
    set_setting(conn, "codes_invalidated_at", clock.now_iso())
    codesfile.mark_all(conn, codesfile.VOID_CLOSED)  # 同步更新 Excel 檔


def regenerate_all_codes(conn) -> List[tuple]:
    """替全部社員產生新的投票碼，回傳 [(學號, 姓名, 新投票碼)]。明碼只會在這裡出現一次。"""
    rows = conn.execute("SELECT student_id, name FROM members ORDER BY student_id").fetchall()
    result = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for r in rows:
            code = generate_code()
            conn.execute(
                "UPDATE members SET code_hash = ?, code_expired_at = NULL, login_at = NULL WHERE student_id = ?",
                (generate_password_hash(code), r["student_id"]),
            )
            result.append((r["student_id"], r["name"], code))
        set_setting(conn, "codes_invalidated_at", "")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    codesfile.update(conn, {sid: (name, code) for sid, name, code in result}, replace_all=True)
    return result


def codes_invalidated(conn) -> bool:
    return bool(get_setting(conn, "codes_invalidated_at"))


def current_status(conn) -> str:
    """
    目前選舉狀態：pending / open / closed。
    若倒數時間已到，自動把狀態改成 closed（截止時間以伺服器時鐘為準，不看使用者的裝置）。
    所有時間都以相同格式的台灣時間字串儲存，所以可以直接比較字串大小。
    """
    status = get_setting(conn, "status")
    ends_at = get_setting(conn, "ends_at")
    if status == "open" and ends_at and clock.now_iso() >= ends_at:
        set_setting(conn, "status", "closed")
        set_setting(conn, "closed_at", ends_at)
        invalidate_all_codes(conn)
        return "closed"
    return status


def require_checkin(conn) -> bool:
    return get_setting(conn, "require_checkin") == "1"


# ---------------------------------------------------------------- 個人投票時限
def vote_time_limit(conn) -> float:
    """登入後必須在幾分鐘內完成投票（0 = 不限制）。"""
    try:
        return float(get_setting(conn, "vote_time_limit") or 0)
    except ValueError:
        return 0.0


def login_deadline(conn, login_at: Optional[str]) -> str:
    """此次登入的投票期限（ISO 字串）；不限制時回傳空字串。"""
    limit = vote_time_limit(conn)
    if not login_at or limit <= 0:
        return ""
    dt = datetime.strptime(login_at[:23], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=clock.TZ)
    return (dt + timedelta(minutes=limit)).isoformat(timespec="milliseconds")


def start_login(conn, student_id: str) -> str:
    """
    記錄登入時間，開始計算個人投票時限。
    已經在時限內登入過（例如換一台裝置再登入）就沿用原本的登入時間，不會重新計時。
    """
    expire_stale_logins(conn)
    row = get_member(conn, student_id)
    if row["login_at"]:
        return row["login_at"]
    t = clock.now_iso()
    conn.execute("UPDATE members SET login_at = ? WHERE student_id = ?", (t, student_id))
    return t


def expire_stale_logins(conn) -> int:
    """
    把「登入後超過時限仍未投票」的社員的投票碼作廢（換成一組沒人知道的隨機值），
    並記錄作廢時間。之後必須由工作人員核對身分後補發新的投票碼。
    回傳本次作廢的人數。
    """
    limit = vote_time_limit(conn)
    if limit <= 0:
        return 0
    cutoff = (clock.now() - timedelta(minutes=limit)).isoformat(timespec="milliseconds")
    stale = [r[0] for r in conn.execute(
        "SELECT student_id FROM members WHERE voted_at IS NULL AND login_at IS NOT NULL AND login_at <= ?",
        (cutoff,),
    )]
    if not stale:
        return 0
    marks = ",".join("?" * len(stale))
    conn.execute(
        f"UPDATE members SET code_hash = ?, code_expired_at = ?, login_at = NULL WHERE student_id IN ({marks})",
        [generate_password_hash(secrets.token_hex(16)), clock.now_iso()] + stale,
    )
    codesfile.mark_all(conn, codesfile.VOID_TIMEOUT, only=set(stale))  # 同步更新 Excel 檔
    return len(stale)


def login_expired(conn, login_at: Optional[str]) -> bool:
    deadline = login_deadline(conn, login_at)
    return bool(deadline) and clock.now_iso() >= deadline


# ---------------------------------------------------------------- 社員 / 身分驗證
def generate_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def add_member(conn, student_id: str, name: str, code: Optional[str] = None) -> str:
    """新增社員並回傳投票碼（明碼只在這裡出現一次，資料庫只存雜湊）。"""
    code = code or generate_code()
    conn.execute(
        "INSERT INTO members (student_id, name, code_hash) VALUES (?, ?, ?)",
        (student_id.strip(), name.strip(), generate_password_hash(code)),
    )
    return code


def reset_code(conn, student_id: str) -> str:
    code = generate_code()
    cur = conn.execute(
        "UPDATE members SET code_hash = ?, code_expired_at = NULL, login_at = NULL WHERE student_id = ?",
        (generate_password_hash(code), student_id.strip()),
    )
    if cur.rowcount == 0:
        raise KeyError(student_id)
    m = get_member(conn, student_id)
    codesfile.update(conn, {m["student_id"]: (m["name"], code)})  # 同步更新 Excel 檔
    return code


def verify_member(conn, student_id: str, code: str):
    """身分驗證：學號 + 投票碼都正確才回傳社員資料，否則回傳 None。"""
    row = conn.execute(
        "SELECT student_id, name, code_hash, voted_at, checked_in_at, login_at, code_expired_at "
        "FROM members WHERE student_id = ?",
        (student_id.strip(),),
    ).fetchone()
    # 學號不存在時也跑一次雜湊比對，避免用回應時間猜出哪些學號存在
    ok = check_password_hash(row["code_hash"] if row else _DUMMY_HASH, code.strip().upper())
    return row if (row and ok) else None


def get_member(conn, student_id: str):
    return conn.execute(
        "SELECT student_id, name, voted_at, checked_in_at, login_at, code_expired_at "
        "FROM members WHERE student_id = ?",
        (student_id.strip(),),
    ).fetchone()


def check_in(conn, student_id: str) -> str:
    """
    現場簽到：工作人員核對學生證後登記。開啟「需要簽到」時，沒簽到的人無法登入投票，
    所以就算投票碼外流，別人也無法在場外冒名投票。回傳簽到時間。
    """
    member = get_member(conn, student_id)
    if member is None:
        raise KeyError(student_id)
    if member["checked_in_at"]:
        return member["checked_in_at"]
    t = clock.now_iso()
    conn.execute("UPDATE members SET checked_in_at = ? WHERE student_id = ?", (t, member["student_id"]))
    return t


# ---------------------------------------------------------------- 職位 / 候選人
def add_position(conn, title: str, sort_order: int = 0) -> int:
    cur = conn.execute(
        "INSERT INTO positions (title, sort_order) VALUES (?, ?)", (title, sort_order)
    )
    return cur.lastrowid


def add_candidate(conn, position_id: int, name: str, intro: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO candidates (position_id, name, intro) VALUES (?, ?, ?)",
        (position_id, name, intro),
    )
    return cur.lastrowid


def get_positions(conn) -> List[dict]:
    """所有職位（含無人參選的），[{id, title, candidates:[{id,name,intro}]}]"""
    positions = conn.execute(
        "SELECT id, title FROM positions ORDER BY sort_order, id"
    ).fetchall()
    result = []
    for p in positions:
        cands = conn.execute(
            "SELECT id, name, intro FROM candidates WHERE position_id = ? ORDER BY id",
            (p["id"],),
        ).fetchall()
        result.append({"id": p["id"], "title": p["title"], "candidates": [dict(c) for c in cands]})
    return result


def get_ballot_form(conn) -> List[dict]:
    """選票上要出現的職位：只列有候選人的職位（無人參選的職位之後由遞補產生）。"""
    return [p for p in get_positions(conn) if p["candidates"]]


# ---------------------------------------------------------------- 投票（核心）
def cast_vote(conn, student_id: str, choices: Dict[int, Optional[int]]) -> str:
    """
    投票。choices = {職位ID: 候選人ID 或 None(棄權)}，必須涵蓋選票上每個職位。

    防重複投票：在同一個「排他交易」裡
      1. 把社員標記為已投票（條件：voted_at IS NULL）
      2. 寫入一張不含身分資訊的選票
    兩步要嘛一起成功、要嘛一起失敗；就算同一人同時送出兩次，也只有一次會成功。

    無記名：選票只有隨機 ID，沒有學號、沒有時間，與 members 表無任何關聯。
    回傳 voted_at（投票時間）。
    """
    form = get_ballot_form(conn)
    valid = {p["id"]: {c["id"] for c in p["candidates"]} for p in form}

    if set(choices) != set(valid):
        raise InvalidBallot("每個職位都必須做選擇（可選擇棄權）")
    for pos_id, cand_id in choices.items():
        if cand_id is not None and cand_id not in valid[pos_id]:
            raise InvalidBallot("選擇的候選人不屬於該職位")

    voted_at = clock.now_iso()
    ballot_id = secrets.token_hex(16)  # 128-bit 隨機 ID

    conn.execute("BEGIN IMMEDIATE")  # 取得寫入鎖，序列化所有投票
    try:
        if current_status(conn) != "open":  # 包含倒數時間已到的情況
            raise ElectionNotOpen()

        row = get_member(conn, student_id)
        if require_checkin(conn) and (row is None or not row["checked_in_at"]):
            raise NotCheckedIn()
        if row is not None and (row["code_expired_at"] or login_expired(conn, row["login_at"])):
            raise LoginExpired()

        cur = conn.execute(
            "UPDATE members SET voted_at = ? WHERE student_id = ? AND voted_at IS NULL",
            (voted_at, student_id),
        )
        if cur.rowcount != 1:
            raise AlreadyVoted()

        conn.execute("INSERT INTO ballots (ballot_id) VALUES (?)", (ballot_id,))
        conn.executemany(
            "INSERT INTO ballot_items (ballot_id, position_id, candidate_id) VALUES (?, ?, ?)",
            [(ballot_id, pos_id, cand_id) for pos_id, cand_id in choices.items()],
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return voted_at


# ---------------------------------------------------------------- 開票 / 當選 / 遞補
def _decide_results(positions: List[dict]) -> None:
    """
    計算各職位結果，直接寫進 positions 裡：
      result = "elected"（當選）/ "tie"（最高票同票，需另行處理）/ "vacant"（無人參選或無人得票）
      winner = 當選人姓名

    遞補規則（無人當選的職位）：
      1. 候補名單 = 其他職位「有得票但落選」的人，依得票數由高到低排序；
         同票時，原本參選職位排序較前者優先。
      2. 同票待處理職位的候選人、已經當選某職位的人，不列入候補。
      3. 空缺職位依職位排序（例如 社長 → 副社長 → 總務）依序由候補名單第一位遞補，
         每人最多遞補一個職位。
    """
    elected_names = set()
    pool = []  # (votes, 職位順序, 姓名, 原職位)

    for order, p in enumerate(positions):
        cands = p["candidates"]
        top = cands[0]["votes"] if cands else 0
        tops = [c for c in cands if c["votes"] == top] if top > 0 else []
        p["substitute"] = False
        if len(tops) == 1:
            p["result"], p["winner"] = "elected", tops[0]["name"]
            elected_names.add(tops[0]["name"])
        elif len(tops) > 1:
            p["result"], p["winner"] = "tie", None
        else:
            p["result"], p["winner"] = "vacant", None
        for c in cands:
            c["elected"] = p["result"] == "elected" and c["name"] == p["winner"]

    for order, p in enumerate(positions):
        if p["result"] == "tie":
            continue
        for c in p["candidates"]:
            if not c["elected"] and c["votes"] > 0:
                pool.append((-c["votes"], order, c["name"], p["title"], c["votes"]))
    pool.sort()

    for p in positions:
        if p["result"] != "vacant":
            continue
        while pool and pool[0][2] in elected_names:
            pool.pop(0)
        if not pool:
            continue
        _, _, name, from_title, votes = pool.pop(0)
        p["result"], p["winner"], p["substitute"] = "elected", name, True
        p["substitute_from"], p["substitute_votes"] = from_title, votes
        elected_names.add(name)


def tally(conn) -> dict:
    """即時開票：回傳投票率、各職位得票、當選與遞補結果。"""
    status = current_status(conn)
    total = conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    voted = conn.execute("SELECT COUNT(*) FROM members WHERE voted_at IS NOT NULL").fetchone()[0]
    checked_in = conn.execute("SELECT COUNT(*) FROM members WHERE checked_in_at IS NOT NULL").fetchone()[0]
    ballots = conn.execute("SELECT COUNT(*) FROM ballots").fetchone()[0]

    positions = []
    for p in get_positions(conn):
        counts = dict(
            conn.execute(
                "SELECT candidate_id, COUNT(*) FROM ballot_items WHERE position_id = ? "
                "AND candidate_id IS NOT NULL GROUP BY candidate_id",
                (p["id"],),
            ).fetchall()
        )
        abstain = conn.execute(
            "SELECT COUNT(*) FROM ballot_items WHERE position_id = ? AND candidate_id IS NULL",
            (p["id"],),
        ).fetchone()[0]
        cands = sorted(
            ({"id": c["id"], "name": c["name"], "votes": counts.get(c["id"], 0)} for c in p["candidates"]),
            key=lambda c: -c["votes"],
        )
        top = cands[0]["votes"] if cands else 0
        for c in cands:
            c["leading"] = top > 0 and c["votes"] == top
        positions.append({"id": p["id"], "title": p["title"], "candidates": cands,
                          "abstain": abstain, "no_candidates": not cands})

    _decide_results(positions)

    return {
        "title": get_setting(conn, "title"),
        "status": status,
        "opened_at": get_setting(conn, "opened_at"),
        "closed_at": get_setting(conn, "closed_at"),
        "ends_at": get_setting(conn, "ends_at") if status == "open" else "",
        "require_checkin": require_checkin(conn),
        "codes_invalidated": codes_invalidated(conn),
        "total_members": total,
        "checked_in": checked_in,
        "voted": voted,
        "ballots": ballots,
        "consistent": voted == ballots,  # 已投票人數必須等於選票數，否則代表資料異常
        "turnout": round(voted / total * 100, 1) if total else 0.0,
        "positions": positions,
        "server_time": clock.now_iso(),
    }


def vote_log(conn) -> List[sqlite3.Row]:
    """簽到與投票時間紀錄：誰在何時簽到、何時投票（不含投給誰）。"""
    return conn.execute(
        "SELECT student_id, name, checked_in_at, voted_at FROM members "
        "ORDER BY voted_at IS NULL, voted_at, student_id"
    ).fetchall()
