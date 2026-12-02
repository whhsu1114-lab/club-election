// 系統時鐘：以「伺服器時間」為準（而不是這台裝置的時間），每 60 秒重新校時一次。
(function () {
  var el = document.getElementById('clock');
  var holder = document.querySelector('[data-server-time]');
  var offset = 0; // 伺服器時間 − 本機時間 (ms)

  function sync(iso) {
    offset = new Date(iso).getTime() - Date.now();
  }
  window.syncServerClock = sync;          // board.js 拿到新資料時也會順便校時
  window.serverNow = function () { return new Date(Date.now() + offset); };

  if (holder) sync(holder.dataset.serverTime);

  function pad(n) { return String(n).padStart(2, '0'); }
  function tick() {
    // 一律顯示台灣時間 (UTC+8)
    var d = new Date(Date.now() + offset + 8 * 3600 * 1000);
    el.textContent = d.getUTCFullYear() + '-' + pad(d.getUTCMonth() + 1) + '-' + pad(d.getUTCDate()) +
      ' ' + pad(d.getUTCHours()) + ':' + pad(d.getUTCMinutes()) + ':' + pad(d.getUTCSeconds());
  }
  tick();
  setInterval(tick, 250);

  setInterval(function () {
    fetch('/api/time', { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (j) { sync(j.server_time); })
      .catch(function () {});
  }, 60000);
})();
