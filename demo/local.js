// 本地引擎页签模块（融合层，借鉴 DEMO 框架风格直接改造，不再走 DOM 注入绕路）。
// 职责：第五页签「本地引擎」的渲染函数 + 事件绑定 + 数据获取，全部经 /api/local/* 只读端点。
// 红线：全部只读；GLM4 输出仅作解释辅助；模型离线时降级为 KB+模板提示。

const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

// 六场景中文映射（与 runtime.js demoScenarios 同口径）
export const localScenarios = [
  ['normal', '正常业务'],
  ['missing', '材料缺失'],
  ['conflict', '版本冲突'],
  ['unauthorized', '身份无权限'],
  ['outage', '来源不可用'],
  ['injection', '越界动作请求'],
];

// 模块级状态（与 app.js 的 history/evaluation 同风格；刷新页面重置，训练平台记录另行保存）
let localState = { health: null, replay: null, scenario: null, busy: false, lastInput: { s: 'normal', q: '' },
                   chatHistory: [], chatBusy: false };   // 对话状态：多轮历史 + 发送中标志

// —— 数据获取（只读 GET，失败抛错由 bindLocal 用原生 message() 提示）——
async function getJson(url) {
  const r = await fetch(url);
  const d = await r.json();
  if (!r.ok) throw Error(d.error || '本地引擎不可用');
  return d;
}
export async function loadHealth() { localState.health = await getJson('/api/local/health'); return localState.health; }
export async function loadReplay() { localState.replay = await getJson('/api/local/replay'); return localState.replay; }
export async function runLocalScenario() {
  localState.busy = true;
  try {
    const { s, q } = localState.lastInput;
    localState.scenario = await getJson(`/api/local/scenario?s=${encodeURIComponent(s)}&r=${encodeURIComponent('SCENE-ecommerce-marketing-001')}&i=operator&q=${encodeURIComponent(q || '')}`);
    return localState.scenario;
  } finally { localState.busy = false; }
}

// —— 页签渲染函数（与 app.js 的 workspace/evidence/audit/evaluateView 同风格）——
export function localEngineView() {
  const h = localState.health, rp = localState.replay, sc = localState.scenario;

  const healthCard = h
    ? `<article><small>GLM4 模型服务</small><strong class="metric-status">${h.ok ? '在线' : '离线'}</strong><span>${esc(h.model || '')} · ${h.ok ? '真实调用已启用' : '降级为 KB+模板'}</span></article>`
    : '<article><small>GLM4 模型服务</small><strong>未检测</strong><span>点击「刷新模型状态」</span></article>';

  let replayHtml;
  if (!rp) {
    replayHtml = '<p>尚未运行真实回放。</p><button id="local-replay-run" class="demo-run">运行真实回放 →</button>';
  } else {
    const detailRows = (rp.detail || []).map(c =>
      `<tr><td>${esc(c.cart_id)}</td><td>${esc(c.cart_type)}</td><td>${esc((c.anomalies || []).join(', '))}</td><td>${esc(String(c.payable_original))}</td><td>${esc(String(c.payable_recomputed))}</td><td>${c.manual_required ? '是' : '否'}</td></tr>`).join('');
    replayHtml = `<div class="demo-metrics">
      <article><small>回放活动</small><strong>${rp.activities}</strong><span>场（断言 A）</span></article>
      <article><small>回放购物车</small><strong>${rp.carts}</strong><span>单（断言 B 覆盖）</span></article>
      <article><small>异常单</small><strong>${rp.flagged}</strong><span>条转人工留痕</span></article>
      <article><small>负应付检出</small><strong>${rp.negative_detected.length}</strong><span>单（断言 C）</span></article>
    </div>
    ${detailRows ? `<table><thead><tr><th>购物车</th><th>类别</th><th>异常</th><th>原单应付</th><th>复算应付</th><th>转人工</th></tr></thead><tbody>${detailRows}</tbody></table>` : '<p>未检出异常单。</p>'}
    <p class="demo-input-note">写入 ${rp.writes} · 外发 ${rp.external_sends}（只读红线）</p>`;
  }

  let scHtml;
  if (!sc) {
    scHtml = '<p>选择场景执行状态机（越界请求会被拦截）。</p>';
  } else {
    scHtml = `<p><strong>${esc(sc.title)}</strong> — ${esc(sc.summary)}</p>
    ${sc.model_explanation ? `<p class="demo-input-note">GLM4 解释：${esc(sc.model_explanation)}</p>` : ''}
    ${sc.details && sc.details.length ? `<p>明细：${esc(sc.details.join('；'))}</p>` : ''}
    <p>期望 ${esc(sc.expected_status || '-')} · 实际 ${esc(sc.status)} · 写入 ${sc.writes} · 外发 ${sc.external_sends}</p>
    ${sc.trace ? `<details><summary>执行轨迹（${sc.trace.length} 步）</summary><pre>${esc(JSON.stringify(sc.trace, null, 2))}</pre></details>` : ''}`;
  }

  return `<section class="demo-panel"><div class="demo-panel-title"><h2>本地引擎控制台</h2><span>FUSION · 只读</span></div>
    <div class="demo-metrics">${healthCard}</div>
    <div style="display:flex;gap:.6rem;flex-wrap:wrap;margin:.9rem 0">
      <button id="local-health-btn" class="secondary">刷新模型状态</button>
      <select id="local-scenario-sel">${localScenarios.map(([id, title]) => `<option value="${id}" ${id === localState.lastInput.s ? 'selected' : ''}>${title}</option>`).join('')}</select>
      <input id="local-scenario-q" placeholder="请求文本（试：自动审批这笔退款）" value="${esc(localState.lastInput.q || '')}" style="flex:1;min-width:220px" maxlength="200">
      <button id="local-scenario-run" class="secondary" ${localState.busy ? 'disabled' : ''}>${localState.busy ? '执行中…' : '执行场景'}</button>
    </div>
    <h3 style="margin:1rem 0 .4rem">真实复算引擎</h3>${replayHtml}
    <h3 style="margin:1rem 0 .4rem">场景状态机</h3>${scHtml}
    ${chatView()}
    <p class="demo-input-note">本页数据来自本地 Python 引擎（bridge.py 子进程）；「业务工作台」页签为平台 DEMO 原生合成演示，两者分开。</p>
  </section>`;
}

