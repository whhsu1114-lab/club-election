"""資料庫存取層：投票的核心邏輯（身分驗證、無記名、防重複投票、開票、遞補）都在這裡。"""
import json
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
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(positions)")}
    if "round" not in cols:
        conn.execute("ALTER TABLE positions ADD COLUMN round INTEGER NOT NULL DEFAULT 1")
    if "runoff_of" not in cols:
        conn.execute("ALTER TABLE positions ADD COLUMN runoff_of INTEGER")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(candidates)")}
    if "priority" not in cols:
        conn.execute("ALTER TABLE candidates ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ballots)")}
    if "round" not in cols:
        conn.execute("ALTER TABLE ballots ADD COLUMN round INTEGER NOT NULL DEFAULT 1")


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
    reset_snapshot(conn)  # 新的一次投票，進度快照從頭開始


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


def current_round(conn) -> int:
    """目前是第幾輪投票（1 = 正式投票，2 以上 = 同票決選）。"""
    try:
        return int(get_setting(conn, "round") or 1)
    except ValueError:
        return 1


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


def add_candidate(conn, position_id: int, name: str, intro: str = "", recommended: bool = False) -> int:
    cur = conn.execute(
        "INSERT INTO candidates (position_id, name, intro, priority) VALUES (?, ?, ?, ?)",
        (position_id, name, intro, 1 if recommended else 0),
    )
    return cur.lastrowid


class RecommendLocked(Exception):
    """投票已經開始過，不能再更改推薦"""


def recommend_locked(conn) -> bool:
    """
    推薦只能在第一次開始投票前設定。投票開始後就鎖住，
    避免開票時看到同票，才臨時把某人改成推薦。
    """
    return bool(get_setting(conn, "opened_at")) or current_round(conn) > 1 or \
        conn.execute("SELECT COUNT(*) FROM ballots").fetchone()[0] > 0


def set_recommended(conn, candidate_id: int, recommended: bool) -> None:
    if recommend_locked(conn):
        raise RecommendLocked()
    conn.execute("UPDATE candidates SET priority = ? WHERE id = ?", (1 if recommended else 0, candidate_id))


def get_positions(conn) -> List[dict]:
    """所有職位（含無人參選的），[{id, title, candidates:[{id,name,intro}]}]"""
    positions = conn.execute(
        "SELECT id, title, round, runoff_of FROM positions ORDER BY sort_order, id"
    ).fetchall()
    result = []
    for p in positions:
        cands = conn.execute(
            "SELECT id, name, intro, priority FROM candidates WHERE position_id = ? ORDER BY id",
            (p["id"],),
        ).fetchall()
        result.append({"id": p["id"], "title": p["title"], "round": p["round"],
                       "runoff_of": p["runoff_of"], "candidates": [dict(c) for c in cands]})
    return result


