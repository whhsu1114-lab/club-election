// 投票倒數：截止時間由伺服器決定，畫面用「伺服器時間」倒數，不受各裝置時間誤差影響。
// 頁面上所有 class="countdown-value" 的元素都會被更新；每 10 秒向伺服器確認一次（管理員延長時間會即時反映）。
(function () {
  var holder = document.querySelector('[data-ends-at]');
  if (!holder) return;
  var endsAt = holder.dataset.endsAt ? new Date(holder.dataset.endsAt).getTime() : null;
  var status = holder.dataset.status;
  var expiredFired = false;

  function now() { return window.serverNow ? window.serverNow().getTime() : Date.now(); }
  function pad(n) { return String(n).padStart(2, '0'); }

  function fmt(ms) {
    var s = Math.max(0, Math.ceil(ms / 1000));
    var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
    return (h ? h + ':' + pad(m) : pad(m)) + ':' + pad(sec);
  }

  function render() {
    var boxes = document.querySelectorAll('.countdown');
    var show = status === 'open' && endsAt;
    boxes.forEach(function (b) { b.hidden = !show; });
    if (!show) return;

    var left = endsAt - now();
    var text = left > 0 ? fmt(left) : '00:00';
    document.querySelectorAll('.countdown-value').forEach(function (el) { el.textContent = text; });
    boxes.forEach(function (b) {
      b.classList.toggle('urgent', left > 0 && left <= 60 * 1000);   // 最後 1 分鐘變紅
      b.classList.toggle('ended', left <= 0);
    });

    if (left <= 0 && !expiredFired) {
      expiredFired = true;
      document.dispatchEvent(new CustomEvent('voting-ended'));
    }
  }

  function poll() {
    fetch('/api/status', { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (window.syncServerClock) window.syncServerClock(j.server_time);
        var newEnds = j.ends_at ? new Date(j.ends_at).getTime() : null;
        if (newEnds !== endsAt) expiredFired = false;   // 延長了，重新倒數
        endsAt = newEnds;
        if (j.status !== status) {
          status = j.status;
          document.dispatchEvent(new CustomEvent('status-changed', { detail: status }));
        }
      })
      .catch(function () {});
  }

  render();
  setInterval(render, 250);
  setInterval(poll, 10000);
  window.updateCountdown = function (s, e) {   // 看板每 2 秒拿到資料時也順便更新
    status = s;
    var newEnds = e ? new Date(e).getTime() : null;
    if (newEnds !== endsAt) expiredFired = false;
    endsAt = newEnds;
  };
})();
