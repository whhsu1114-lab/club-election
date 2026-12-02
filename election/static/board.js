// 即時看板：每 2 秒向伺服器取得最新開票結果並更新畫面
(function () {
  var REFRESH_MS = 2000;
  var STATUS = { pending: '尚未開始', open: '投票進行中', closed: '投票已結束' };

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function render(d) {
    if (window.syncServerClock) window.syncServerClock(d.server_time);

    var pill = $('status');
    pill.textContent = STATUS[d.status] || d.status;
    pill.className = 'status-pill ' + d.status;

    $('voted').textContent = d.voted;
    $('total').textContent = d.total_members;
    $('turnout').textContent = d.turnout + '%';
    $('turnout-fill').style.width = d.turnout + '%';
    $('consistency').hidden = d.consistent;

    var html = d.positions.map(function (p) {
      var max = Math.max(1, d.ballots);
      var rows = p.candidates.map(function (c) {
        var pct = d.ballots ? Math.round(c.votes / d.ballots * 1000) / 10 : 0;
        return '<div class="bar-row' + (c.leading ? ' leading' : '') + '">' +
          '<div class="bar-name">' + esc(c.name) + (c.leading && d.status === 'closed' ? ' 🏆' : '') + '</div>' +
          '<div class="bar-track"><div class="bar-fill" style="width:' + (c.votes / max * 100) + '%"></div></div>' +
          '<div class="bar-num">' + c.votes + ' <small>(' + pct + '%)</small></div></div>';
      }).join('');
      rows += '<div class="bar-row abstain"><div class="bar-name">棄權</div>' +
        '<div class="bar-track"><div class="bar-fill" style="width:' + (p.abstain / max * 100) + '%"></div></div>' +
        '<div class="bar-num">' + p.abstain + '</div></div>';
      return '<div class="position-card"><h2>' + esc(p.title) + '</h2>' + rows + '</div>';
    }).join('');
    $('positions').innerHTML = html;

    $('updated').textContent = '最後更新：' + new Date(d.server_time).toLocaleTimeString('zh-TW', { hour12: false, timeZone: 'Asia/Taipei' });
  }

  function refresh() {
    fetch('/api/results', { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(render)
      .catch(function () { $('status').textContent = '連線中斷，重試中…'; })
      .finally(function () { setTimeout(refresh, REFRESH_MS); });
  }
  refresh();
})();
