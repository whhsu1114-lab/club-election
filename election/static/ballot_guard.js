// 選票保護：避免學生不小心離開投票畫面而失去已選的內容
//   1. 已選擇但尚未送出時，按返回鍵、重新整理、關閉分頁、點到其他網址 → 先跳出提醒
//   2. 每次點選都自動暫存在「這個分頁」（sessionStorage），回到投票畫面時自動恢復
//   3. 切換到其他 App／分頁再回來時，提醒選票還沒送出
// 隱私：暫存只存在目前的瀏覽器分頁，送出選票或時間到就立刻清除，關掉分頁也會消失。
(function () {
  var form = document.getElementById('ballot');
  if (!form) return;
  var KEY = 'ballot:' + form.dataset.draftKey;
  var submitting = false;   // 正在送出（不需要提醒）
  var leaving = false;      // 程式自己要離開（例如時間到）

  function store() { try { return window.sessionStorage; } catch (e) { return null; } }
  function radios() { return form.querySelectorAll('input[type=radio]'); }
  function selected() {
    var data = {};
    radios().forEach(function (r) { if (r.checked) data[r.name] = r.value; });
    return data;
  }
  function dirty() { return Object.keys(selected()).length > 0; }
  function show(id, on) { var el = document.getElementById(id); if (el) el.hidden = !on; }

  function save() {
    var s = store(); if (!s) return;
    try { s.setItem(KEY, JSON.stringify(selected())); } catch (e) {}
    show('draft-saved', dirty());
  }
  function clear() {
    var s = store(); if (!s) return;
    try {
      for (var i = s.length - 1; i >= 0; i--) {
        var k = s.key(i);
        if (k && k.indexOf('ballot:') === 0) s.removeItem(k);
      }
    } catch (e) {}
  }

  // ---- 恢復上次的選擇 ----
  (function restore() {
    var s = store(); if (!s) return;
    var data;
    try { data = JSON.parse(s.getItem(KEY) || '{}'); } catch (e) { data = {}; }
    var n = 0;
    radios().forEach(function (r) {
      if (data[r.name] === r.value) { r.checked = true; n++; }
    });
    if (n) { show('draft-restored', true); show('draft-saved', true); }
  })();

  form.addEventListener('change', save);
  form.addEventListener('submit', function (e) {
    if (e.defaultPrevented) return;      // 使用者在「確定送出？」按了取消
    submitting = true;
  });

  // ---- 1. 重新整理／關閉分頁／點其他網址 ----
  window.addEventListener('beforeunload', function (e) {
    if (submitting || leaving || !dirty()) return;
    e.preventDefault();
    e.returnValue = '';   // 瀏覽器會顯示「確定要離開此網站嗎？你所做的變更可能不會儲存」
    return '';
  });

  // ---- 返回鍵：先攔下來詢問 ----
  history.pushState({ ballotGuard: true }, '', location.href);
  window.addEventListener('popstate', function () {
    if (submitting || leaving) return;
    if (!dirty() || confirm('你的選票還沒有送出，確定要離開投票畫面嗎？\n（已選的內容會暫存，回來時會自動恢復）')) {
      leaving = true;
      history.back();
    } else {
      history.pushState({ ballotGuard: true }, '', location.href);
    }
  });

  // ---- 3. 切換到其他 App／分頁再回來 ----
  var wasHidden = false;
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { wasHidden = true; return; }
    if (wasHidden && dirty() && !submitting) show('away-notice', true);
  });

  // 給其他程式用：時間到要跳頁時，先清除暫存並關掉提醒
  window.ballotGuard = {
    leave: function () { leaving = true; clear(); },
    clear: clear
  };
})();
