import re
import threading
from datetime import datetime

import pytest

from election import create_app, db


@pytest.fixture
def setup(tmp_path):
    path = str(tmp_path / "test.db")
    app = create_app({"DATABASE": path, "TESTING": True, "ADMIN_PASSWORD": "admin123"})
    conn = db.connect(path)
    p1 = db.add_position(conn, "社長")
    c1 = db.add_candidate(conn, p1, "甲")
    c2 = db.add_candidate(conn, p1, "乙")
    p2 = db.add_position(conn, "副社長")
    c3 = db.add_candidate(conn, p2, "丙")
    codes = {sid: db.add_member(conn, sid, f"社員{sid}") for sid in ["A1", "A2", "A3"]}
    db.open_election(conn)
    return {"app": app, "conn": conn, "path": path, "codes": codes,
            "p1": p1, "p2": p2, "c1": c1, "c2": c2, "c3": c3}


def csrf(client, url="/"):
    html = client.get(url).get_data(as_text=True)
    return re.search(r'name="_csrf" value="([0-9a-f]+)"', html).group(1)


def login(client, sid, code):
    return client.post("/login", data={"student_id": sid, "code": code, "_csrf": csrf(client)},
                       follow_redirects=True)


# ---------------------------------------------------------------- 1. 身分驗證
def test_wrong_code_rejected(setup):
    c = setup["app"].test_client()
    r = login(c, "A1", "WRONGCOD")
    assert "學號或投票碼錯誤" in r.get_data(as_text=True)
    assert c.get("/vote").status_code == 302  # 沒登入不能進投票頁


def test_non_member_rejected(setup):
    c = setup["app"].test_client()
    r = login(c, "NOBODY", setup["codes"]["A1"])
    assert "學號或投票碼錯誤" in r.get_data(as_text=True)


def test_codes_not_stored_in_plaintext(setup):
    for sid, code in setup["codes"].items():
        h = setup["conn"].execute("SELECT code_hash FROM members WHERE student_id=?", (sid,)).fetchone()[0]
        assert code not in h


def test_code_is_case_insensitive(setup):
    c = setup["app"].test_client()
    r = login(c, "A1", setup["codes"]["A1"].lower())
    assert "選票" in r.get_data(as_text=True)


def test_cannot_login_when_not_open(setup):
    c = setup["app"].test_client()
    token = csrf(c)  # 頁面還開著時拿到表單，之後投票才被關閉
    db.close_election(setup["conn"])
    r = c.post("/login", data={"student_id": "A1", "code": setup["codes"]["A1"], "_csrf": token},
               follow_redirects=True)
    assert "目前不在投票時間" in r.get_data(as_text=True)


def test_csrf_required(setup):
    c = setup["app"].test_client()
    r = c.post("/login", data={"student_id": "A1", "code": setup["codes"]["A1"]})
    assert r.status_code == 400


# ---------------------------------------------------------------- 2. 無記名
def test_ballot_has_no_link_to_voter(setup):
    s = setup
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    cols = {r[1] for t in ("ballots", "ballot_items")
            for r in s["conn"].execute(f"PRAGMA table_info({t})")}
    assert cols == {"ballot_id", "position_id", "candidate_id"}  # 沒有學號、沒有時間
    ballot_id = s["conn"].execute("SELECT ballot_id FROM ballots").fetchone()[0]
    dump = "\n".join(s["conn"].iterdump())
    # 選票 ID 不會出現在任何跟社員相關的資料列
    member_rows = [l for l in dump.splitlines() if "members" in l]
    assert not any(ballot_id in l for l in member_rows)


