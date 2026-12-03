"""資料庫存取層：投票的核心邏輯（無記名、防重複投票）都在這裡。"""
from __future__ import annotations  # 讓 Python 3.7 也能使用新式型別標註

import secrets
import sqlite3
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash

from . import clock

SCHEMA = Path(__file__).with_name("schema.sql")

# 投票碼字元：去掉容易看錯的 0/O、1/I/L
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
_DUMMY_HASH = generate_password_hash("not-a-real-code")


class AlreadyVoted(Exception):
    """此社員已經投過票"""


class ElectionNotOpen(Exception):
    """選舉尚未開始或已經結束"""


class InvalidBallot(Exception):
    """選票內容不合法（例如選了不屬於該職位的候選人）"""


def connect(path: str) -> sqlite3.Connection:
    # isolation_level=None → 自己用 BEGIN / COMMIT 控制交易
    conn = sqlite3.connect(path, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 設定 / 狀態
def get_setting(conn, key: str) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else ""


def set_setting(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (key, value),
    )


def open_election(conn) -> None:
    set_setting(conn, "status", "open")
    set_setting(conn, "opened_at", clock.now_iso())
    set_setting(conn, "closed_at", "")


def close_election(conn) -> None:
    set_setting(conn, "status", "closed")
    set_setting(conn, "closed_at", clock.now_iso())


# ---------------------------------------------------------------- 社員 / 身分驗證
def generate_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def add_member(conn, student_id: str, name: str, code: str | None = None) -> str:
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
        "UPDATE members SET code_hash = ? WHERE student_id = ?",
        (generate_password_hash(code), student_id),
    )
    if cur.rowcount == 0:
        raise KeyError(student_id)
    return code


def verify_member(conn, student_id: str, code: str):
    """身分驗證：學號 + 投票碼都正確才回傳社員資料，否則回傳 None。"""
    row = conn.execute(
        "SELECT student_id, name, code_hash, voted_at FROM members WHERE student_id = ?",
        (student_id.strip(),),
    ).fetchone()
    # 學號不存在時也跑一次雜湊比對，避免用回應時間猜出哪些學號存在
    ok = check_password_hash(row["code_hash"] if row else _DUMMY_HASH, code.strip().upper())
    return row if (row and ok) else None


def get_member(conn, student_id: str):
    return conn.execute(
        "SELECT student_id, name, voted_at FROM members WHERE student_id = ?", (student_id,)
    ).fetchone()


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


def get_ballot_form(conn) -> list[dict]:
    """回傳 [{id, title, candidates:[{id,name,intro}]}]，給投票頁面使用。"""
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


# ---------------------------------------------------------------- 投票（核心）
def cast_vote(conn, student_id: str, choices: dict[int, int | None]) -> str:
    """
    投票。choices = {職位ID: 候選人ID 或 None(棄權)}，必須涵蓋每個職位。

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
        if get_setting(conn, "status") != "open":
            raise ElectionNotOpen()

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


# ---------------------------------------------------------------- 開票 / 統計
def tally(conn) -> dict:
    """即時開票：回傳投票率與各職位得票。"""
    total = conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    voted = conn.execute("SELECT COUNT(*) FROM members WHERE voted_at IS NOT NULL").fetchone()[0]
    ballots = conn.execute("SELECT COUNT(*) FROM ballots").fetchone()[0]

    positions = []
    for p in get_ballot_form(conn):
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
        positions.append({"id": p["id"], "title": p["title"], "candidates": cands, "abstain": abstain})

    return {
        "title": get_setting(conn, "title"),
        "status": get_setting(conn, "status"),
        "opened_at": get_setting(conn, "opened_at"),
        "closed_at": get_setting(conn, "closed_at"),
        "total_members": total,
        "voted": voted,
        "ballots": ballots,
        "consistent": voted == ballots,  # 已投票人數必須等於選票數，否則代表資料異常
        "turnout": round(voted / total * 100, 1) if total else 0.0,
        "positions": positions,
        "server_time": clock.now_iso(),
    }


def vote_log(conn) -> list[sqlite3.Row]:
    """投票時間紀錄：誰在何時投票（不含投給誰）。"""
    return conn.execute(
        "SELECT student_id, name, voted_at FROM members "
        "ORDER BY voted_at IS NULL, voted_at, student_id"
    ).fetchall()