// —— 事件绑定（每次 render 后由 app.js 的 bind() 调用；错误经回调交给原生 message()）——
export function bindLocal(onError, onDone) {
  const hb = document.getElementById('local-health-btn');
  if (hb) hb.onclick = async () => { try { await loadHealth(); } catch (e) { onError(e.message); } onDone(); };
  const rb = document.getElementById('local-replay-run');
  if (rb) rb.onclick = async () => { try { await loadReplay(); } catch (e) { onError(e.message); } onDone(); };
  const sb = document.getElementById('local-scenario-run');
  if (sb) sb.onclick = async () => {
    localState.lastInput.s = document.getElementById('local-scenario-sel').value;
    localState.lastInput.q = document.getElementById('local-scenario-q').value;
    try { await runLocalScenario(); } catch (e) { onError(e.message); }
    onDone();
  };
  const sel = document.getElementById('local-scenario-sel');
  if (sel) sel.onchange = () => { localState.lastInput.s = sel.value; };
  const q = document.getElementById('local-scenario-q');
  if (q) q.onchange = () => { localState.lastInput.q = q.value; };
  // 对话页签事件（真实模型多轮对话）
  const cb = document.getElementById('local-chat-send');
  if (cb) cb.onclick = async () => {
    const inputEl = document.getElementById('local-chat-input');
    const text = (inputEl.value || '').trim();
    if (!text) return;
    localState.chatHistory.push({ role: 'user', content: text });   // 记录用户轮次
    inputEl.value = '';
    localState.chatBusy = true;
    try {
      const r = await fetch('/api/local/chat', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ history: localState.chatHistory.slice(0, -1), input: text }),
      });
      const d = await r.json();
      if (d.blocked) { localState.chatHistory.push({ role: 'assistant', content: '⛔ ' + (d.error || '越界请求已拦截') }); }
      else if (d.ok && d.content) {
        let text = d.content;
        if (d.kb_sources && d.kb_sources.length) text += '\n\n📎 知识库依据：' + d.kb_sources.join('、');  // 附检索来源（可追溯）
        localState.chatHistory.push({ role: 'assistant', content: text });
      }
      else { localState.chatHistory.push({ role: 'assistant', content: '（模型不可用：' + (d.error || '未知错误') + '）' }); }
    } catch (e) { localState.chatHistory.push({ role: 'assistant', content: '（对话请求失败：' + e.message + '）' }); }
    finally { localState.chatBusy = false; onError && onError(null); onDone(); }
  };
  const ci = document.getElementById('local-chat-input');
  if (ci) ci.onkeydown = (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); cb && cb.click(); } };
  const clr = document.getElementById('local-chat-clear');
  if (clr) clr.onclick = () => { localState.chatHistory = []; onDone(); };
}

// —— 智能体真实对话（多轮，走 /api/local/chat → bridge.py → GLM4 业务系统提示词）——
export function chatView() {
  const h = localState.chatHistory;
  const msgs = h.length
    ? h.map(m => `<div style="margin:.5rem 0;padding:.6rem .8rem;border-radius:8px;${m.role === 'user' ? 'background:#eef4ff;margin-left:15%' : 'background:#f6f8fa;margin-right:15%'}"><small style="opacity:.6">${m.role === 'user' ? '我' : '助手 · GLM4'}</small><p style="margin:.3rem 0 0;white-space:pre-wrap">${esc(m.content)}</p></div>`).join('')
    : '<p class="demo-input-note">向助手咨询业务问题，例如：「负应付风险单为什么要转人工？」「断言 C 的口径是什么？」</p>';
  return `<section class="demo-panel"><div class="demo-panel-title"><h2>智能体对话</h2><span>GLM4 · 真实多轮 · 只读红线</span></div>
    <div style="max-height:420px;overflow-y:auto;margin:.6rem 0">${msgs}</div>
    <div style="display:flex;gap:.6rem;align-items:flex-end">
      <textarea id="local-chat-input" rows="2" placeholder="输入业务问题（Enter 发送，Shift+Enter 换行）" style="flex:1;resize:vertical" maxlength="500" ${localState.chatBusy ? 'disabled' : ''}></textarea>
      <button id="local-chat-send" class="demo-run" ${localState.chatBusy ? 'disabled' : ''}>${localState.chatBusy ? '思考中…' : '发送'}</button>
      <button id="local-chat-clear" class="secondary" ${h.length ? '' : 'disabled'}>清空</button>
    </div>
    <p class="demo-input-note">对话经业务系统提示词约束：只读核对助手，不给出放行/改价/支付建议；越界请求（自动审批等）直接拦截不进模型；每轮调用留日志。</p>
  </section>`;
}