def test_ballot_order_does_not_follow_vote_order(setup):
    """選票的儲存順序是依隨機 ID，而不是投票先後，無法用順序對應到投票者。"""
    s = setup
    conn = s["conn"]
    for i in range(40):
        db.add_member(conn, f"X{i:02d}", "x", code="AAAAAAAA")

    for i in range(40):
        db.cast_vote(conn, f"X{i:02d}", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    stored = [r[0] for r in conn.execute("SELECT ballot_id FROM ballots")]
    assert stored == sorted(stored)  # 依隨機 ID 排序


def test_session_cleared_after_vote(setup):
    s = setup
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    r = c.post("/vote", data={f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": "abstain",
                              "_csrf": csrf(c, "/vote")})
    assert "投票完成" in r.get_data(as_text=True)
    with c.session_transaction() as sess:
        assert "voter" not in sess


# ---------------------------------------------------------------- 3. 防重複投票
def test_cannot_vote_twice(setup):
    s = setup
    choices = {s["p1"]: s["c1"], s["p2"]: s["c3"]}
    db.cast_vote(s["conn"], "A1", choices)
    with pytest.raises(db.AlreadyVoted):
        db.cast_vote(s["conn"], "A1", choices)
    assert db.tally(s["conn"])["ballots"] == 1


def test_cannot_login_again_after_voting(setup):
    s = setup
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    c = s["app"].test_client()
    r = login(c, "A1", s["codes"]["A1"])
    assert "每人只能投一次" in r.get_data(as_text=True)


def test_two_tabs_same_person(setup):
    """同一人開兩個分頁都登入，第二次送出會被擋下。"""
    s = setup
    tabs = [s["app"].test_client() for _ in range(2)]
    for t in tabs:
        login(t, "A1", s["codes"]["A1"])
    form = {f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": s["c3"]}
    tokens = [csrf(t, "/vote") for t in tabs]
    r1 = tabs[0].post("/vote", data={**form, "_csrf": tokens[0]})
    r2 = tabs[1].post("/vote", data={**form, "_csrf": tokens[1]}, follow_redirects=True)
    assert "投票完成" in r1.get_data(as_text=True)
    assert "每人只能投一次" in r2.get_data(as_text=True)
    assert db.tally(s["conn"])["ballots"] == 1


def test_concurrent_double_vote(setup):
    """20 個執行緒同時用同一個身分投票，只能有 1 票成功。"""
    s = setup
    results = []
    barrier = threading.Barrier(20)

    def worker():
        conn = db.connect(s["path"])
        barrier.wait()
        try:
            db.cast_vote(conn, "A2", {s["p1"]: s["c2"], s["p2"]: s["c3"]})
            results.append("ok")
        except db.AlreadyVoted:
            results.append("dup")
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert results.count("ok") == 1 and results.count("dup") == 19
    r = db.tally(s["conn"])
    assert r["ballots"] == 1 and r["voted"] == 1 and r["consistent"]


def test_invalid_candidate_rejected_and_not_marked_voted(setup):
    s = setup
    with pytest.raises(db.InvalidBallot):
        db.cast_vote(s["conn"], "A1", {s["p1"]: s["c3"], s["p2"]: s["c3"]})  # 丙不是社長候選人
    with pytest.raises(db.InvalidBallot):
        db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"]})  # 少一個職位
    assert db.get_member(s["conn"], "A1")["voted_at"] is None  # 失敗不會被標記成已投票


def test_vote_after_close_rejected(setup):
    s = setup
    db.close_election(s["conn"])
    with pytest.raises(db.ElectionNotOpen):
        db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})


# ---------------------------------------------------------------- 4/5. 即時開票 / 看板
def test_tally_and_api(setup):
    s = setup
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    db.cast_vote(s["conn"], "A2", {s["p1"]: s["c1"], s["p2"]: None})
    db.cast_vote(s["conn"], "A3", {s["p1"]: s["c2"], s["p2"]: s["c3"]})
    data = s["app"].test_client().get("/api/results").get_json()
    assert data["voted"] == 3 and data["total_members"] == 3 and data["turnout"] == 100.0
    president = data["positions"][0]
    assert [(c["name"], c["votes"], c["leading"]) for c in president["candidates"]] == \
           [("甲", 2, True), ("乙", 1, False)]
    assert data["positions"][1]["abstain"] == 1
    assert data["consistent"]


def test_board_page_loads(setup):
    r = setup["app"].test_client().get("/board")
    assert r.status_code == 200 and "即時開票看板" in r.get_data(as_text=True)


# ---------------------------------------------------------------- 6. 時鐘 / 投票時間
def test_voted_at_recorded_in_taipei_time(setup):
    s = setup
    voted_at = db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    assert voted_at.endswith("+08:00")
    datetime.strptime(voted_at[:23], "%Y-%m-%dT%H:%M:%S.%f")
    assert db.get_member(s["conn"], "A1")["voted_at"] == voted_at


def test_admin_vote_log(setup):
    s = setup
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    c = s["app"].test_client()
    assert c.get("/admin").status_code == 302  # 未登入
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    csv_text = c.get("/admin/vote_log.csv").get_data(as_text=True)
    assert "A1" in csv_text and "未投票" in csv_text
    assert "甲" not in csv_text  # 時間紀錄不含投票內容


def test_admin_wrong_password(setup):
    c = setup["app"].test_client()
    r = c.post("/admin/login", data={"password": "nope", "_csrf": csrf(c, "/admin/login")})
    assert "密碼錯誤" in r.get_data(as_text=True)
    assert c.get("/admin").status_code == 302
