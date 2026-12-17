"""
管理指令（在命令列執行）

    python manage.py init                              建立資料庫
    python manage.py title "第 12 屆幹部選舉"            設定選舉名稱
    python manage.py import-members members.csv        匯入社員名冊，產生投票碼 → codes.csv
    python manage.py import-candidates candidates.csv  匯入職位與候選人
    python manage.py reset-code 410012345              補發某位社員的投票碼
    python manage.py new-codes                         替全部社員重新產生投票碼（投票結束後舊碼會作廢）
    python manage.py status                            查看投票概況
    python manage.py runoff                            為同票（TIE）的職位建立決選投票
    python manage.py reset                             重設選舉（清除簽到、投票，保留名冊與候選人）
    python manage.py demo                              建立示範資料（測試用）

資料庫位置由環境變數 ELECTION_DB 決定，預設為 election.db
"""
import argparse
import csv
import os
import sys

from election import codesfile, db

DB_PATH = os.environ.get("ELECTION_DB", "election.db")


def get_conn():
    conn = db.connect(DB_PATH)
    db.init_db(conn)
    return conn


def cmd_init(_args):
    get_conn()
    print(f"資料庫已建立：{DB_PATH}")


def cmd_title(args):
    db.set_setting(get_conn(), "title", args.title)
    print(f"選舉名稱已設定為：{args.title}")


