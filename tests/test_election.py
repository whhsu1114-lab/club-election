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
    r = c.post("/login", data={"student_id": "A1", "code": setup["codes"]["A1"]},
               headers={"Referer": "http://localhost/"}, follow_redirects=True)
    assert "頁面已過期" in r.get_data(as_text=True)
    with c.session_transaction() as sess:
        assert "voter" not in sess          # 沒有登入成功


def test_stale_admin_form_redirects_back(setup):
    c = setup["app"].test_client()
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    r = c.post("/admin/reissue", data={"student_id": "A1", "_csrf": "stale"},
               headers={"Referer": "http://localhost/admin/checkin"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/admin/checkin")


def test_secret_key_survives_restart(setup):
    """重新啟動（重新建立 app）後鑰匙相同，原本打開的頁面不會失效。"""
    again = create_app({"DATABASE": setup["path"], "TESTING": True, "ADMIN_PASSWORD": "admin123"})
    assert again.config["SECRET_KEY"] == setup["app"].config["SECRET_KEY"]
    c = setup["app"].test_client()
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    token = csrf(c, "/admin/checkin")
    cookie = c.get_cookie("session") if hasattr(c, "get_cookie") else None
    c2 = again.test_client()
    if cookie is not None:
        c2.set_cookie("session", cookie.value)
    else:
        for ck in c.cookie_jar:
            c2.cookie_jar.set_cookie(ck)
    r = c2.post("/admin/reissue", data={"student_id": "A1", "_csrf": token}, follow_redirects=True)
    assert "new-code-value" in r.get_data(as_text=True)


# ---------------------------------------------------------------- 2. 無記名
def test_ballot_has_no_link_to_voter(setup):
    s = setup
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    cols = {r[1] for t in ("ballots", "ballot_items")
            for r in s["conn"].execute(f"PRAGMA table_info({t})")}
    assert cols == {"ballot_id", "position_id", "candidate_id", "round"}  # 沒有學號、沒有時間（round 只是第幾輪，同輪每張票都一樣）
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
    r = c.post("/vote", follow_redirects=True, data={f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": "abstain",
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
    r1 = tabs[0].post("/vote", follow_redirects=True, data={**form, "_csrf": tokens[0]})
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
    assert data["results_hidden"]                       # 投票中不公開票數
    db.close_election(s["conn"])                        # 結束後立即開票
    data = s["app"].test_client().get("/api/results").get_json()
    assert not data["results_hidden"]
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


# ---------------------------------------------------------------- 新功能 1：現場簽到（防冒名）
def test_checkin_required_blocks_login_and_vote(setup):
    s = setup
    db.set_setting(s["conn"], "require_checkin", "1")
    c = s["app"].test_client()
    r = login(c, "A1", s["codes"]["A1"])
    assert "請先到現場簽到處" in r.get_data(as_text=True)
    with pytest.raises(db.NotCheckedIn):
        db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    assert db.get_member(s["conn"], "A1")["voted_at"] is None

    db.check_in(s["conn"], "A1")
    r = login(c, "A1", s["codes"]["A1"])
    assert "選票" in r.get_data(as_text=True)


def test_checkin_page(setup):
    s = setup
    c = s["app"].test_client()
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    r = c.post("/admin/checkin", data={"student_id": "A2", "_csrf": csrf(c, "/admin/checkin")},
               follow_redirects=True)
    assert "簽到完成" in r.get_data(as_text=True)
    assert re.search(r'class="new-code-value">([A-Z0-9]{8})<', r.get_data(as_text=True))
    assert db.get_member(s["conn"], "A2")["checked_in_at"]
    r = c.post("/admin/checkin", data={"student_id": "NOPE", "_csrf": csrf(c, "/admin/checkin")},
               follow_redirects=True)
    assert "名冊裡沒有學號" in r.get_data(as_text=True)


def test_old_database_is_upgraded(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE members (student_id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                "code_hash TEXT NOT NULL, voted_at TEXT)")
    old.commit(); old.close()
    conn = db.connect(path)
    db.init_db(conn)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(members)")}
    assert "checked_in_at" in cols


# ---------------------------------------------------------------- 新功能 3：倒數 / 自動截止
def test_deadline_auto_closes(setup):
    s = setup
    db.open_election(s["conn"], minutes=30)
    assert db.current_status(s["conn"]) == "open"
    db.set_setting(s["conn"], "ends_at", "2000-01-01T00:00:00.000+08:00")  # 模擬時間已到
    with pytest.raises(db.ElectionNotOpen):
        db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    assert db.current_status(s["conn"]) == "closed"
    assert db.get_member(s["conn"], "A1")["voted_at"] is None
    assert s["app"].test_client().get("/api/status").get_json()["status"] == "closed"


def test_extend_deadline(setup):
    s = setup
    db.open_election(s["conn"], minutes=1)
    before = db.get_setting(s["conn"], "ends_at")
    db.extend_election(s["conn"], 5)
    after = db.get_setting(s["conn"], "ends_at")
    assert after > before
    data = s["app"].test_client().get("/api/status").get_json()
    assert data["status"] == "open" and data["ends_at"] == after


def test_admin_open_with_minutes(setup):
    s = setup
    db.close_election(s["conn"])
    c = s["app"].test_client()
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    c.post("/admin/status", data={"action": "open", "minutes": "15", "_csrf": csrf(c, "/admin")})
    assert db.current_status(s["conn"]) == "open"
    assert db.get_setting(s["conn"], "ends_at") > db.clock.now_iso()
    assert "投票剩餘" in c.get("/").get_data(as_text=True)


# ---------------------------------------------------------------- 新功能 2：當選 / 遞補
def _pos(title, *cands):
    cs = sorted([{"name": n, "votes": v} for n, v in cands], key=lambda c: -c["votes"])
    return {"title": title, "candidates": cs}


def test_substitution_fills_vacancy_with_top_loser():
    ps = [_pos("社長", ("甲", 30), ("乙", 25)),
          _pos("副社長", ("丙", 20), ("丁", 28)),
          _pos("公關"),                      # 無人參選
          _pos("美宣")]                      # 無人參選
    db._decide_results(ps)
    assert (ps[0]["result"], ps[0]["winner"]) == ("elected", "甲")
    assert ps[1]["winner"] == "丁"
    # 落選者：乙 25 票、丙 20 票 → 公關先由乙遞補，美宣由丙遞補
    assert (ps[2]["winner"], ps[2]["substitute"], ps[2]["substitute_from"]) == ("乙", True, "社長")
    assert (ps[3]["winner"], ps[3]["substitute_from"]) == ("丙", "副社長")


def test_substitution_tie_and_no_votes():
    ps = [_pos("社長", ("甲", 10), ("乙", 10)),   # 同票 → 不自動決定，也不列入遞補
          _pos("總務", ("丙", 0)),                 # 無人得票 → 視為空缺
          _pos("副社長", ("丁", 8), ("戊", 3)),
          _pos("公關")]
    db._decide_results(ps)
    assert ps[0]["result"] == "tie" and ps[0]["winner"] is None
    assert (ps[1]["winner"], ps[1]["substitute"]) == ("戊", True)  # 唯一可遞補的人
    assert ps[3]["result"] == "vacant"                              # 沒人可遞補 → 從缺


def test_elected_person_not_used_as_substitute():
    ps = [_pos("社長", ("甲", 10), ("乙", 9)),
          _pos("副社長", ("乙", 12)),     # 乙在副社長當選，就不能再遞補
          _pos("公關")]
    db._decide_results(ps)
    assert ps[1]["winner"] == "乙"
    assert ps[2]["result"] == "vacant"


def test_empty_position_not_on_ballot_but_in_results(setup):
    s = setup
    empty = db.add_position(s["conn"], "公關", 9)
    assert empty not in [p["id"] for p in db.get_ballot_form(s["conn"])]
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    db.cast_vote(s["conn"], "A2", {s["p1"]: s["c2"], s["p2"]: s["c3"]})
    db.cast_vote(s["conn"], "A3", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    res = db.tally(s["conn"])
    pr = {p["title"]: p for p in res["positions"]}
    assert pr["社長"]["winner"] == "甲"
    assert pr["公關"]["no_candidates"] and pr["公關"]["winner"] == "乙" and pr["公關"]["substitute"]


# ---------------------------------------------------------------- 新功能 4：個人投票時限
def _age_login(conn, sid, minutes):
    """把某人的登入時間往前調，模擬已經過了幾分鐘。"""
    from datetime import timedelta
    t = (db.clock.now() - timedelta(minutes=minutes)).isoformat(timespec="milliseconds")
    conn.execute("UPDATE members SET login_at = ? WHERE student_id = ?", (t, sid))
    return t


def _vote_form(s, c):
    return {f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": s["c3"], "_csrf": csrf(c, "/vote")}


def test_default_limit_is_5_minutes_and_shown(setup):
    s = setup
    assert db.vote_time_limit(s["conn"]) == 5
    c = s["app"].test_client()
    html = login(c, "A1", s["codes"]["A1"]).get_data(as_text=True)
    assert "personal-timer" in html and "超過 5 分鐘未送出" in html
    login_at = db.get_member(s["conn"], "A1")["login_at"]
    assert db.login_deadline(s["conn"], login_at) > login_at


def test_timeout_kicks_out_and_invalidates_code(setup):
    s = setup
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    form = _vote_form(s, c)
    with c.session_transaction() as sess:
        sess["login_at"] = _age_login(s["conn"], "A1", 6)   # 已經過了 6 分鐘

    r = c.post("/vote", data=form, follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "投票碼已作廢" in html and "選票" not in html.split("<main")[1].split("</h1>")[0]
    m = db.get_member(s["conn"], "A1")
    assert m["voted_at"] is None and m["code_expired_at"] and m["login_at"] is None
    assert db.tally(s["conn"])["ballots"] == 0

    # 舊的投票碼不能再登入
    r = login(s["app"].test_client(), "A1", s["codes"]["A1"])
    assert "投票碼已作廢" in r.get_data(as_text=True)


def test_timeout_page_redirects(setup):
    s = setup
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    assert c.get("/vote/timeout").headers["Location"].endswith("/vote")   # 還沒逾時
    with c.session_transaction() as sess:
        sess["login_at"] = _age_login(s["conn"], "A1", 5.1)
    r = c.get("/vote/timeout", follow_redirects=True)
    assert "投票碼已作廢" in r.get_data(as_text=True)


def test_sweep_expires_codes_of_people_who_left(setup):
    """登入後直接關掉瀏覽器離開，時間到也會被作廢。"""
    s = setup
    login(s["app"].test_client(), "A2", s["codes"]["A2"])
    _age_login(s["conn"], "A2", 10)
    s["app"].test_client().get("/board")          # 任何人連線都會觸發檢查
    assert db.get_member(s["conn"], "A2")["code_expired_at"]


def test_relogin_does_not_reset_timer(setup):
    s = setup
    login(s["app"].test_client(), "A1", s["codes"]["A1"])
    first = _age_login(s["conn"], "A1", 3)
    login(s["app"].test_client(), "A1", s["codes"]["A1"])    # 換裝置再登入
    assert db.get_member(s["conn"], "A1")["login_at"] == first


def test_reissue_code_lets_voter_vote_again(setup):
    s = setup
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    _age_login(s["conn"], "A1", 6)
    db.expire_stale_logins(s["conn"])

    admin = s["app"].test_client()
    admin.post("/admin/login", data={"password": "admin123", "_csrf": csrf(admin, "/admin/login")})
    html = admin.get("/admin/checkin").get_data(as_text=True)
    assert "逾時待補發" in html and "A1" in html
    r = admin.post("/admin/reissue", data={"student_id": "A1", "_csrf": csrf(admin, "/admin/checkin")},
                   follow_redirects=True)
    new_code = re.search(r'class="new-code-value">([A-Z0-9]{8})<', r.get_data(as_text=True)).group(1)
    assert new_code != s["codes"]["A1"]

    v = s["app"].test_client()
    login(v, "A1", new_code)
    r = v.post("/vote", follow_redirects=True, data=_vote_form(s, v))
    assert "投票完成" in r.get_data(as_text=True)


def test_cast_vote_rejects_expired_login(setup):
    s = setup
    login(s["app"].test_client(), "A3", s["codes"]["A3"])
    _age_login(s["conn"], "A3", 7)
    with pytest.raises(db.LoginExpired):
        db.cast_vote(s["conn"], "A3", {s["p1"]: s["c1"], s["p2"]: s["c3"]})


def test_limit_zero_means_unlimited(setup):
    s = setup
    db.set_setting(s["conn"], "vote_time_limit", "0")
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    form = _vote_form(s, c)
    with c.session_transaction() as sess:
        sess["login_at"] = _age_login(s["conn"], "A1", 60)
    assert "投票完成" in c.post("/vote", follow_redirects=True, data=form).get_data(as_text=True)


# ---------------------------------------------------------------- 新功能 5：投票結束全部投票碼作廢
def test_close_invalidates_all_codes(setup):
    s = setup
    db.close_election(s["conn"])
    db.open_election(s["conn"])          # 就算再開放投票，舊投票碼也不能用
    for sid, code in s["codes"].items():
        assert db.verify_member(s["conn"], sid, code) is None
    r = login(s["app"].test_client(), "A1", s["codes"]["A1"])
    assert "學號或投票碼錯誤" in r.get_data(as_text=True)


def test_auto_close_invalidates_all_codes(setup):
    s = setup
    db.open_election(s["conn"], minutes=30)
    db.set_setting(s["conn"], "ends_at", "2000-01-01T00:00:00.000+08:00")
    assert db.current_status(s["conn"]) == "closed"
    assert db.codes_invalidated(s["conn"])
    assert db.verify_member(s["conn"], "A2", s["codes"]["A2"]) is None


def test_regenerate_codes_via_admin(setup):
    s = setup
    db.close_election(s["conn"])
    c = s["app"].test_client()
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    html = c.get("/admin").get_data(as_text=True)
    assert "全部社員的投票碼已自動作廢" in html
    r = c.post("/admin/new_codes", data={"_csrf": csrf(c, "/admin")}, follow_redirects=True)
    assert "已替 3 位社員產生新投票碼" in r.get_data(as_text=True)
    new = _read_codes(s)
    assert set(new) == {"A1", "A2", "A3"}
    assert not db.codes_invalidated(s["conn"])
    db.open_election(s["conn"])
    v = s["app"].test_client()
    assert "選票" in login(v, "A1", new["A1"]).get_data(as_text=True)
    assert "已自動作廢" not in c.get("/admin").get_data(as_text=True)



# ---------------------------------------------------------------- 新功能 6：投票碼 Excel 檔自動更新
from election import codesfile  # noqa: E402


def _read_codes(s):
    import csv
    with open(codesfile.codes_path(s["conn"]), encoding="utf-8-sig", newline="") as f:
        return {r["student_id"]: r["code"] for r in csv.DictReader(f)}


def test_codes_file_lives_next_to_database(setup):
    import os
    assert os.path.dirname(codesfile.codes_path(setup["conn"])) == os.path.dirname(setup["path"])


def test_reissue_updates_codes_file(setup):
    s = setup
    code = db.reset_code(s["conn"], "A2")
    assert _read_codes(s)["A2"] == code
    assert db.verify_member(s["conn"], "A2", _read_codes(s)["A2"]) is not None


def test_timeout_marks_code_void_in_file(setup):
    from datetime import timedelta
    s = setup
    db.reset_code(s["conn"], "A1")
    db.reset_code(s["conn"], "A3")
    t = (db.clock.now() - timedelta(minutes=9)).isoformat(timespec="milliseconds")
    s["conn"].execute("UPDATE members SET login_at = ? WHERE student_id = 'A1'", (t,))
    db.expire_stale_logins(s["conn"])
    codes = _read_codes(s)
    assert codes["A1"] == codesfile.VOID_TIMEOUT
    assert codes["A3"] != codesfile.VOID_TIMEOUT   # 其他人不受影響


def test_close_marks_all_void_and_regenerate_refills(setup):
    s = setup
    db.close_election(s["conn"])
    assert set(_read_codes(s).values()) == {codesfile.VOID_CLOSED}
    db.regenerate_all_codes(s["conn"])
    for sid, code in _read_codes(s).items():
        assert db.verify_member(s["conn"], sid, code) is not None   # 檔案裡的碼就是有效的碼


def test_file_locked_by_excel_falls_back_to_backup(setup, monkeypatch):
    import builtins, os
    s = setup
    target = codesfile.codes_path(s["conn"])
    real_open = builtins.open

    def fake_open(path, mode="r", *a, **k):
        if str(path) == target and "w" in mode:
            raise PermissionError("locked by Excel")
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr(builtins, "open", fake_open)
    code = db.reset_code(s["conn"], "A1")
    monkeypatch.setattr(builtins, "open", real_open)
    assert not codesfile.LAST["ok"] and "Excel" in codesfile.LAST["message"]
    backup = codesfile.LAST["path"]
    assert os.path.basename(backup).startswith("codes_備份_")
    with open(backup, encoding="utf-8-sig") as f:
        assert code in f.read()
    codesfile.LAST.update(ok=True, message="")


def test_reads_big5_file_saved_by_excel(setup):
    """使用者用 Excel 存檔後可能變成 Big5 編碼，系統仍要能讀取並更新。"""
    s = setup
    with open(codesfile.codes_path(s["conn"]), "w", encoding="cp950", newline="") as f:
        f.write("student_id,name,code,updated_at\r\nA1,社員A1,OLD,\r\nA2,社員A2,OLD,\r\n")
    code = db.reset_code(s["conn"], "A1")
    codes = _read_codes(s)
    assert codes["A1"] == code and codes["A2"] == "OLD"



# ---------------------------------------------------------------- 新功能 7：簽到時直接產生投票碼
def _admin(s):
    c = s["app"].test_client()
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    return c


def _checkin(c, sid):
    r = c.post("/admin/checkin", data={"student_id": sid, "_csrf": csrf(c, "/admin/checkin")},
               follow_redirects=True)
    m = re.search(r'class="new-code-value">([A-Z0-9]{8})<', r.get_data(as_text=True))
    return (m.group(1) if m else None), r.get_data(as_text=True)


def test_checkin_generates_working_code(setup):
    s = setup
    db.set_setting(s["conn"], "require_checkin", "1")
    code, html = _checkin(_admin(s), "A1")
    assert code and "簽到完成，投票碼" in html
    assert db.verify_member(s["conn"], "A1", s["codes"]["A1"]) is None     # 原本預設的投票碼作廢
    assert codesfile_codes(s)["A1"] == code                                 # Excel 檔同步更新
    v = s["app"].test_client()
    login(v, "A1", code)
    r = v.post("/vote", follow_redirects=True, data={f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": s["c3"],
                              "_csrf": csrf(v, "/vote")})
    assert "投票完成" in r.get_data(as_text=True)


def test_checkin_again_gives_new_code(setup):
    s = setup
    c = _admin(s)
    first, _ = _checkin(c, "A2")
    second, html = _checkin(c, "A2")
    assert second and second != first and "重新簽到" in html
    assert db.verify_member(s["conn"], "A2", first) is None
    assert db.verify_member(s["conn"], "A2", second) is not None


def test_checkin_after_voting_gives_no_code(setup):
    s = setup
    db.cast_vote(s["conn"], "A3", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    code, html = _checkin(_admin(s), "A3")
    assert code is None and "投過票" in html


def codesfile_codes(s):
    return _read_codes(s)


# ---------------------------------------------------------------- 新功能 8：同票 TIE 與決選（Run-off）
def _tie_round1(s):
    """社長：甲 1 票、乙 1 票（同票）；副社長：丙 2 票（確定當選）"""
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    db.cast_vote(s["conn"], "A2", {s["p1"]: s["c2"], s["p2"]: s["c3"]})
    db.cast_vote(s["conn"], "A3", {s["p1"]: None, s["p2"]: None})


def _by_title(res):
    return {p["title"]: p for p in res["positions"]}


def test_tie_is_marked_not_assigned(setup):
    s = setup
    _tie_round1(s)
    res = db.tally(s["conn"])
    pres = _by_title(res)["社長"]
    assert pres["result"] == "tie" and pres["winner"] is None
    assert sorted(pres["tied"]) == ["乙", "甲"]
    assert not any(c["elected"] for c in pres["candidates"])     # 沒有任何人被指定當選
    assert res["unresolved_ties"] == ["社長"]
    assert not res["can_runoff"]                                  # 投票還沒結束不能建立決選
    with pytest.raises(db.CannotRunoff):
        db.create_runoffs(s["conn"])
    db.close_election(s["conn"])
    assert db.tally(s["conn"])["can_runoff"]


def test_create_runoff(setup):
    s = setup
    _tie_round1(s)
    db.close_election(s["conn"])
    assert db.create_runoffs(s["conn"]) == ["社長（決選）"]
    conn = s["conn"]
    assert db.current_round(conn) == 2 and db.current_status(conn) == "pending"
    form = db.get_ballot_form(conn)
    assert [p["title"] for p in form] == ["社長（決選）"]              # 選票上只有同票職位
    assert sorted(c["name"] for c in form[0]["candidates"]) == ["乙", "甲"]
    assert all(m["voted_at"] is None for m in db.vote_log(conn))      # 全體可重新投票
    assert len(db.vote_history(conn)) == 3                            # 第 1 輪紀錄保留
    res = db.tally(conn)
    assert res["ballots"] == 0 and res["consistent"]
    p = _by_title(res)
    assert p["社長"]["result"] == "tie" and p["社長"]["has_runoff"]
    assert p["副社長"]["winner"] == "丙"                                # 已確定的結果不受影響


def test_runoff_decides_winner(setup):
    s = setup
    _tie_round1(s)
    db.close_election(s["conn"])
    db.create_runoffs(s["conn"])
    db.open_election(s["conn"])
    form = db.get_ballot_form(s["conn"])[0]
    yi = next(c["id"] for c in form["candidates"] if c["name"] == "乙")
    jia = next(c["id"] for c in form["candidates"] if c["name"] == "甲")
    db.cast_vote(s["conn"], "A1", {form["id"]: yi})
    db.cast_vote(s["conn"], "A2", {form["id"]: yi})
    db.cast_vote(s["conn"], "A3", {form["id"]: jia})
    with pytest.raises(db.InvalidBallot):                     # 第 2 輪不能投第 1 輪的職位
        db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"]})
    res = db.tally(s["conn"])
    p = _by_title(res)
    assert (p["社長"]["result"], p["社長"]["winner"], p["社長"]["via_runoff"]) == ("elected", "乙", True)
    assert p["社長（決選）"]["winner"] == "乙"
    assert res["ballots"] == 3 and res["consistent"] and not res["unresolved_ties"]


def test_runoff_tie_again_creates_second_runoff(setup):
    s = setup
    _tie_round1(s)
    db.close_election(s["conn"])
    db.create_runoffs(s["conn"])
    db.open_election(s["conn"])
    form = db.get_ballot_form(s["conn"])[0]
    ids = [c["id"] for c in form["candidates"]]
    db.cast_vote(s["conn"], "A1", {form["id"]: ids[0]})
    db.cast_vote(s["conn"], "A2", {form["id"]: ids[1]})
    db.close_election(s["conn"])
    assert db.tally(s["conn"])["unresolved_ties"] == ["社長（決選）"]
    assert db.create_runoffs(s["conn"]) == ["社長（第2次決選）"]
    assert db.current_round(s["conn"]) == 3


def test_tie_candidates_join_substitute_pool_after_runoff(setup):
    s = setup
    db.add_position(s["conn"], "公關", 9)          # 無人參選
    _tie_round1(s)
    res = _by_title(db.tally(s["conn"]))
    assert res["公關"]["result"] == "vacant"         # TIE 未決前，同票者不能遞補
    db.close_election(s["conn"])
    db.create_runoffs(s["conn"])
    db.open_election(s["conn"])
    form = db.get_ballot_form(s["conn"])[0]
    jia = next(c["id"] for c in form["candidates"] if c["name"] == "甲")
    db.cast_vote(s["conn"], "A1", {form["id"]: jia})
    res = _by_title(db.tally(s["conn"]))
    assert res["社長"]["winner"] == "甲"
    assert (res["公關"]["winner"], res["公關"]["substitute"]) == ("乙", True)   # 決選落選者可遞補


def test_admin_runoff_flow_and_csv(setup):
    s = setup
    _tie_round1(s)
    db.close_election(s["conn"])
    c = _admin(s)
    html = c.get("/admin").get_data(as_text=True)
    assert "TIE 同票待決" in html and "建立決選投票（Run-off）" in html
    csv_text = c.get("/admin/results.csv").get_data(as_text=True)
    assert "TIE（同票待決）：需重新投票（Run-off）" in csv_text
    r = c.post("/admin/runoff", data={"_csrf": csrf(c, "/admin")}, follow_redirects=True)
    assert "已建立第 2 輪決選投票：社長（決選）" in r.get_data(as_text=True)
    assert "第 2 輪" in c.get("/admin").get_data(as_text=True)
    data = s["app"].test_client().get("/api/results").get_json()
    assert data["round"] == 2
    log_csv = c.get("/admin/vote_log.csv").get_data(as_text=True)
    assert log_csv.count("\n1,") == 3      # 第 1 輪紀錄仍在


def test_runoff_vote_page_through_web(setup):
    s = setup
    _tie_round1(s)
    db.close_election(s["conn"])
    db.create_runoffs(s["conn"])
    db.open_election(s["conn"])
    code = db.reset_code(s["conn"], "A1")
    v = s["app"].test_client()
    html = login(v, "A1", code).get_data(as_text=True)
    assert "決選選票" in html and "社長（決選）" in html and "副社長" not in html.split("決選選票")[1]
    form = db.get_ballot_form(s["conn"])[0]
    r = v.post("/vote", follow_redirects=True, data={f"position_{form['id']}": form["candidates"][0]["id"], "_csrf": csrf(v, "/vote")})
    assert "投票完成" in r.get_data(as_text=True)


def test_old_database_gets_round_columns(tmp_path):
    import sqlite3
    path = str(tmp_path / "old2.db")
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE positions (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL UNIQUE,
                                sort_order INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE ballots (ballot_id TEXT PRIMARY KEY) WITHOUT ROWID;
        INSERT INTO positions (title) VALUES ('社長');
    """)
    old.commit(); old.close()
    conn = db.connect(path)
    db.init_db(conn)
    assert {"round", "runoff_of"} <= {r["name"] for r in conn.execute("PRAGMA table_info(positions)")}
    assert "round" in {r["name"] for r in conn.execute("PRAGMA table_info(ballots)")}
    assert db.get_positions(conn)[0]["round"] == 1



def test_substitution_provisional_while_tie_pending():
    ps = [_pos("社長", ("甲", 3), ("乙", 3)),
          _pos("副社長", ("丙", 4), ("丁", 3)),
          _pos("公關")]
    db._decide_results(ps)
    assert ps[0]["result"] == "tie"
    assert ps[2]["winner"] == "丁" and ps[2]["substitute_provisional"]
    ps2 = [_pos("社長", ("甲", 4), ("乙", 3)), _pos("副社長", ("丙", 4), ("丁", 3)), _pos("公關")]
    db._decide_results(ps2)
    assert ps2[2]["winner"] == "乙" and not ps2[2]["substitute_provisional"]



# ---------------------------------------------------------------- 新功能 9：推薦候選人同票優先
def test_recommended_wins_tie():
    ps = [{"title": "社長", "candidates": [{"name": "甲", "votes": 5, "priority": 0},
                                          {"name": "乙", "votes": 5, "priority": 1}]}]
    db._decide_results(ps)
    assert (ps[0]["result"], ps[0]["winner"], ps[0]["tiebreak"]) == ("elected", "乙", True)


def test_recommended_does_not_add_votes():
    ps = [{"title": "社長", "candidates": [{"name": "甲", "votes": 6, "priority": 0},
                                          {"name": "乙", "votes": 5, "priority": 1}]}]
    db._decide_results(ps)
    assert ps[0]["winner"] == "甲" and not ps[0]["tiebreak"]     # 票多的人照樣當選


def test_tie_without_or_with_both_recommended_still_tie():
    for prios in ((0, 0), (1, 1)):
        ps = [{"title": "社長", "candidates": [{"name": "甲", "votes": 5, "priority": prios[0]},
                                              {"name": "乙", "votes": 5, "priority": prios[1]}]}]
        db._decide_results(ps)
        assert ps[0]["result"] == "tie" and ps[0]["winner"] is None


def test_recommended_tiebreak_end_to_end(setup):
    s = setup
    # 乙 推薦（模擬開始投票前就已設定；fixture 已開始投票所以直接寫入）
    s["conn"].execute("UPDATE candidates SET priority = 1 WHERE id = ?", (s["c2"],))
    _tie_round1(s)                                            # 甲 1、乙 1
    db.close_election(s["conn"])
    res = db.tally(s["conn"])
    p = _by_title(res)["社長"]
    assert (p["result"], p["winner"], p["tiebreak"]) == ("elected", "乙", True)
    assert not res["unresolved_ties"] and not res["can_runoff"]   # 不需要決選
    c = _admin(s)
    assert "依推薦優先當選" in c.get("/admin/results.csv").get_data(as_text=True)


def test_recommend_locked_after_voting_starts(setup):
    s = setup                                                   # fixture 已經開始投票
    assert db.recommend_locked(s["conn"])
    with pytest.raises(db.RecommendLocked):
        db.set_recommended(s["conn"], s["c1"], True)
    c = _admin(s)
    r = c.post("/admin/recommend", data={"candidate_id": s["c1"], "value": "1", "_csrf": csrf(c, "/admin")},
               follow_redirects=True)
    assert "不能再更改推薦" in r.get_data(as_text=True)


def test_recommend_via_admin_before_voting(tmp_path):
    path = str(tmp_path / "r.db")
    app = create_app({"DATABASE": path, "TESTING": True, "ADMIN_PASSWORD": "admin123"})
    conn = db.connect(path)
    p = db.add_position(conn, "社長")
    a = db.add_candidate(conn, p, "甲")
    assert not db.recommend_locked(conn)
    c = app.test_client()
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    r = c.post("/admin/recommend", data={"candidate_id": a, "value": "1", "_csrf": csrf(c, "/admin")},
               follow_redirects=True)
    assert "已設定 甲 為推薦候選人" in r.get_data(as_text=True)
    assert db.get_positions(conn)[0]["candidates"][0]["priority"] == 1


def test_import_candidates_recommended_column(tmp_path, monkeypatch):
    import subprocess, sys, os
    csvp = tmp_path / "c.csv"
    csvp.write_text("position,name,intro,recommended\n社長,甲,,\n社長,乙,,是\n", encoding="utf-8-sig")
    env = dict(os.environ, ELECTION_DB=str(tmp_path / "m.db"))
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    subprocess.run([sys.executable, os.path.join(root, "manage.py"), "import-candidates", str(csvp)],
                   check=True, env=env, cwd=root, capture_output=True)
    conn = db.connect(str(tmp_path / "m.db"))
    cands = {c["name"]: c["priority"] for c in db.get_positions(conn)[0]["candidates"]}
    assert cands == {"甲": 0, "乙": 1}



# ---------------------------------------------------------------- 新功能 10：離開投票畫面保護
def test_vote_page_has_leave_guard(setup):
    s = setup
    c = s["app"].test_client()
    html = login(c, "A1", s["codes"]["A1"]).get_data(as_text=True)
    assert "ballot_guard.js" in html and 'data-draft-key="A1:1"' in html
    js = c.get("/static/ballot_guard.js").get_data(as_text=True)
    assert "beforeunload" in js and "sessionStorage" in js and "popstate" in js


def test_index_returns_active_voter_to_ballot(setup):
    s = setup
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    r = c.get("/")                                   # 不小心回到首頁
    assert r.status_code == 302 and r.headers["Location"].endswith("/vote")
    assert "尚未送出的選票" in c.get("/vote").get_data(as_text=True)


def test_index_shows_login_after_voting(setup):
    s = setup
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    c.post("/vote", follow_redirects=True, data={f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": s["c3"],
                          "_csrf": csrf(c, "/vote")})
    assert c.get("/").status_code == 200             # 投完就不會再被帶回選票


def test_done_page_clears_draft(setup):
    s = setup
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    r = c.post("/vote", follow_redirects=True, data={f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": s["c3"],
                              "_csrf": csrf(c, "/vote")})
    assert "sessionStorage.removeItem" in r.get_data(as_text=True)



# ---------------------------------------------------------------- 新功能 11：投票中不公開票數（防反推）
def _contains_counts(obj):
    """遞迴檢查 JSON 裡有沒有任何會洩漏得票的欄位"""
    leak = {"votes", "abstain", "leading", "elected", "winner", "tied", "substitute_votes"}
    if isinstance(obj, dict):
        return any(k in leak for k in obj) or any(_contains_counts(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_counts(v) for v in obj)
    return False


def test_api_leaks_no_counts_while_open(setup):
    s = setup
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    data = s["app"].test_client().get("/api/results").get_json()
    assert data["results_hidden"] and data["voted"] == 1
    assert not _contains_counts(data["positions"])
    assert [c["name"] for c in data["positions"][0]["candidates"]] == ["甲", "乙"]


def test_admin_cannot_see_counts_while_open(setup):
    s = setup
    for i in range(3):   # 甲 3 票
        db.cast_vote(s["conn"], f"A{i+1}", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    c = _admin(s)
    html = c.get("/admin").get_data(as_text=True)
    assert "投票進行中，目前不公開各候選人票數" in html
    assert "當選：甲" not in html and "<td>3</td>" not in html
    r = c.get("/admin/results.csv", follow_redirects=True)
    assert "投票結束後才能下載" in r.get_data(as_text=True)
    status = c.get("/admin/results.csv")
    assert status.status_code == 302


def test_cannot_toggle_hiding_while_open(setup):
    s = setup
    c = _admin(s)
    r = c.post("/admin/status", data={"action": "hide_off", "_csrf": csrf(c, "/admin")}, follow_redirects=True)
    assert "投票進行中不能變更公布方式" in r.get_data(as_text=True)
    assert db.hide_live_results(s["conn"])


def test_live_results_when_hiding_turned_off(setup):
    s = setup
    db.close_election(s["conn"])
    c = _admin(s)
    c.post("/admin/status", data={"action": "hide_off", "_csrf": csrf(c, "/admin")})
    assert not db.hide_live_results(s["conn"])
    db.open_election(s["conn"])
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    data = s["app"].test_client().get("/api/results").get_json()
    assert not data["results_hidden"] and data["positions"][0]["candidates"][0]["votes"] == 1


def test_cli_status_hides_counts_while_open(setup, capsys):
    import os, subprocess, sys
    s = setup
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run([sys.executable, os.path.join(root, "manage.py"), "status"],
                         env=dict(os.environ, ELECTION_DB=s["path"]), cwd=root,
                         capture_output=True, text=True, encoding="utf-8").stdout
    assert "不公開各候選人票數" in out and "甲" not in out



def test_hidden_view_order_does_not_reveal_leader(setup):
    """乙 領先時，投票中的名單順序仍是原本的 甲、乙，不能讓排序洩漏誰領先。"""
    s = setup
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c2"], s["p2"]: s["c3"]})
    db.cast_vote(s["conn"], "A2", {s["p1"]: s["c2"], s["p2"]: s["c3"]})
    data = s["app"].test_client().get("/api/results").get_json()
    assert [c["name"] for c in data["positions"][0]["candidates"]] == ["甲", "乙"]
    html = _admin(s).get("/admin").get_data(as_text=True)
    assert html.index("甲") < html.index("乙")



# ---------------------------------------------------------------- 新功能 12：定時公布進度
def _periodic_setup(tmp_path, members=12):
    path = str(tmp_path / "p.db")
    app = create_app({"DATABASE": path, "TESTING": True, "ADMIN_PASSWORD": "admin123"})
    conn = db.connect(path)
    p = db.add_position(conn, "社長")
    a = db.add_candidate(conn, p, "甲")
    b = db.add_candidate(conn, p, "乙")
    for i in range(members):
        db.add_member(conn, f"M{i:02d}", "x", code="AAAAAAAA")
    db.open_election(conn)
    return app, conn, p, a, b


def _age(conn, key, minutes):
    from datetime import timedelta
    t = (db.clock.now() - timedelta(minutes=minutes)).isoformat(timespec="milliseconds")
    db.set_setting(conn, key, t)


def _api(app):
    return app.test_client().get("/api/results").get_json()


def test_periodic_is_default_and_hidden_before_first_interval(tmp_path):
    app, conn, p, a, b = _periodic_setup(tmp_path)
    assert db.results_mode(conn) == "periodic"
    for i in range(6):
        db.cast_vote(conn, f"M{i:02d}", {p: a})
    d = _api(app)
    assert d["results_hidden"] and d["snapshot"] is None and d["first_update_at"]   # 還沒滿 10 分鐘


def test_periodic_waits_for_min_batch(tmp_path):
    app, conn, p, a, b = _periodic_setup(tmp_path)
    _age(conn, "opened_at", 11)                      # 已滿 10 分鐘
    for i in range(4):                               # 但只有 4 張 < 5
        db.cast_vote(conn, f"M{i:02d}", {p: a})
    assert _api(app)["results_hidden"]
    db.cast_vote(conn, "M04", {p: b})                # 第 5 張 → 可以公布
    d = _api(app)
    assert not d["results_hidden"] and d["snapshot"]["ballots"] == 5
    votes = {c["name"]: c["votes"] for c in d["positions"][0]["candidates"]}
    assert votes == {"甲": 4, "乙": 1}


def test_periodic_snapshot_frozen_until_next_window(tmp_path):
    app, conn, p, a, b = _periodic_setup(tmp_path)
    _age(conn, "opened_at", 11)
    for i in range(5):
        db.cast_vote(conn, f"M{i:02d}", {p: a})
    first = _api(app)["snapshot"]
    for i in range(5, 11):                           # 再投 6 張，但還沒到下一個 10 分鐘
        db.cast_vote(conn, f"M{i:02d}", {p: b})
    d = _api(app)
    assert d["snapshot"] == first
    assert {c["name"]: c["votes"] for c in d["positions"][0]["candidates"]} == {"甲": 5, "乙": 0}
    assert d["voted"] == 11                          # 投票人數仍即時更新
    _age(conn, "snapshot_at", 10.5)                  # 下一個 10 分鐘到了
    d = _api(app)
    assert d["snapshot"]["ballots"] == 11
    assert {c["name"]: c["votes"] for c in d["positions"][0]["candidates"]} == {"甲": 5, "乙": 6}


def test_periodic_small_window_is_skipped(tmp_path):
    """10 分鐘內只有 1 人投票 → 不公布，避免從前後差距看出他投給誰"""
    app, conn, p, a, b = _periodic_setup(tmp_path)
    _age(conn, "opened_at", 11)
    for i in range(5):
        db.cast_vote(conn, f"M{i:02d}", {p: a})
    _api(app)
    _age(conn, "snapshot_at", 15)
    db.cast_vote(conn, "M05", {p: b})                # 只有 1 張新票
    d = _api(app)
    assert d["snapshot"]["ballots"] == 5             # 仍是舊進度
    assert {c["name"]: c["votes"] for c in d["positions"][0]["candidates"]}["乙"] == 0


def test_periodic_full_results_after_close_and_reset_on_reopen(tmp_path):
    app, conn, p, a, b = _periodic_setup(tmp_path)
    _age(conn, "opened_at", 11)
    for i in range(6):
        db.cast_vote(conn, f"M{i:02d}", {p: b})
    _api(app)
    db.cast_vote(conn, "M06", {p: a})
    db.close_election(conn)
    d = _api(app)
    assert d["snapshot"] is None and not d["results_hidden"]
    assert {c["name"]: c["votes"] for c in d["positions"][0]["candidates"]} == {"甲": 1, "乙": 6}
    db.open_election(conn)
    assert db.get_setting(conn, "snapshot_at") == ""  # 重新開始投票，進度從頭計算


def test_admin_set_results_mode(tmp_path):
    app, conn, p, a, b = _periodic_setup(tmp_path)
    db.close_election(conn)
    c = app.test_client()
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    r = c.post("/admin/status", data={"action": "results_mode", "mode": "periodic", "periodic_interval": "15",
                                      "periodic_min_batch": "8", "_csrf": csrf(c, "/admin")}, follow_redirects=True)
    assert "每 15 分鐘" in r.get_data(as_text=True) and "至少累積 8 張" in r.get_data(as_text=True)
    assert db.periodic_interval(conn) == 15 and db.periodic_min_batch(conn) == 8
    c.post("/admin/status", data={"action": "results_mode", "mode": "sealed", "_csrf": csrf(c, "/admin")})
    assert db.results_mode(conn) == "sealed"


def test_legacy_hide_setting_maps_to_live(tmp_path):
    app, conn, *_ = _periodic_setup(tmp_path)
    db.set_setting(conn, "hide_live_results", "0")
    assert db.results_mode(conn) == "live"



def test_homepage_links_to_board_and_admin(setup):
    html = setup["app"].test_client().get("/").get_data(as_text=True)
    assert 'href="/board"' in html and 'href="/admin/login"' in html



# ---------------------------------------------------------------- 推薦名單投票結束後才公布
def _set_rec(s, cid):
    s["conn"].execute("UPDATE candidates SET priority = 1 WHERE id = ?", (cid,))


def test_ballot_does_not_show_recommendation(setup):
    s = setup
    _set_rec(s, s["c2"])
    c = s["app"].test_client()
    html = login(c, "A1", s["codes"]["A1"]).get_data(as_text=True)
    assert "推薦" not in html.split("<main")[1]


def test_recommendation_hidden_in_api_until_closed(setup):
    s = setup
    _set_rec(s, s["c2"])
    for mode in ("sealed", "live", "periodic"):
        db.set_setting(s["conn"], "results_mode", mode)
        raw = s["app"].test_client().get("/api/results").get_data(as_text=True)
        assert "recommended" not in raw and "priority" not in raw and "tiebreak\": true" not in raw
    db.close_election(s["conn"])
    data = s["app"].test_client().get("/api/results").get_json()
    assert [c["recommended"] for c in data["positions"][0]["candidates"] if c["name"] == "乙"] == [True]


def test_live_tie_does_not_reveal_recommended_while_open(setup):
    s = setup
    _set_rec(s, s["c2"])
    db.set_setting(s["conn"], "results_mode", "live")
    _tie_round1(s)
    p = s["app"].test_client().get("/api/results").get_json()["positions"][0]
    assert p["result"] == "tie" and p["winner"] is None           # 投票中只看到「目前同票」
    db.close_election(s["conn"])
    p = s["app"].test_client().get("/api/results").get_json()["positions"][0]
    assert (p["result"], p["winner"], p["tiebreak"]) == ("elected", "乙", True)   # 開票後公布


def test_admin_still_sees_recommendation_while_open(setup):
    s = setup
    _set_rec(s, s["c2"])
    html = _admin(s).get("/admin").get_data(as_text=True)
    section = html.split('id="recommend"')[1].split("</section>")[0]
    assert "★ 推薦" in section and "乙" in section



# ---------------------------------------------------------------- 投完票換下一位：不用重新整理
def test_vote_redirects_to_done_page_and_refresh_is_safe(setup):
    s = setup
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    r = c.post("/vote", data={f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": s["c3"],
                              "_csrf": csrf(c, "/vote")})
    assert r.status_code == 302 and r.headers["Location"].endswith("/done")   # 送出後轉頁
    html = c.get("/done").get_data(as_text=True)
    assert "投票完成" in html and "下一位投票" in html
    r = c.get("/done")                                   # 在完成頁按 F5
    assert r.status_code == 302 and r.headers["Location"].endswith("/")       # 直接回登入頁
    assert "社員投票登入" in c.get("/").get_data(as_text=True)


def test_next_voter_can_log_in_right_away(setup):
    s = setup
    c = s["app"].test_client()                           # 同一台裝置
    login(c, "A1", s["codes"]["A1"])
    c.post("/vote", follow_redirects=True, data={f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": s["c3"],
                                                 "_csrf": csrf(c, "/vote")})
    html = login(c, "A2", s["codes"]["A2"]).get_data(as_text=True)
    assert "社員A2" in html and "選票" in html


# ---------------------------------------------------------------- 同一個瀏覽器開多個分頁不再「頁面已過期」
def test_tabs_admin_login_does_not_expire_voter_form(setup):
    s = setup
    c = s["app"].test_client()                       # 同一個瀏覽器
    voter_token = csrf(c, "/")                       # 分頁 1：投票登入頁先打開
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})  # 分頁 2：管理員登入
    r = c.post("/login", data={"student_id": "A1", "code": s["codes"]["A1"], "_csrf": voter_token},
               follow_redirects=True)                # 回分頁 1 登入投票
    html = r.get_data(as_text=True)
    assert "頁面已過期" not in html and "選票" in html


def test_tabs_voter_activity_does_not_log_out_admin(setup):
    s = setup
    c = s["app"].test_client()
    c.post("/admin/login", data={"password": "admin123", "_csrf": csrf(c, "/admin/login")})
    checkin_token = csrf(c, "/admin/checkin")        # 分頁 1：簽到頁開著
    login(c, "A1", s["codes"]["A1"])                 # 分頁 2：社員登入並投票
    c.post("/vote", follow_redirects=True, data={f"position_{s['p1']}": s["c1"], f"position_{s['p2']}": s["c3"],
                                                 "_csrf": csrf(c, "/vote")})
    r = c.post("/admin/checkin", data={"student_id": "A2", "_csrf": checkin_token}, follow_redirects=True)
    html = r.get_data(as_text=True)                  # 回分頁 1 繼續簽到
    assert "頁面已過期" not in html and "簽到完成" in html


def test_voter_cannot_reach_admin_without_admin_login(setup):
    s = setup
    c = s["app"].test_client()
    login(c, "A1", s["codes"]["A1"])
    assert c.get("/admin").status_code == 302        # 社員登入不會得到管理員權限


def test_admin_logout_keeps_nothing_admin(setup):
    s = setup
    c = _admin(s)
    c.get("/admin/logout")
    assert c.get("/admin").status_code == 302



# ---------------------------------------------------------------- 重設選舉
def test_reset_clears_votes_keeps_members_and_candidates(setup):
    import os
    s = setup
    db.set_setting(s["conn"], "require_checkin", "1")
    for sid in ("A1", "A2", "A3"):
        db.check_in(s["conn"], sid)
    _tie_round1(s)
    db.close_election(s["conn"])
    db.create_runoffs(s["conn"])
    db.open_election(s["conn"])
    with pytest.raises(db.ResetNotAllowed):          # 投票進行中不能重設
        db.reset_election(s["conn"])
    db.close_election(s["conn"])
    backup = db.reset_election(s["conn"])
    conn = s["conn"]
    assert os.path.exists(backup)
    res = db.tally(conn)
    assert res["status"] == "pending" and res["round"] == 1
    assert res["voted"] == 0 and res["checked_in"] == 0 and res["ballots"] == 0
    assert conn.execute("SELECT COUNT(*) FROM ballot_items").fetchone()[0] == 0
    assert db.vote_history(conn) == []
    assert [p["title"] for p in db.get_positions(conn)] == ["社長", "副社長"]          # 決選職位移除
    assert res["total_members"] == 3                                                  # 名冊保留
    assert not db.recommend_locked(conn)                                              # 推薦解鎖
    assert db.verify_member(conn, "A1", s["codes"]["A1"]) is None                     # 投票碼作廢
    assert set(_read_codes(s).values()) == {codesfile.VOID_RESET}
    assert db.get_setting(conn, "require_checkin") == "1"                             # 設定保留


def test_reset_then_new_election_works(setup):
    s = setup
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c1"], s["p2"]: s["c3"]})
    db.close_election(s["conn"])
    db.reset_election(s["conn"])
    db.open_election(s["conn"])
    db.cast_vote(s["conn"], "A1", {s["p1"]: s["c2"], s["p2"]: s["c3"]})             # 同一人可以再投新的一次
    db.close_election(s["conn"])
    votes = {c["name"]: c["votes"] for c in db.tally(s["conn"])["positions"][0]["candidates"]}
    assert votes == {"甲": 0, "乙": 1}


def test_admin_reset_requires_typed_confirmation(setup):
    s = setup
    db.close_election(s["conn"])
    c = _admin(s)
    r = c.post("/admin/reset", data={"confirm": "", "_csrf": csrf(c, "/admin")}, follow_redirects=True)
    assert "請在確認欄輸入「重設」" in r.get_data(as_text=True)
    r = c.post("/admin/reset", data={"confirm": "重設", "_csrf": csrf(c, "/admin")}, follow_redirects=True)
    assert "選舉已重設" in r.get_data(as_text=True)


def test_admin_reset_blocked_while_open(setup):
    s = setup
    c = _admin(s)
    assert "投票進行中不能重設" in c.get("/admin").get_data(as_text=True)
    r = c.post("/admin/reset", data={"confirm": "重設", "_csrf": csrf(c, "/admin")}, follow_redirects=True)
    assert "投票進行中不能重設" in r.get_data(as_text=True)
    assert db.current_status(s["conn"]) == "open"
