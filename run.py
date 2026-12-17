"""
啟動投票伺服器：python run.py

啟動後會：
  1. 在視窗裡列出所有網址（後台、簽到、看板、投票，以及手機要用的網址）
  2. 自動用瀏覽器打開管理後台（不想自動打開可設定環境變數 NO_BROWSER=1）
"""
import os
import socket
import threading
import webbrowser

from election import create_app

app = create_app()


def lan_ip() -> str:
    """找出這台電腦在區網（Wi-Fi）上的 IP，給手機連線用。不會真的送出資料。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()


def print_urls(port: int) -> None:
    local = f"http://127.0.0.1:{port}"
    ip = lan_ip()
    line = "=" * 60
    print(line)
    print("  社團幹部選舉系統已啟動（這個視窗請不要關閉，關閉系統就停止）")
    print(line)
    print(f"  管理後台（開始／結束投票）  {local}/admin")
    print(f"  現場簽到（產生投票碼）      {local}/admin/checkin")
    print(f"  開票看板（接投影機）        {local}/board")
    print(f"  社員投票（這台電腦）        {local}/")
    if ip and not ip.startswith("127."):
        print()
        print(f"  ★ 社員用手機投票：連上同一個 Wi-Fi，打開  http://{ip}:{port}/")
    print()
    print("  管理員密碼：啟動前 set ADMIN_PASSWORD= 設定的那組")
    print("  要關閉系統：在這個視窗按 Ctrl + C")
    print(line)


if __name__ == "__main__":
    if not app.config["ADMIN_PASSWORD"]:
        print("⚠ 尚未設定 ADMIN_PASSWORD，管理後台將無法登入。請先執行：set ADMIN_PASSWORD=你的密碼")
    port = int(os.environ.get("PORT", 5000))
    print_urls(port)
    if os.environ.get("NO_BROWSER") != "1":
        # 等伺服器啟動後再打開瀏覽器
        threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}/admin")).start()
    # threaded=True 讓多人可同時投票；debug 一定要關閉
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