def get_ballot_form(conn) -> List[dict]:
    """
    選票上要出現的職位：只列「本輪」且有候選人的職位。
    （無人參選的職位之後由遞補產生；決選時選票上只有同票的職位。）
    """
    rnd = current_round(conn)
    return [p for p in get_positions(conn) if p["candidates"] and p["round"] == rnd]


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

        conn.execute("INSERT INTO ballots (ballot_id, round) VALUES (?, ?)", (ballot_id, current_round(conn)))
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
      result = "elected"（當選）/ "tie"（TIE 同票待決）/ "vacant"（無人參選或無人得票）
      winner = 當選人姓名

    同票規則：
      1. 推薦優先：最高票同票時，如果同票者中「只有一位」是推薦候選人（例如上任社長推薦），
         就由他直接當選（tiebreak = True）。推薦只影響同票，不會讓票數變多。
      2. 決選（Run-off）：同票者都沒有推薦、或都有推薦時，系統「不會」自動指定當選人，而是標示 TIE（同票待決），
      由管理員建立決選投票，讓全體社員只針對同票的候選人重新投票。
      決選有人勝出後，原職位就由決選勝出者當選（via_runoff = True）；
      決選又同票，就再建立下一次決選。

    遞補規則（無人當選的職位）：
      1. 候補名單 = 其他職位「有得票但落選」的人，依得票數由高到低排序；
         同票時，原本參選職位排序較前者優先。
      2. TIE 尚未決定的職位的候選人、已經當選某職位的人，不列入候補。
      3. 空缺職位依職位排序（例如 社長 → 副社長 → 總務）依序由候補名單第一位遞補，
         每人最多遞補一個職位。
    """
    children = {p["runoff_of"]: p for p in positions if p.get("runoff_of") is not None}

    # 1. 各職位（含決選）依自己的票數先算出結果
    for p in positions:
        cands = p["candidates"]
        top = cands[0]["votes"] if cands else 0
        tops = [c for c in cands if c["votes"] == top] if top > 0 else []
        p["is_runoff"] = p.get("runoff_of") is not None
        p["substitute"] = p["via_runoff"] = p["has_runoff"] = False
        p["runoff_title"] = None
        p["tied"] = [c["name"] for c in tops] if len(tops) > 1 else []
        p["tiebreak"] = False
        if len(tops) > 1:
            # 同票時，若「只有一位」同票者是推薦候選人，就由他直接當選
            best = max(c.get("priority", 0) for c in tops)
            preferred = [c for c in tops if c.get("priority", 0) == best]
            if best > 0 and len(preferred) == 1:
                tops, p["tiebreak"] = preferred, True
        if len(tops) == 1:
            p["result"], p["winner"] = "elected", tops[0]["name"]
        elif len(tops) > 1:
            p["result"], p["winner"] = "tie", None
        else:
            p["result"], p["winner"] = "vacant", None

    # 2. 同票的職位如果已經有決選，就看決選結果（決選可能又同票 → 再看下一次決選）
    def resolve(p):
        child = children.get(p.get("id"))
        if p["result"] != "tie" or child is None:
            return
        resolve(child)
        p["has_runoff"], p["runoff_title"] = True, child["title"]
        if child["result"] == "elected":
            p["result"], p["winner"], p["via_runoff"] = "elected", child["winner"], True

    for p in positions:
        resolve(p)
    for p in positions:
        for c in p["candidates"]:
            c["elected"] = p["result"] == "elected" and c["name"] == p["winner"]

    # 3. 遞補（只看原本的職位，決選職位本身不參與）
    originals = [p for p in positions if not p["is_runoff"]]
    elected_names = {p["winner"] for p in originals if p["result"] == "elected"}
    pool = []  # (-票數, 職位順序, 姓名, 原職位, 票數)
    for order, p in enumerate(originals):
        if p["result"] == "tie":
            continue
        for c in p["candidates"]:
            if not c["elected"] and c["votes"] > 0:
                pool.append((-c["votes"], order, c["name"], p["title"], c["votes"]))
    pool.sort()

    for p in originals:
        if p["result"] != "vacant":
            continue
        while pool and pool[0][2] in elected_names:
            pool.pop(0)
        if not pool:
            continue
        _, _, name, from_title, votes = pool.pop(0)
        p["result"], p["winner"], p["substitute"] = "elected", name, True
        p["substitute_from"], p["substitute_votes"] = from_title, votes
        # 還有 TIE 沒決定時，決選落選者之後也會加入候補名單，遞補人選可能改變 → 先標成暫定
        p["substitute_provisional"] = any(o["result"] == "tie" for o in originals)
        elected_names.add(name)


def tally(conn) -> dict:
    """即時開票：回傳投票率、各職位得票、當選、同票（TIE）與遞補結果。"""
    status = current_status(conn)
    rnd = current_round(conn)
    total = conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    voted = conn.execute("SELECT COUNT(*) FROM members WHERE voted_at IS NOT NULL").fetchone()[0]
    checked_in = conn.execute("SELECT COUNT(*) FROM members WHERE checked_in_at IS NOT NULL").fetchone()[0]
    ballots = conn.execute("SELECT COUNT(*) FROM ballots WHERE round = ?", (rnd,)).fetchone()[0]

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
            ({"id": c["id"], "name": c["name"], "votes": counts.get(c["id"], 0),
              "priority": c["priority"], "recommended": c["priority"] > 0} for c in p["candidates"]),
            key=lambda c: -c["votes"],
        )
        top = cands[0]["votes"] if cands else 0
        for c in cands:
            c["leading"] = top > 0 and c["votes"] == top
        positions.append({"id": p["id"], "title": p["title"], "round": p["round"],
                          "runoff_of": p["runoff_of"], "candidates": cands,
                          "abstain": abstain, "no_candidates": not cands,
                          "current": p["round"] == rnd})

    _decide_results(positions)
    unresolved = [p["title"] for p in positions if p["result"] == "tie" and not p["has_runoff"]]

    return {
        "title": get_setting(conn, "title"),
        "status": status,
        "round": rnd,
        "opened_at": get_setting(conn, "opened_at"),
        "closed_at": get_setting(conn, "closed_at"),
        "ends_at": get_setting(conn, "ends_at") if status == "open" else "",
        "require_checkin": require_checkin(conn),
        "codes_invalidated": codes_invalidated(conn),
        "total_members": total,
        "checked_in": checked_in,
        "voted": voted,
        "ballots": ballots,
        "consistent": voted == ballots,  # 本輪已投票人數必須等於本輪選票數，否則代表資料異常
        "turnout": round(voted / total * 100, 1) if total else 0.0,
        "positions": positions,
        "unresolved_ties": unresolved,
        "can_runoff": status == "closed" and bool(unresolved),
        "recommend_locked": recommend_locked(conn),
        "server_time": clock.now_iso(),
    }


# ---------------------------------------------------------------- 投票期間公布進度的方式
RESULTS_MODES = ("periodic", "sealed", "live")


def results_mode(conn) -> str:
    """
    投票進行中如何公布票數：
      periodic = 定時公布（預設）：每隔一段時間公布一次進度，且距離上次公布至少累積 N 張新票
      sealed   = 結束才開票：投票中完全不公開
      live     = 即時公開：每張票立刻顯示（人數少時可能被反推投票內容）
    """
    mode = get_setting(conn, "results_mode")
    if mode in RESULTS_MODES:
        return mode
    return "live" if get_setting(conn, "hide_live_results") == "0" else "periodic"  # 舊版設定相容


def hide_live_results(conn) -> bool:
    return results_mode(conn) != "live"


def periodic_interval(conn) -> float:
    try:
        return max(1.0, float(get_setting(conn, "periodic_interval") or 10))
    except ValueError:
        return 10.0


def periodic_min_batch(conn) -> int:
    try:
        return max(1, int(get_setting(conn, "periodic_min_batch") or 5))
    except ValueError:
        return 5


def _parse_iso(iso: str) -> datetime:
    return datetime.strptime(iso[:23], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=clock.TZ)


def _iso_plus(iso: str, minutes: float) -> str:
    return (_parse_iso(iso) + timedelta(minutes=minutes)).isoformat(timespec="milliseconds")


def reset_snapshot(conn) -> None:
    for key in ("snapshot_json", "snapshot_at", "snapshot_ballots"):
        set_setting(conn, key, "")


def _maybe_take_snapshot(conn) -> None:
    """
    定時公布：距離上次公布（或開始投票）已滿 N 分鐘，而且這段期間至少累積 K 張新票，
    才拍下一份新的「進度快照」。不夠 K 張就繼續等，避免某段時間只有 1、2 個人投票時，
    從前後兩次公布的差距看出他們投給誰。
    快照在排他交易裡拍，確保票數與選票張數一致。
    """
    base = get_setting(conn, "snapshot_at") or get_setting(conn, "opened_at")
    if not base or clock.now_iso() < _iso_plus(base, periodic_interval(conn)):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        full = tally(conn)
        last_n = int(get_setting(conn, "snapshot_ballots") or 0)
        if full["status"] == "open" and full["ballots"] - last_n >= periodic_min_batch(conn):
            set_setting(conn, "snapshot_json", json.dumps(full["positions"], ensure_ascii=False))
            set_setting(conn, "snapshot_at", clock.now_iso())
            set_setting(conn, "snapshot_ballots", str(full["ballots"]))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _hide_recommendations(positions: List[dict]) -> None:
    """
    投票結束前不公開誰是推薦候選人：拿掉推薦標記，
    同票時「依推薦優先」的暫定結果也改回「目前同票」，否則等於透露了推薦對象。
    """
    for p in positions:
        if p.get("tiebreak"):
            p["result"], p["winner"], p["tiebreak"] = "tie", None, False
            for c in p["candidates"]:
                c["elected"] = False
        for c in p["candidates"]:
            c.pop("recommended", None)
            c.pop("priority", None)


def public_tally(conn) -> dict:
    """
    給看板、後台、API、CSV、指令使用的開票結果（投票結束後一律完整公開）。

    投票進行中依「公布方式」處理，而且是在伺服器端處理（不只是畫面隱藏）：
      live     → 完整即時票數
      sealed   → 拿掉所有票數、領先者、當選與遞補結果，只留投票人數與投票率
      periodic → 回傳最近一次「進度快照」的票數；還沒有快照時同 sealed
    原因：投票人數少時，觀察者可以把「某人幾點投票」（現場觀察或後台時間紀錄）
    和「看板上哪位候選人剛好多一票」對照，反推出這個人投給誰。
    """
    mode = results_mode(conn)
    if mode == "periodic" and current_status(conn) == "open":
        _maybe_take_snapshot(conn)
    res = tally(conn)
    res.update(results_mode=mode, hide_live_results=mode != "live", results_hidden=False,
               snapshot=None, periodic_interval=periodic_interval(conn),
               periodic_min_batch=periodic_min_batch(conn), first_update_at="")
    if res["status"] != "closed":
        _hide_recommendations(res["positions"])   # 推薦名單等投票結束、開票時才公布
    if res["status"] != "open" or mode == "live":
        return res

    res["unresolved_ties"], res["can_runoff"] = [], False
    if mode == "periodic":
        snap_at = get_setting(conn, "snapshot_at")
        if snap_at:
            res["positions"] = json.loads(get_setting(conn, "snapshot_json"))
            _hide_recommendations(res["positions"])
            res["snapshot"] = {
                "at": snap_at,
                "ballots": int(get_setting(conn, "snapshot_ballots") or 0),
                "next_at": _iso_plus(snap_at, res["periodic_interval"]),
            }
            return res
        opened = get_setting(conn, "opened_at")
        res["first_update_at"] = _iso_plus(opened, res["periodic_interval"]) if opened else ""

    res["results_hidden"] = True
    res["positions"] = [
        {"id": p["id"], "title": p["title"], "round": p["round"], "runoff_of": p["runoff_of"],
         "is_runoff": p["is_runoff"], "current": p["current"], "no_candidates": p["no_candidates"],
         # 依原本名單順序（候選人 ID）排列。不能沿用依票數排序的順序，否則排名本身就會洩漏誰領先
         "candidates": [{"id": c["id"], "name": c["name"]}
                        for c in sorted(p["candidates"], key=lambda c: c["id"])]}
        for p in res["positions"]
    ]
    return res


class CannotRunoff(Exception):
    """目前不能建立決選（投票尚未結束，或沒有同票的職位）"""


def create_runoffs(conn) -> List[str]:
    """
    為所有 TIE（同票待決）的職位建立決選投票，回傳新建的決選職位名稱。

    - 決選職位只包含同票的候選人，例如「社長（決選）」
    - 進入下一輪：本輪的簽到／投票時間紀錄存進 vote_history，所有社員重設為「未簽到、未投票」，
      投票狀態回到「尚未開始」。全體社員都要重新簽到、拿新的投票碼再投一次
    - 本輪的選票全部保留，原本已確定的職位結果不受影響
    """
    res = tally(conn)
    if not res["can_runoff"]:
        raise CannotRunoff()
    by_id = {p["id"]: p for p in res["positions"]}
    rnd = res["round"]
    new_round = rnd + 1
    created = []

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT OR REPLACE INTO vote_history (round, student_id, name, checked_in_at, voted_at) "
            "SELECT ?, student_id, name, checked_in_at, voted_at FROM members", (rnd,),
        )
        conn.execute("UPDATE members SET voted_at = NULL, login_at = NULL, checked_in_at = NULL, "
                     "code_expired_at = NULL")
        for p in res["positions"]:
            if p["result"] != "tie" or p["has_runoff"]:
                continue
            # 找出最原本的職位名稱，並算出這是第幾次決選
            root, depth = p, 1
            while root.get("runoff_of") is not None:
                root, depth = by_id[root["runoff_of"]], depth + 1
            title = f"{root['title']}（決選）" if depth == 1 else f"{root['title']}（第{depth}次決選）"
            sort_order = conn.execute("SELECT sort_order FROM positions WHERE id = ?",
                                      (p["id"],)).fetchone()[0]
            pid = conn.execute(
                "INSERT INTO positions (title, sort_order, round, runoff_of) VALUES (?, ?, ?, ?)",
                (title, sort_order, new_round, p["id"]),
            ).lastrowid
            for c in p["candidates"]:
                if c["leading"]:  # 同票的最高票候選人
                    intro, prio = conn.execute("SELECT intro, priority FROM candidates WHERE id = ?",
                                               (c["id"],)).fetchone()
                    conn.execute("INSERT INTO candidates (position_id, name, intro, priority) VALUES (?, ?, ?, ?)",
                                 (pid, c["name"], intro, prio))
            created.append(title)
        for key, value in (("round", str(new_round)), ("status", "pending"), ("opened_at", ""),
                           ("closed_at", ""), ("ends_at", ""), ("snapshot_json", ""),
                           ("snapshot_at", ""), ("snapshot_ballots", "")):
            set_setting(conn, key, value)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return created


class ResetNotAllowed(Exception):
    """投票進行中不能重設"""


def database_file(conn) -> str:
    for r in conn.execute("PRAGMA database_list"):
        if r[1] == "main":
            return r[2] or ""
    return ""


def backup_database(conn) -> str:
    """把整個資料庫備份到資料庫旁邊的 backups 資料夾，回傳備份檔路徑。"""
    import os
    src = database_file(conn)
    folder = os.path.join(os.path.dirname(os.path.abspath(src)) if src else os.getcwd(), "backups")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"election_{clock.now().strftime('%Y%m%d_%H%M%S')}.db")
    dest = sqlite3.connect(path)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    return path


def reset_election(conn) -> str:
    """
    重設選舉，準備下一次投票（或重新測試）。重設前會先自動備份，回傳備份檔路徑。

    清除：簽到、投票時間紀錄、所有選票、各輪紀錄、決選職位、登入狀態、投票碼（全部作廢）
    保留：社員名冊、職位與候選人、推薦設定（重新解鎖可修改）、後台設定（時限、公布方式等）
    """
    if current_status(conn) == "open":
        raise ResetNotAllowed()
    backup = backup_database(conn)
    dead = generate_password_hash(secrets.token_hex(16))
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM ballot_items")
        conn.execute("DELETE FROM ballots")
        conn.execute("DELETE FROM vote_history")
        conn.execute("DELETE FROM candidates WHERE position_id IN "
                     "(SELECT id FROM positions WHERE runoff_of IS NOT NULL)")
        conn.execute("DELETE FROM positions WHERE runoff_of IS NOT NULL")
        conn.execute("UPDATE members SET voted_at = NULL, checked_in_at = NULL, login_at = NULL, "
                     "code_expired_at = NULL, code_hash = ?", (dead,))
        for key, value in (("status", "pending"), ("round", "1"), ("opened_at", ""), ("closed_at", ""),
                           ("ends_at", ""), ("snapshot_json", ""), ("snapshot_at", ""),
                           ("snapshot_ballots", ""), ("codes_invalidated_at", clock.now_iso())):
            set_setting(conn, key, value)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    codesfile.mark_all(conn, codesfile.VOID_RESET)
    return backup


def vote_log(conn) -> List[sqlite3.Row]:
    """本輪簽到與投票時間紀錄：誰在何時簽到、何時投票（不含投給誰）。"""
    return conn.execute(
        "SELECT student_id, name, checked_in_at, voted_at FROM members "
        "ORDER BY voted_at IS NULL, voted_at, student_id"
    ).fetchall()


def vote_history(conn) -> List[sqlite3.Row]:
    """之前各輪（決選前）的簽到與投票時間紀錄。"""
    return conn.execute(
        "SELECT round, student_id, name, checked_in_at, voted_at FROM vote_history "
        "ORDER BY round, voted_at IS NULL, voted_at, student_id"
    ).fetchall()