def cmd_import_members(args):
    """members.csv 欄位：student_id,name（第一列為標題）"""
    conn = get_conn()
    rows = []
    with open(args.csv, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            sid, name = r["student_id"].strip(), r["name"].strip()
            if not sid:
                continue
            if db.get_member(conn, sid):
                print(f"略過（已存在）：{sid} {name}")
                continue
            rows.append((sid, name, db.add_member(conn, sid, name)))

    db.set_setting(conn, "codes_file", args.out)
    codesfile.update(conn, {sid: (name, code) for sid, name, code in rows})
    print(f"已匯入 {len(rows)} 位社員，投票碼寫入 {codesfile.LAST['path'] or args.out}")
    if not codesfile.LAST["ok"]:
        print("⚠", codesfile.LAST["message"])
    print("之後補發、作廢投票碼時，系統會自動更新這個檔案。請勿外流。")


def cmd_import_candidates(args):
    """candidates.csv 欄位：position,name,intro,recommended（同一職位的候選人寫在多列；
    name 留空 = 這個職位無人參選，投票結束後由其他職位落選者遞補；
    recommended 填 1 / 是 / Y = 推薦候選人，最高票同票時優先當選，可省略）"""
    conn = get_conn()
    pos_ids = {r["title"]: r["id"] for r in conn.execute("SELECT id, title FROM positions")}
    n = 0
    with open(args.csv, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            pos = r["position"].strip()
            if pos not in pos_ids:
                pos_ids[pos] = db.add_position(conn, pos, sort_order=len(pos_ids))
            name = (r.get("name") or "").strip()
            if name:
                rec = (r.get("recommended") or "").strip().lower() in ("1", "y", "yes", "true", "是", "v", "推薦")
                db.add_candidate(conn, pos_ids[pos], name, (r.get("intro") or "").strip(), recommended=rec)
                n += 1
    print(f"已匯入 {len(pos_ids)} 個職位、{n} 位候選人")


def cmd_reset_code(args):
    try:
        code = db.reset_code(get_conn(), args.student_id)
    except KeyError:
        sys.exit(f"找不到學號 {args.student_id}")
    print(f"{args.student_id} 的新投票碼：{code}")
    print(f"投票碼檔案已自動更新：{codesfile.LAST['path']}")
    if not codesfile.LAST["ok"]:
        print("⚠", codesfile.LAST["message"])


def cmd_new_codes(args):
    """替全部社員重新產生投票碼（投票結束後投票碼會自動作廢，要再投票就需要這個）"""
    conn = get_conn()
    if args.out:
        db.set_setting(conn, "codes_file", args.out)
    rows = db.regenerate_all_codes(conn)
    print(f"已替 {len(rows)} 位社員產生新投票碼，舊的投票碼全部失效")
    print(f"投票碼檔案已自動更新：{codesfile.LAST['path']}")
    if not codesfile.LAST["ok"]:
        print("⚠", codesfile.LAST["message"])


def cmd_runoff(_args):
    """為 TIE（同票待決）的職位建立決選投票"""
    conn = get_conn()
    try:
        titles = db.create_runoffs(conn)
    except db.CannotRunoff:
        sys.exit("目前不能建立決選：投票必須先結束，而且要有 TIE（同票待決）的職位")
    print(f"已建立第 {db.current_round(conn)} 輪決選：{'、'.join(titles)}")
    print("全體社員需重新簽到拿新的投票碼，準備好後到後台按「開始投票」。")


def cmd_reset(_args):
    """重設選舉：清除簽到、投票與選票，保留名冊與候選人（會先自動備份）"""
    conn = get_conn()
    ans = input("確定要重設選舉？簽到、投票紀錄與選票都會清除（會先自動備份）。請輸入「重設」確認：")
    if ans.strip() != "重設":
        sys.exit("已取消")
    try:
        backup = db.reset_election(conn)
    except db.ResetNotAllowed:
        sys.exit("投票進行中不能重設，請先結束投票")
    print(f"選舉已重設。重設前的資料已備份到 {backup}")


def cmd_status(_args):
    r = db.public_tally(get_conn())
    print(f"{r['title']}｜狀態：{r['status']}")
    print(f"已投票 {r['voted']}/{r['total_members']}（{r['turnout']}%），選票 {r['ballots']} 張",
          "✓" if r["consistent"] else "⚠ 不一致")
    if r["round"] > 1:
        print(f"目前是第 {r['round']} 輪（同票決選）")
    if r["results_hidden"]:
        print("\n投票進行中，為了保護投票隱私目前不公開各候選人票數，投票結束後即可查看。")
        return
    if r["snapshot"]:
        print(f"\n（定時公布的進度：票數統計至 {r['snapshot']['at'][11:16]}，共 {r['snapshot']['ballots']} 張選票）")
    for p in r["positions"]:
        if p["substitute"]:
            res = (("暫定" if p["substitute_provisional"] else "") + f"遞補：{p['winner']}（原參選{p['substitute_from']}）"
                   + ("，待 TIE 決定後確認" if p["substitute_provisional"] else ""))
        elif p.get("tiebreak"):
            res = f"當選：{p['winner']}（與{'、'.join(n for n in p['tied'] if n != p['winner'])}同票，依推薦優先當選）"
        elif p["via_runoff"]:
            res = f"當選：{p['winner']}（TIE 後經決選勝出）"
        elif p["result"] == "elected":
            res = f"當選：{p['winner']}"
        elif p["result"] == "tie" and p["has_runoff"]:
            res = f"TIE 同票待決（{'、'.join(p['tied'])}）→ 決選進行中：{p['runoff_title']}"
        elif p["result"] == "tie":
            res = f"TIE 同票待決（{'、'.join(p['tied'])}）→ 需重新投票：python manage.py runoff"
        else:
            res = "從缺"
        print(f"\n【{p['title']}】{res}")
        for c in p["candidates"]:
            print(f"  {c['name'] + ('★' if c.get('recommended') else ''):<10}{c['votes']:>5}")
        if p["candidates"]:
            print(f"  {'棄權':<10}{p['abstain']:>5}")
        else:
            print("  （無人參選）")


def cmd_demo(_args):
    conn = get_conn()
    if conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]:
        sys.exit("資料庫已有資料，請先刪除 election.db 或改用其他 ELECTION_DB")
    p1 = db.add_position(conn, "社長", 0)
    db.add_candidate(conn, p1, "王小明", "資工二｜辦好每一次社課")
    db.add_candidate(conn, p1, "李美華", "電機三｜擴大校際交流", recommended=True)
    p2 = db.add_position(conn, "副社長", 1)
    db.add_candidate(conn, p2, "陳志豪", "資工一")
    db.add_candidate(conn, p2, "林怡君", "企管二")
    p3 = db.add_position(conn, "總務", 2)
    db.add_candidate(conn, p3, "張家瑋", "會計二")
    db.add_position(conn, "公關", 3)  # 無人參選 → 示範遞補

    db.set_setting(conn, "codes_file", "demo_codes.csv")
    changes = {}
    for i in range(1, 11):
        sid, name = f"S{i:03d}", f"測試社員{i}"
        changes[sid] = (name, db.add_member(conn, sid, name))
    codesfile.update(conn, changes, replace_all=True)
    print("示範資料已建立：4 個職位（公關無人參選）、10 位社員（S001-S010），投票碼見 demo_codes.csv")


def main():
    ap = argparse.ArgumentParser(description="社團幹部選舉系統 管理指令")
    sub = ap.add_subparsers(dest="cmd")
    sub.required = True  # Python 3.6 不支援 required= 參數
    sub.add_parser("init").set_defaults(func=cmd_init)
    p = sub.add_parser("title"); p.add_argument("title"); p.set_defaults(func=cmd_title)
    p = sub.add_parser("import-members"); p.add_argument("csv")
    p.add_argument("--out", default="codes.csv"); p.set_defaults(func=cmd_import_members)
    p = sub.add_parser("import-candidates"); p.add_argument("csv"); p.set_defaults(func=cmd_import_candidates)
    p = sub.add_parser("reset-code"); p.add_argument("student_id"); p.set_defaults(func=cmd_reset_code)
    p = sub.add_parser("new-codes"); p.add_argument("--out"); p.set_defaults(func=cmd_new_codes)
    sub.add_parser("runoff").set_defaults(func=cmd_runoff)
    sub.add_parser("reset").set_defaults(func=cmd_reset)
    sub.add_parser("status").set_defaults(func=cmd_status)
    sub.add_parser("demo").set_defaults(func=cmd_demo)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
