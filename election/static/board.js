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

  function resultLine(p, closed) {
    var prefix = closed ? '' : '暫定 ';
    if (p.result === 'elected' && p.tiebreak) {
      return '<div class="result win">' + (closed ? '🏆 當選：' : '目前領先：') + esc(p.winner) +
        ' <small>（同票，依推薦優先）</small></div>';
    }
    if (p.result === 'elected' && p.via_runoff) {
      return '<div class="result win">🏆 當選：' + esc(p.winner) + ' <small>（TIE 後經決選勝出）</small></div>';
    }
    if (p.result === 'tie' && !closed) {
      return '<div class="result tie">目前同票：' + p.tied.map(esc).join('、') + '</div>';
    }
    if (p.result === 'tie') {
      // 同票：明確標示 TIE，不指定任何人當選
      return '<div class="result tiebig">TIE 同票待決：' + p.tied.map(esc).join('、') +
        (p.has_runoff ? ' <small>→ ' + esc(p.runoff_title) + '</small>'
                      : (closed ? ' <small>→ 需重新投票（Run-off）</small>' : '')) + '</div>';
    }
    if (p.result === 'elected' && p.substitute) {
      var pre = (p.substitute_provisional && closed) ? '暫定 ' : prefix;
      return '<div class="result sub">' + pre + '遞補：' + esc(p.winner) +
        ' <small>（原參選' + esc(p.substitute_from) + '，' + p.substitute_votes + ' 票' +
        (p.substitute_provisional ? '，待 TIE 決定後確認' : '') + '）</small></div>';
    }
    if (p.result === 'elected') return '<div class="result win">' + (closed ? '🏆 當選：' : '目前領先：') + esc(p.winner) + '</div>';
    if (p.is_runoff) return '<div class="result tie">決選投票中</div>';
    return '<div class="result tie">從缺</div>';
  }

  function render(d) {
    if (window.syncServerClock) window.syncServerClock(d.server_time);
    if (window.updateCountdown) window.updateCountdown(d.status, d.ends_at);
    var closed = d.status === 'closed';
    var rb = $('round');
    rb.hidden = d.round <= 1;
    rb.textContent = '第 ' + d.round + ' 輪：同票決選投票';

    var pill = $('status');
    pill.textContent = STATUS[d.status] || d.status;
    pill.className = 'status-pill ' + d.status;

    $('voted').textContent = d.voted;
    $('total').textContent = d.total_members;
    $('turnout').textContent = d.turnout + '%';
    $('turnout-fill').style.width = d.turnout + '%';
    $('consistency').hidden = d.consistent;

    function hhmm(iso) {
      return new Date(iso).toLocaleTimeString('zh-TW', { hour12: false, timeZone: 'Asia/Taipei', hour: '2-digit', minute: '2-digit' });
    }
    var hn = $('hidden-note'), sn = $('snapshot-note');
    hn.hidden = !d.results_hidden;
    if (d.results_hidden) {
      hn.textContent = d.results_mode === 'periodic' && d.first_update_at
        ? '🔒 為保護投票隱私，每 ' + d.periodic_interval + ' 分鐘公布一次進度（至少累積 ' +
          d.periodic_min_batch + ' 張新票），第一次最快 ' + hhmm(d.first_update_at) + ' 公布'
        : '🔒 為保護投票隱私，投票進行中不公開票數，投票結束後立即開票';
    }
    sn.hidden = !d.snapshot;
    if (d.snapshot) {
      sn.innerHTML = '📊 目前顯示的是 <strong>' + hhmm(d.snapshot.at) + '</strong> 的進度（共 ' +
        d.snapshot.ballots + ' 張選票）· 下次更新最快 ' + hhmm(d.snapshot.next_at) +
        '<span class="small">（需再累積 ' + d.periodic_min_batch + ' 張新票）· 最終結果以投票結束開票為準</span>';
    }
    if (d.results_hidden) {
      // 投票進行中：伺服器不提供票數，只列出候選人
      $('positions').innerHTML = d.positions.filter(function (p) { return p.current; }).map(function (p) {
        var names = p.no_candidates ? '<div class="muted">此職位無人參選</div>' :
          p.candidates.map(function (c) {
            return '<div class="bar-row"><div class="bar-name">' + esc(c.name) +
              (c.recommended ? ' <span class="rec">★</span>' : '') + '</div>' +
              '<div class="bar-track sealed"></div><div class="bar-num">🔒</div></div>';
          }).join('');
        return '<div class="position-card"><h2>' + esc(p.title) +
          (p.is_runoff ? '<span class="runoff-badge">決選</span>' : '') + '</h2>' + names + '</div>';
      }).join('');
      $('updated').textContent = '最後更新：' + new Date(d.server_time).toLocaleTimeString('zh-TW', { hour12: false, timeZone: 'Asia/Taipei' });
      return;
    }

    // 定時公布時，票數是快照當時的數字，百分比也要用快照當時的選票數來算
    var base = d.snapshot ? d.snapshot.ballots : d.ballots;
    var html = d.positions.map(function (p) {
      var max = Math.max(1, base);
      var rows;
      if (p.no_candidates) {
        rows = '<div class="muted">此職位無人參選' + (closed ? '' : '，投票結束後由落選者遞補') + '</div>';
      } else {
        rows = p.candidates.map(function (c) {
          var pct = base ? Math.round(c.votes / base * 1000) / 10 : 0;
          var hi = closed ? c.elected : c.leading;
          return '<div class="bar-row' + (hi ? ' leading' : '') + '">' +
            '<div class="bar-name">' + esc(c.name) + (c.recommended ? ' <span class="rec">★</span>' : '') + '</div>' +
            '<div class="bar-track"><div class="bar-fill" style="width:' + (c.votes / max * 100) + '%"></div></div>' +
            '<div class="bar-num">' + c.votes + ' <small>(' + pct + '%)</small></div></div>';
        }).join('');
        rows += '<div class="bar-row abstain"><div class="bar-name">棄權</div>' +
          '<div class="bar-track"><div class="bar-fill" style="width:' + (p.abstain / max * 100) + '%"></div></div>' +
          '<div class="bar-num">' + p.abstain + '</div></div>';
      }
      var showResult = closed || p.result === 'tie' || p.via_runoff ||
                       (!p.no_candidates && p.result === 'elected');
      return '<div class="position-card"><h2>' + esc(p.title) +
        (p.is_runoff ? '<span class="runoff-badge">決選</span>' : '') + '</h2>' + rows +
        (showResult ? resultLine(p, closed) : '') + '</div>';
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
