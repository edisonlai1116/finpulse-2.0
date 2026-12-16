// 永豐 App 嵌入頁（主線 6）：App 用 WebView 開 /embed#t=<一次性開啟票>，這一頁拿票換工作階段代碼後開始對話。
// - 代碼只放在這個變數裡（不寫 Cookie、不寫 localStorage），關掉 WebView 就沒了。
// - 不用框架、不載外部資源；內容安全政策不允許內嵌程式，所以全部事件都用 addEventListener。
// - 和 App 溝通走 bridge()：iOS WKWebView（messageHandlers.finpulse）、Android（FinPulseAndroid.postMessage）、
//   React Native（ReactNativeWebView）；都沒有時（例如管理畫面的手機框預覽）送 postMessage 給上一層同網站頁面。
(function () {
  'use strict';
  var TOKEN = null, busy = false, idleTimer = null, IDLE = 600, DEMO = false;
  var $ = function (id) { return document.getElementById(id); };
  var box = $('emsg');

  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]; }); }
  // 回覆是有限的 Markdown：**粗體**、換行、・條列；網址只把本行官網做成連結（交給 App 開外部瀏覽器）
  function md(s) {
    return esc(s).replace(/\*\*(.+?)\*\*/g, '<b>$1</b>')
      .replace(/https:\/\/(?:bank|www)\.sinopac\.com\/[^\s<）)」，。]*/g, function (u) { return '<a href="' + u + '" data-url="' + u + '">官網頁面</a>'; })
      .replace(/\n/g, '<br>');
  }
  function bridge(msg) {
    msg = Object.assign({source: 'finpulse', at: new Date().toISOString()}, msg);
    try { if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.finpulse) { window.webkit.messageHandlers.finpulse.postMessage(msg); return; } } catch (e) { /* 換下一種 */ }
    try { if (window.FinPulseAndroid && window.FinPulseAndroid.postMessage) { window.FinPulseAndroid.postMessage(JSON.stringify(msg)); return; } } catch (e) { /* 換下一種 */ }
    try { if (window.ReactNativeWebView) { window.ReactNativeWebView.postMessage(JSON.stringify(msg)); return; } } catch (e) { /* 換下一種 */ }
    if (window.parent !== window) window.parent.postMessage(msg, location.origin);
  }
  function add(cls, html) { var d = document.createElement('div'); d.className = cls; d.innerHTML = html; box.appendChild(d); box.scrollTop = box.scrollHeight; return d; }
  function sys(text, bad) { return add('sys' + (bad ? ' bad' : ''), esc(text)); }
  // 「App 會開啟…」這類說明只在管理畫面預覽時顯示；正式在 App 裡，App 收到訊息就直接開頁面，客戶不需要看到
  function hint(text) { if (DEMO) sys(text); }
  function enable(on) { $('ein').disabled = $('esend').disabled = !on; }

  function call(path, body) {
    return fetch('/embed/api/' + path, {method: 'POST', headers: {'Content-Type': 'application/json', 'Authorization': TOKEN ? 'Bearer ' + TOKEN : ''},
      body: JSON.stringify(body || {}), credentials: 'omit', cache: 'no-store'})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j._status = r.status; return j; }); })
      .then(function (j) {
        var code = j.error && j.error.code;  // 交易驗證不夠或無效也是 401（RFC 9470），但對話沒有結束
        if (j._status === 401 && code !== 'insufficient_user_authentication' && code !== 'step_up_invalid') { ended(j.error && j.error.message); throw new Error('ended'); }
        if (j._status >= 400) { var err = new Error((j.error && j.error.message) || '暫時無法處理，請稍後再試'); err.consentVoid = !!(j.error && j.error.consent_void); throw err; }
        return j;
      });
  }
  function ended(why) {
    TOKEN = null; enable(false); $('esug').innerHTML = '';
    sys(why || '對話已結束，請回到 App 重新開啟', true);
    bridge({type: 'session_ended'});
  }
  function touch() { clearTimeout(idleTimer); idleTimer = setTimeout(function () { if (TOKEN) ended('閒置太久，對話已結束；請回到 App 重新開啟'); }, IDLE * 1000); }

  // 先回後補：接上模型時平台先給規則答案（preview），模型答完再來拿完整回答，整則換掉
  function preview(r) {
    var html = (r.messages || []).filter(function (m) { return m.type !== 'greeting'; }).map(function (m) { return '<p' + (m.type === 'note' ? ' class="nt"' : '') + '>' + md(m.text) + '</p>'; }).join('');
    return add('mb a pre', html + '<div class="gen"><span>依核准規則先回覆・完整回答整理中…</span></div>');
  }
  function poll(p, el, tries) {
    return new Promise(function (resolve) { setTimeout(resolve, Math.max(300, +p.retry_after_ms || 800)); })
      .then(function () { return call('pending', {id: p.id}); })
      .then(function (f) {
        if (f.status === 'running' && tries < 150) return poll(p, el, tries + 1);  // 最多等約 2 分鐘（模型規劃有自己的時間上限）
        if (f.status === 'done') { el.remove(); reply(f); return; }
        el.querySelector('.gen span').textContent = '依核准規則回覆';  // 背景那一則沒拿到：留著規則答案
      }, function (e) { el.querySelector('.gen span').textContent = '依核准規則回覆'; if (e.message === 'ended') throw e; });
  }
  function reply(r) {
    // 開場已經問候過：回覆裡的問候語（「林先生您好，」）不再重複
    var html = (r.messages || []).filter(function (m) { return m.type !== 'greeting'; }).map(function (m) { return '<p' + (m.type === 'note' ? ' class="nt"' : '') + '>' + md(m.text) + '</p>'; }).join('');
    var items = (r.action_items || []);
    if (items.length) {
      html += '<div class="acts">' + items.map(function (a, i) {
        return '<button type="button" class="' + (i === 0 ? 'pri' : '') + '" data-i="' + i + '">' + esc(a.label) + '</button>'; }).join('') + '</div>';
    }
    var sugg = (r.suggestions || []);  // 「您也可以問」：點了就當客戶的話送出
    if (sugg.length) html += '<div class="sug"><small>您也可以問</small>' + sugg.map(function (q, i) { return '<button type="button" data-s="' + i + '">' + esc(q) + '</button>'; }).join('') + '</div>';
    html += '<div class="gen"><span>' + (r.generated_by === 'model' ? 'AI 產生' : '依核准規則產生') + (r.sources && r.sources.length ? '・根據：' + esc(r.sources.join('、')) : '') + '</span>'
      + '<span class="fb"><button type="button" data-v="up" aria-label="有幫助">👍</button><button type="button" data-v="down" aria-label="沒有幫助">👎</button></span></div>';
    var d = add('mb a', html);
    Array.prototype.forEach.call(d.querySelectorAll('.acts button'), function (b) {
      b.addEventListener('click', function () { action(items[+b.dataset.i], r, b); });
    });
    Array.prototype.forEach.call(d.querySelectorAll('.sug button'), function (b) {
      b.addEventListener('click', function () { send(sugg[+b.dataset.s]); });
    });
    Array.prototype.forEach.call(d.querySelectorAll('.fb button'), function (b) {
      b.addEventListener('click', function () {
        if (b.classList.contains('on')) return;
        call('feedback', {conversation_ref: r.conversation_ref, value: b.dataset.v}).then(function () {
          b.classList.add('on'); if (b.dataset.v === 'down') sys('謝謝，已回報給服務團隊改進');
        }).catch(function () { /* 已處理 */ });
      });
    });
    links(d);
    if (r.recommendation && r.recommendation.text) {
      var rc = r.recommendation, c = add('rc', '<div class="rt">為您推薦・' + esc(rc.title) + '</div>' + md(rc.text)
        + (rc.call_to_action ? '<div class="acts"><button type="button" class="pri">' + esc(rc.call_to_action) + '</button></div>' : ''));
      call('event', {type: 'impression', offer_id: rc.offer_id}).catch(function () { /* 統計用，失敗不影響對話 */ });
      var cb = c.querySelector('button');
      if (cb) cb.addEventListener('click', function () {
        call('event', {type: 'click', offer_id: rc.offer_id}).catch(function () { /* 同上 */ });
        bridge({type: 'open_offer', offer_id: rc.offer_id, title: rc.title});
        hint('（App 會開啟「' + rc.title + '」介紹頁）');
      });
      links(c);
    }
    // 客戶直接說要轉真人（沒有「轉接」按鈕可按）就立刻交給 App；有按鈕的（盜刷、遺失）等客戶按了才轉
    if (r.handoff && !items.some(function (a) { return a.type === 'handoff'; })) handoff(r);
  }
  function links(el) {
    Array.prototype.forEach.call(el.querySelectorAll('a[data-url]'), function (a) {
      a.addEventListener('click', function (e) { e.preventDefault(); bridge({type: 'open_url', url: a.dataset.url}); if (window.parent === window && !window.webkit && !window.FinPulseAndroid && !window.ReactNativeWebView) window.open(a.dataset.url, '_blank', 'noopener'); });
    });
  }
  function handoff(r) {
    bridge({type: 'handoff', conversation_ref: r.conversation_ref, handoff_code: r.handoff_code || ''});
    sys('已通知客服專員；App 會帶您到專員對話，剛剛的內容專員都看得到。');
  }
  // 交易驗證（step-up）：恢復卡片這類會打開風險的動作，客戶按同意後還要在 App 再驗一次（裝置綁定＋指紋或臉部）。
  // 嵌入頁送 step_up_required 給 App（帶 txn_digest＝這一筆的指紋）；App 驗完由 App 登入系統簽 step_up_token，
  // 呼叫 window.FinPulseEmbed.stepUp(token) 交回來（客戶取消就傳 null）。手機框預覽沒有真的 App：用示範金鑰模擬。
  var pendingStepUp = null;
  window.FinPulseEmbed = Object.assign(window.FinPulseEmbed || {}, {stepUp: function (tok) { var p = pendingStepUp; pendingStepUp = null; if (p) (tok ? p.ok(String(tok)) : p.no(new Error('客戶取消了交易驗證，沒有辦理'))); }});
  function native() { return !!((window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.finpulse) || window.FinPulseAndroid || window.ReactNativeWebView); }
  function stepUp(a, v, text) {
    bridge({type: 'step_up_required', action: a.id, code: a.code || '', level: v.level, acr_values: v.acr_values, txn_digest: v.txn_digest, confirm_text: text});
    if (native()) return new Promise(function (ok, no) {  // App 三分鐘沒回（例如舊版 App 不認得這個訊息）就放棄，按鈕恢復可按
      var t = setTimeout(function () { if (pendingStepUp) { pendingStepUp = null; no(new Error('沒有完成手機上的確認，這次沒有辦理；可以再按一次「同意」重新驗證')); } }, 180000);
      pendingStepUp = {ok: function (x) { clearTimeout(t); ok(x); }, no: function (e) { clearTimeout(t); no(e); }};
    });
    var s = sys('（預覽：模擬客戶在手機上用指紋確認這一筆）');
    return call('stepup-demo', {txn_digest: v.txn_digest}).then(function (d) { s.textContent = '✓ 已在手機上完成指紋確認（預覽模擬）'; return d.step_up_token; });
  }
  function action(a, r, btn) {
    if (!a || !TOKEN) return;
    if (a.type === 'handoff') { btn.disabled = true; handoff(r); return; }
    if (a.type === 'link') { bridge({type: 'open_feature', code: a.code || a.target || '', params: a.params || {}, id: a.id, target: a.target || ''}); hint('（App 會開啟「' + a.label + '」功能頁，代號 ' + (a.code || '未對應') + '）'); return; }
    btn.disabled = true;
    call('act', {action: a.id, conversation_ref: r.conversation_ref}).then(function (q) {
      var vr = (q.verification || {}).required;
      var c = add('cf', '<div class="ct">請確認</div>' + md(q.confirm_text) + (vr ? '<p class="nt">為了安全，按同意後要在手機上用指紋或臉部辨識再確認一次。</p>' : '') + '<div class="acts"><button type="button" class="pri">同意，幫我辦</button><button type="button">先不要</button></div>');
      var bs = c.querySelectorAll('button');
      bs[0].addEventListener('click', function () {
        bs[0].disabled = bs[1].disabled = true;
        var v = q.verification || {};
        (v.required ? stepUp(a, v, q.confirm_text) : Promise.resolve(null)).then(function (su) {
          return call('act', {action: a.id, conversation_ref: r.conversation_ref, confirm: true, consent_token: q.consent_token, step_up_token: su || undefined});
        }).then(function (d) {
          add('mb a', '<p>' + md(d.message) + '</p>' + (d.undo ? '<p class="nt">' + md(d.undo) + '</p>' : ''));
          bridge({type: 'action_done', action: a.id, code: a.code || ''});
        }).catch(function (e) {
          if (e.message === 'ended') return;
          sys(e.message, true);
          if (e.consentVoid) { btn.disabled = false; return; }  // 同意已作廢：確認卡不能再按，回到原本的動作按鈕重新確認
          bs[0].disabled = bs[1].disabled = false;  // 驗證沒過或取消：同意代碼通常還有效，可以再按一次
        });
      });
      bs[1].addEventListener('click', function () { bs[0].disabled = bs[1].disabled = true; btn.disabled = false; sys('好的，沒有辦理。'); });
    }).catch(function (e) { btn.disabled = false; if (e.message !== 'ended') sys(e.message, true); });
  }
  function send(text) {
    text = String(text || '').trim();
    if (!text || busy || !TOKEN) return;
    busy = true; enable(false); touch();
    add('mb u', esc(text)); $('ein').value = ''; $('esug').innerHTML = '';  // 建議問題只在開場給，問過就收起來讓出畫面
    var t = add('typing', '查詢中…');
    call('chat', {text: text}).then(function (r) { t.remove(); if (r.preview && r.pending) return poll(r.pending, preview(r), 0); reply(r); })
      .catch(function (e) { t.remove(); if (e.message !== 'ended') sys(e.message, true); })
      .then(function () { busy = false; if (TOKEN) { enable(true); $('ein').focus({preventScroll: true}); } });
  }

  function start() {
    var m = /(?:^|[#&])t=([A-Za-z0-9_\-]+)/.exec(location.hash || ''), ticket = m ? m[1] : '';
    try { history.replaceState(null, '', location.pathname); } catch (e) { /* 拿不掉也沒關係：票只能用一次 */ }
    if (!ticket) { sys('請從永豐 App 開啟這個對話', true); bridge({type: 'session_ended', reason: 'no_ticket'}); return; }  // 例如 WebView 被系統回收後重新載入：通知 App 換一張新票
    call('start', {ticket: ticket}).then(function (s) {
      TOKEN = s.session_token; IDLE = s.idle_timeout || IDLE; DEMO = !!s.demo;
      $('who').textContent = (s.customer && s.customer.title ? s.customer.title + '・' : '') + (s.demo ? '管理畫面預覽（示範客戶）' : '已用 App 登入身分開啟');
      var dd = add('disc', esc(s.disclosure));
      setTimeout(function () { dd.classList.add('mini'); dd.title = s.disclosure; dd.addEventListener('click', function () { dd.classList.toggle('mini'); }); }, 6000);
      if (s.greeting) add('mb a', '<p>' + md(s.greeting) + '</p>');
      $('esug').innerHTML = (s.suggestions || []).map(function (q) { return '<button type="button">' + esc(q) + '</button>'; }).join('');
      Array.prototype.forEach.call($('esug').querySelectorAll('button'), function (b) { b.addEventListener('click', function () { send(b.textContent); }); });
      enable(true); touch();
      bridge({type: 'ready'});
    }).catch(function (e) { if (e.message !== 'ended') sys(e.message, true); });
  }

  $('eform').addEventListener('submit', function (e) { e.preventDefault(); send($('ein').value); });
  $('eclose').addEventListener('click', function () {
    var done = function () { TOKEN = null; enable(false); sys('對話已結束'); bridge({type: 'close'}); };
    if (TOKEN) call('end', {}).then(done, done); else bridge({type: 'close'});
  });
  // App 重用同一個 WebView、只換「#t=新票」時（不會重新載入頁面），也要換成新的客戶與對話
  window.addEventListener('hashchange', function () {
    if (!/(?:^|[#&])t=/.test(location.hash || '')) return;
    if (TOKEN) call('end', {}).catch(function () { /* 舊的對話結束失敗不影響新的 */ });
    TOKEN = null; busy = false; clearTimeout(idleTimer); box.innerHTML = ''; $('esug').innerHTML = ''; $('who').textContent = ''; enable(false);
    start();
  });
  start();
})();
