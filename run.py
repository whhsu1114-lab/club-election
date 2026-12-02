"""啟動投票伺服器：python run.py  （同一個區網的手機/電腦可用 http://<這台電腦IP>:5000 連線）"""
import os

from election import create_app

app = create_app()

if __name__ == "__main__":
    if not app.config["ADMIN_PASSWORD"]:
        print("⚠ 尚未設定 ADMIN_PASSWORD，管理後台將無法登入。")
    port = int(os.environ.get("PORT", 5000))
    # threaded=True 讓多人可同時投票；debug 一定要關閉
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
