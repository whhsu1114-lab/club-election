"""Flask 網頁介面：社員投票、即時看板、管理後台。"""
import csv
import hmac
import io
import os
import secrets
import time
from collections import defaultdict, deque
from functools import wraps
from typing import Optional
from urllib.parse import urlparse

from flask import (
    Flask, Response, abort, flash, g, jsonify, redirect, render_template,
    request, session, url_for,
)

from . import clock, codesfile, db

TIMEOUT_MSG = "你登入後沒有在時限內完成投票，投票碼已作廢。請到簽到處出示學生證，由工作人員補發新的投票碼"

# 登入失敗限制：同一 IP 在 WINDOW 秒內最多失敗 MAX_FAILS 次
MAX_FAILS = 10
WINDOW = 300


def create_app(config: Optional[dict] = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        DATABASE=os.environ.get("ELECTION_DB", "election.db"),
        SECRET_KEY=os.environ.get("SECRET_KEY") or None,
        ADMIN_PASSWORD=os.environ.get("ADMIN_PASSWORD", ""),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    if config:
        app.config.update(config)

    failures = defaultdict(deque)  # IP -> 失敗時間

    # ------------------------------------------------------------ 共用工具
    def get_db():
        if "db" not in g:
            g.db = db.connect(app.config["DATABASE"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    with app.app_context():
        conn = get_db()
        db.init_db(conn)
        if not app.config.get("SECRET_KEY"):
            # 沒有設定 SECRET_KEY 時，產生一組並存在資料庫裡。
            # 這樣重新啟動系統後鑰匙不變，已經打開的頁面和登入狀態都不會失效。
            key = db.get_setting(conn, "secret_key")
            if not key:
                key = secrets.token_hex(32)
                db.set_setting(conn, "secret_key", key)
            app.config["SECRET_KEY"] = key

    @app.template_filter("dt")
    def _dt(iso):
        return clock.display(iso)

    @app.context_processor
    def inject_globals():
        conn = get_db()
        status = db.current_status(conn)
        return {
            "server_time": clock.now_iso(),
            "election_title": db.get_setting(conn, "title"),
            "election_status": status,
            "ends_at": db.get_setting(conn, "ends_at") if status == "open" else "",
            "csrf_token": csrf_token,
        }

    def csrf_token():
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_hex(16)
        return session["_csrf"]

    @app.before_request
    def sweep_expired_logins():
        # 每次有人連線時，順便把「登入逾時未投票」的投票碼作廢
        if request.endpoint != "static":
            db.expire_stale_logins(get_db())

    @app.before_request
    def check_csrf():
        if request.method == "POST":
            sent = request.form.get("_csrf", "")
            if not sent or not hmac.compare_digest(sent, session.get("_csrf", "")):
                # 不顯示空白錯誤頁：提示後帶回原本的頁面，再操作一次即可
                flash("頁面已過期，請再操作一次。", "error")
                back = urlparse(request.referrer or "")
                same_site = back.netloc in ("", request.host)
                return redirect(back.path if same_site and back.path else url_for("index"))

    def too_many_failures(ip: str) -> bool:
        q = failures[ip]
        while q and q[0] < time.monotonic() - WINDOW:
            q.popleft()
        return len(q) >= MAX_FAILS

    def clear_voter():
        """
        只清掉「社員投票」的登入資料。管理員登入狀態和防偽造表單的安全碼都保留，
        這樣同一個瀏覽器同時開著後台、簽到、投票分頁時，不會互相讓對方的表單「過期」。
        """
        for key in ("voter", "login_at", "done_at"):
            session.pop(key, None)

    def admin_required(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if not session.get("is_admin"):
                return redirect(url_for("admin_login"))
            return view(*args, **kwargs)
        return wrapper

    # ------------------------------------------------------------ 社員：登入
    @app.get("/")
    def index():
        conn = get_db()
        if session.get("voter"):
            # 不小心離開投票畫面（返回鍵、關掉分頁再打開）：時限內直接帶回選票，不用重新登入
            member, _ = active_voter(conn)
            if member is not None and db.current_status(conn) == "open":
                flash("你有尚未送出的選票，已帶你回到投票畫面", "ok")
                return redirect(url_for("vote"))
        status = db.current_status(conn)
        return render_template("login.html", status=status)

    @app.post("/login")
    def login():
        ip = request.remote_addr or "?"
        if too_many_failures(ip):
            flash("登入失敗次數過多，請 5 分鐘後再試", "error")
            return redirect(url_for("index"))

        conn = get_db()
        if db.current_status(conn) != "open":
            flash("目前不在投票時間", "error")
            return redirect(url_for("index"))

        sid_input = request.form.get("student_id", "")
        member = db.verify_member(conn, sid_input, request.form.get("code", ""))
        if member is None:
            failures[ip].append(time.monotonic())
            m = db.get_member(conn, sid_input)
            if m is not None and m["code_expired_at"] and not m["voted_at"]:
                flash(TIMEOUT_MSG, "error")
            else:
                flash("學號或投票碼錯誤", "error")
            return redirect(url_for("index"))
        if member["voted_at"]:
            flash(f"你已於 {clock.display(member['voted_at'])} 完成投票，每人只能投一次。"
                  "如果不是你本人投的，請立刻告知工作人員", "error")
            return redirect(url_for("index"))
        if db.require_checkin(conn) and not member["checked_in_at"]:
            flash("請先到現場簽到處出示學生證完成簽到，再登入投票", "error")
            return redirect(url_for("index"))

        clear_voter()
        session["voter"] = member["student_id"]
        session["login_at"] = db.start_login(conn, member["student_id"])
        return redirect(url_for("vote"))

    def active_voter(conn):
        """
        取得目前登入中的社員；登入已逾時、投票碼已被作廢或已投過票，就回傳 (None, 原因)。
        """
        sid = session.get("voter")
        if not sid:
            return None, "none"
        member = db.get_member(conn, sid)
        if member is None:
            return None, "none"
        if member["voted_at"]:
            return None, "voted"
        if (member["code_expired_at"] or member["login_at"] != session.get("login_at")
                or db.login_expired(conn, member["login_at"])):
            db.expire_stale_logins(conn)
            return None, "timeout"
        return member, ""

    def kick(reason):
        clear_voter()
        if reason == "timeout":
            flash(TIMEOUT_MSG, "error")
        elif reason == "voted":
            flash("你已經投過票了，每人只能投一次", "error")
        return redirect(url_for("index"))

    # ------------------------------------------------------------ 社員：投票
    @app.get("/vote")
    def vote():
        conn = get_db()
        member, reason = active_voter(conn)
        if member is None:
            return kick(reason)
        return render_template(
            "vote.html", member=member, form=db.get_ballot_form(conn),
            deadline=db.login_deadline(conn, member["login_at"]),
            round=db.current_round(conn),
            limit=db.vote_time_limit(conn),
        )

    @app.get("/vote/timeout")
    def vote_timeout():
        """投票頁倒數到 0 時，瀏覽器會自動跳到這裡。"""
        conn = get_db()
        member, reason = active_voter(conn)
        if member is not None:  # 其實還沒逾時（例如裝置時間不準），回投票頁
            return redirect(url_for("vote"))
        return kick(reason)

    @app.post("/vote")
    def submit_vote():
        conn = get_db()
        member, reason = active_voter(conn)
        if member is None:
            return kick(reason)
        sid = member["student_id"]

        choices = {}
        for p in db.get_ballot_form(conn):
            raw = request.form.get(f"position_{p['id']}")
            if raw is None:
                flash(f"請完成「{p['title']}」的選擇（可選擇棄權）", "error")
                return redirect(url_for("vote"))
            choices[p["id"]] = None if raw == "abstain" else _to_int(raw)

        try:
            voted_at = db.cast_vote(conn, sid, choices)
        except db.AlreadyVoted:
            clear_voter()
            flash("你已經投過票了，每人只能投一次", "error")
            return redirect(url_for("index"))
        except db.ElectionNotOpen:
            clear_voter()
            flash("投票時間已結束，這張票沒有被計入", "error")
            return redirect(url_for("index"))
        except db.LoginExpired:
            db.expire_stale_logins(conn)
            return kick("timeout")
        except db.NotCheckedIn:
            clear_voter()
            flash("請先到現場簽到處出示學生證完成簽到，再登入投票", "error")
            return redirect(url_for("index"))
        except db.InvalidBallot as e:
            flash(str(e), "error")
            return redirect(url_for("vote"))

        # 投完立刻清掉登入狀態，下一位使用同一台裝置也看不到任何資訊。
        # 送出後「轉到」完成頁（而不是直接顯示），這樣在完成頁按 F5 不會跳出「確認重新提交表單」
        clear_voter()
        session["done_at"] = voted_at
        return redirect(url_for("done"))

    @app.get("/done")
    def done():
        voted_at = session.pop("done_at", None)
        if not voted_at:  # 重新整理或直接開這個網址 → 回登入頁給下一位
            return redirect(url_for("index"))
        return render_template("done.html", voted_at=voted_at)

    # ------------------------------------------------------------ 即時看板
    @app.get("/board")
    def board():
        return render_template("board.html")

    @app.get("/api/results")
    def api_results():
        resp = jsonify(db.public_tally(get_db()))
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/api/time")
    def api_time():
        return jsonify({"server_time": clock.now_iso()})

    @app.get("/api/status")
    def api_status():
        conn = get_db()
        status = db.current_status(conn)
        resp = jsonify({
            "server_time": clock.now_iso(),
            "status": status,
            "ends_at": db.get_setting(conn, "ends_at") if status == "open" else "",
        })
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ------------------------------------------------------------ 管理後台
    @app.route("/admin/login", methods=["GET", "POST"])
    def admin_login():
        if request.method == "POST":
            ip = request.remote_addr or "?"
            pw = app.config["ADMIN_PASSWORD"]
            if too_many_failures(ip):
                flash("登入失敗次數過多，請 5 分鐘後再試", "error")
            elif pw and hmac.compare_digest(request.form.get("password", ""), pw):
                session["is_admin"] = True
                return redirect(url_for("admin"))
            else:
                failures[ip].append(time.monotonic())
                flash("密碼錯誤" if pw else "尚未設定 ADMIN_PASSWORD 環境變數", "error")
        return render_template("admin_login.html")

    @app.get("/admin/logout")
    def admin_logout():
        session.pop("is_admin", None)
        return redirect(url_for("index"))

    @app.get("/admin")
    @admin_required
    def admin():
        conn = get_db()
        warn_codes_file()
        return render_template("admin.html", result=db.public_tally(conn), log=db.vote_log(conn),
                               vote_time_limit=db.vote_time_limit(conn),
                               codes_path=codesfile.codes_path(conn), history=db.vote_history(conn),
                               rec_positions=[p for p in db.get_positions(conn) if p["runoff_of"] is None])

    def warn_codes_file():
        if not codesfile.LAST["ok"]:
            flash("⚠ " + codesfile.LAST["message"], "error")

    @app.post("/admin/status")
    @admin_required
    def admin_status():
        conn = get_db()
        action = request.form.get("action")
        if action == "open":
            minutes = _to_float(request.form.get("minutes", ""))
            db.open_election(conn, minutes if minutes and minutes > 0 else None)
            flash(f"投票已開始，限時 {minutes:g} 分鐘" if minutes and minutes > 0 else "投票已開始（不限時）", "ok")
        elif action == "extend":
            minutes = _to_float(request.form.get("minutes", ""))
            if db.current_status(conn) == "open" and minutes and minutes > 0:
                db.extend_election(conn, minutes)
                flash(f"已延長 {minutes:g} 分鐘", "ok")
        elif action == "close":
            db.close_election(conn)
            flash("投票已結束，全部投票碼已作廢" +
                  ("，投票碼 Excel 檔已自動更新" if codesfile.LAST["ok"] else ""), "ok")
        elif action == "checkin_on":
            db.set_setting(conn, "require_checkin", "1")
            flash("已開啟：社員必須先現場簽到才能投票", "ok")
        elif action == "checkin_off":
            db.set_setting(conn, "require_checkin", "0")
            flash("已關閉現場簽到要求", "ok")
        elif action in ("results_mode", "hide_on", "hide_off"):
            if db.current_status(conn) == "open":
                flash("投票進行中不能變更公布方式，避免中途查看票數", "error")
            else:
                mode = {"hide_on": "sealed", "hide_off": "live"}.get(action) or request.form.get("mode", "")
                if mode in db.RESULTS_MODES:
                    db.set_setting(conn, "results_mode", mode)
                interval = _to_float(request.form.get("periodic_interval", ""))
                batch = _to_int(request.form.get("periodic_min_batch", ""))
                if interval and interval >= 1:
                    db.set_setting(conn, "periodic_interval", f"{interval:g}")
                if batch and batch >= 1:
                    db.set_setting(conn, "periodic_min_batch", str(batch))
                m = db.results_mode(conn)
                flash({"periodic": f"已設定：定時公布進度（每 {db.periodic_interval(conn):g} 分鐘，"
                                   f"且至少累積 {db.periodic_min_batch(conn)} 張新票）",
                       "sealed": "已設定：投票期間不公開票數，結束後才開票",
                       "live": "已設定：投票期間即時公開票數（人數少時可能被反推投票內容）"}[m], "ok")
        elif action == "set_limit":
            minutes = _to_float(request.form.get("vote_time_limit", ""))
            if minutes is not None and minutes >= 0:
                db.set_setting(conn, "vote_time_limit", f"{minutes:g}")
                flash(f"個人投票時限已設為 {minutes:g} 分鐘" if minutes else "已取消個人投票時限", "ok")
        return redirect(url_for("admin"))

    @app.route("/admin/checkin", methods=["GET", "POST"])
    @admin_required
    def admin_checkin():
        """
        簽到處使用：核對學生證後輸入學號簽到，系統當場產生這位社員的投票碼並顯示在畫面上。
        原本預設的投票碼同時作廢，所以不需要事先發放投票碼，也不用打開 Excel 查。
        """
        conn = get_db()
        if request.method == "POST":
            sid = request.form.get("student_id", "").strip()
            member = db.get_member(conn, sid)
            if member is None:
                flash(f"名冊裡沒有學號 {sid}，請確認是否為社員", "error")
            elif member["voted_at"]:
                flash(f"{member['name']}（{sid}）已於 {clock.display(member['voted_at'])} 投過票，不需要投票碼", "error")
            else:
                again = bool(member["checked_in_at"])
                db.check_in(conn, sid)
                code = db.reset_code(conn, sid)
                session["new_code"] = {
                    "student_id": member["student_id"], "name": member["name"], "code": code,
                    "kind": "重新簽到" if again else "簽到完成",
                    "file": os.path.basename(codesfile.LAST["path"]) if codesfile.LAST["ok"] else "",
                }
            return redirect(url_for("admin_checkin"))
        expired = conn.execute(
            "SELECT student_id, name, code_expired_at FROM members "
            "WHERE code_expired_at IS NOT NULL AND voted_at IS NULL ORDER BY code_expired_at DESC"
        ).fetchall()
        recent = conn.execute(
            "SELECT student_id, name, checked_in_at, voted_at FROM members "
            "WHERE checked_in_at IS NOT NULL ORDER BY checked_in_at DESC LIMIT 15"
        ).fetchall()
        warn_codes_file()
        return render_template("checkin.html", recent=recent, expired=expired,
                               new_code=session.pop("new_code", None), result=db.public_tally(conn))

    @app.post("/admin/reissue")
    @admin_required
    def admin_reissue():
        """補發投票碼：核對學生證後產生新的投票碼，舊的立即失效。"""
        conn = get_db()
        sid = request.form.get("student_id", "").strip()
        member = db.get_member(conn, sid)
        if member is None:
            flash(f"名冊裡沒有學號 {sid}", "error")
        elif member["voted_at"]:
            flash(f"{member['name']}（{sid}）已經投過票，不需要補發", "error")
        else:
            code = db.reset_code(conn, sid)
            session["new_code"] = {"student_id": sid, "name": member["name"], "code": code, "kind": "補發完成",
                                   "file": os.path.basename(codesfile.LAST["path"]) if codesfile.LAST["ok"] else ""}
        return redirect(url_for("admin_checkin"))

    @app.post("/admin/recommend")
    @admin_required
    def admin_recommend():
        """設定 / 取消推薦候選人（只能在第一次開始投票前）。"""
        conn = get_db()
        cid = _to_int(request.form.get("candidate_id", ""))
        on = request.form.get("value") == "1"
        try:
            db.set_recommended(conn, cid, on)
        except db.RecommendLocked:
            flash("投票已經開始過，為了公平不能再更改推薦", "error")
            return redirect(url_for("admin"))
        row = conn.execute("SELECT name FROM candidates WHERE id = ?", (cid,)).fetchone()
        if row:
            flash(f"已{'設定' if on else '取消'} {row[0]} 為推薦候選人", "ok")
        return redirect(url_for("admin") + "#recommend")

    @app.post("/admin/runoff")
    @admin_required
    def admin_runoff():
        """為 TIE（同票待決）的職位建立決選投票。"""
        conn = get_db()
        try:
            titles = db.create_runoffs(conn)
        except db.CannotRunoff:
            flash("目前不能建立決選：投票必須先結束，而且要有 TIE（同票待決）的職位", "error")
            return redirect(url_for("admin"))
        flash(f"已建立第 {db.current_round(conn)} 輪決選投票：{'、'.join(titles)}。"
              "選票上只會有同票的候選人。全體社員需要重新到簽到處簽到、拿新的投票碼，"
              "準備好後請按「開始投票」。", "ok")
        return redirect(url_for("admin"))

    @app.post("/admin/reset")
    @admin_required
    def admin_reset():
        """重設選舉：清除簽到、投票與選票，保留名冊與候選人（會先自動備份）。"""
        conn = get_db()
        if request.form.get("confirm", "").strip() != "重設":
            flash("請在確認欄輸入「重設」兩個字，才能重設選舉", "error")
            return redirect(url_for("admin") + "#reset")
        try:
            backup = db.reset_election(conn)
        except db.ResetNotAllowed:
            flash("投票進行中不能重設，請先結束投票", "error")
            return redirect(url_for("admin") + "#reset")
        flash(f"選舉已重設：簽到、投票紀錄與選票都已清除，名冊與候選人保留。"
              f"重設前的資料已備份到 {backup}", "ok")
        return redirect(url_for("admin"))

    @app.post("/admin/new_codes")
    @admin_required
    def admin_new_codes():
        """替全部社員重新產生投票碼，並自動寫進投票碼 Excel 檔。"""
        rows = db.regenerate_all_codes(get_db())
        if codesfile.LAST["ok"]:
            flash(f"已替 {len(rows)} 位社員產生新投票碼，並自動更新到 {codesfile.LAST['path']}。"
                  "請重新打開這個 Excel 檔查看。", "ok")
        return redirect(url_for("admin"))

    @app.get("/admin/vote_log.csv")
    @admin_required
    def admin_log_csv():
        buf = io.StringIO()
        buf.write("﻿")  # 讓 Excel 正確顯示中文
        w = csv.writer(buf)
        conn = get_db()
        w.writerow(["輪次", "學號", "姓名", "簽到時間", "投票時間"])
        for r in db.vote_history(conn):
            w.writerow([r["round"], r["student_id"], r["name"], clock.display(r["checked_in_at"]) or "未簽到",
                        clock.display(r["voted_at"]) or "未投票"])
        rnd = db.current_round(conn)
        for r in db.vote_log(conn):
            w.writerow([rnd, r["student_id"], r["name"], clock.display(r["checked_in_at"]) or "未簽到",
                        clock.display(r["voted_at"]) or "未投票"])
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=vote_log.csv"},
        )

    @app.get("/admin/results.csv")
    @admin_required
    def admin_results_csv():
        res = db.public_tally(get_db())
        if res["status"] == "open" and res["results_mode"] != "live":
            flash("投票進行中不提供完整開票結果，投票結束後才能下載", "error")
            return redirect(url_for("admin"))
        buf = io.StringIO()
        buf.write("﻿")
        w = csv.writer(buf)
        w.writerow(["職位", "候選人", "票數", "結果"])
        for p in res["positions"]:
            for c in p["candidates"]:
                w.writerow([p["title"], c["name"] + ("（推薦）" if c.get("recommended") else ""), c["votes"],
                            "當選" if c["elected"] else ""])
            if p["candidates"]:
                w.writerow([p["title"], "（棄權）", p["abstain"], ""])
            if p["substitute"]:
                w.writerow([p["title"], p["winner"], "", ("暫定" if p["substitute_provisional"] else "") +
                            f"遞補（原參選{p['substitute_from']}，得 {p['substitute_votes']} 票）" +
                            ("，待 TIE 決定後確認" if p["substitute_provisional"] else "")])
            elif p["tiebreak"]:
                w.writerow([p["title"], p["winner"], "", f"與{'、'.join(n for n in p['tied'] if n != p['winner'])}同票，依推薦優先當選"])
            elif p["via_runoff"]:
                w.writerow([p["title"], p["winner"], "", f"TIE 後經「{p['runoff_title']}」勝出，當選"])
            elif p["result"] == "tie" and p["has_runoff"]:
                w.writerow([p["title"], "、".join(p["tied"]), "", f"TIE（同票待決）→ 決選進行中：{p['runoff_title']}"])
            elif p["result"] == "tie":
                w.writerow([p["title"], "、".join(p["tied"]), "", "TIE（同票待決）：需重新投票（Run-off）"])
            elif p["result"] == "vacant":
                w.writerow([p["title"], "", "", "從缺（無人可遞補）"])
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=results.csv"},
        )

    return app


def _to_float(raw: str):
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _to_int(raw: str):
    try:
        return int(raw)
    except ValueError:
        return -1  # 交給 cast_vote 判定為不合法
