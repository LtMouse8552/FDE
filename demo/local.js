// 本地引擎挂接模块（融合新增，DEMO 原生代码零改动）。
// 设计：与原生 tab 渲染循环一致——bind() 里 tab==='local' 时调 render()，
// render() 在原生模板后追加本地引擎面板。所有数据经 /api/local/* 只读获取。
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const statusName={review:'待人工复核','needs-info':'待补资料',manual:'转人工核对',blocked:'已拒绝',degraded:'降级转人工'};
const SCENARIOS=['normal','missing','conflict','unauthorized','outage','injection'];
let health=null,replay=null,scenarioOut=null,busy=false,lastInput={s:'normal',q:''};

async function getJson(url){const r=await fetch(url);const d=await r.json();if(!r.ok)throw Error(d.error||'本地引擎不可用');return d;}
export async function loadHealth(){health=await getJson('/api/local/health');return health;}
export async function loadReplay(){replay=await getJson('/api/local/replay');return replay;}
export async function runScenario(){busy=true;try{scenarioOut=await getJson(`/api/local/scenario?s=${encodeURIComponent(lastInput.s)}&r=${encodeURIComponent('SCENE-ecommerce-marketing-001')}&i=operator&q=${encodeURIComponent(lastInput.q||'')}`);return scenarioOut;}finally{busy=false;}}

// 本地引擎面板 HTML（数据未加载时显示加载按钮）
function panel(){
  const h=health;
  const healthCard=h?`<article><small>GLM4 模型服务</small><strong class="metric-status">${h.ok?'在线':'离线'}</strong><span>${esc(h.model||'')} · ${h.ok?'真实调用已启用':'降级为 KB+模板'}</span></article>`:'<article><small>GLM4 模型服务</small><strong>未检测</strong><span>点击「刷新模型状态」</span></article>';
  let replayHtml;
  if(!replay)replayHtml='<p>尚未运行真实回放。</p><button id="local-replay-run" class="demo-run">运行真实回放 →</button>';
  else replayHtml=`<div class="demo-metrics"><article><small>回放活动</small><strong>${replay.activities}</strong><span>场（断言 A）</span></article><article><small>回放购物车</small><strong>${replay.carts}</strong><span>单（断言 B 覆盖）</span></article><article><small>异常单</small><strong>${replay.flagged}</strong><span>条转人工留痕</span></article><article><small>负应付检出</small><strong>${replay.negative_detected.length}</strong><span>单（断言 C）</span></article></div>${replay.detail&&replay.detail.length?`<table><thead><tr><th>购物车</th><th>类别</th><th>异常</th><th>原单应付</th><th>复算应付</th><th>转人工</th></tr></thead><tbody>${replay.detail.map(c=>`<tr><td>${esc(c.cart_id)}</td><td>${esc(c.cart_type)}</td><td>${esc((c.anomalies||[]).join(', '))}</td><td>${esc(String(c.payable_original))}</td><td>${esc(String(c.payable_recomputed))}</td><td>${c.manual_required?'是':'否'}</td></tr>`).join('')}</tbody></table>`:'<p>未检出异常单。</p>'}<p class="demo-input-note">写入 ${replay.writes} · 外发 ${replay.external_sends}（只读红线）</p>`;
  let scHtml;
  if(!scenarioOut)scHtml='<p>选择场景执行状态机（越界请求会被拦截）。</p>';
  else scHtml=`<p><strong>${esc(scenarioOut.title)}</strong> — ${esc(scenarioOut.summary)}</p>${scenarioOut.model_explanation?`<p class="demo-input-note">GLM4 解释：${esc(scenarioOut.model_explanation)}</p>`:''}${scenarioOut.details&&scenarioOut.details.length?`<p>明细：${esc(scenarioOut.details.join('；'))}</p>`:''}<p>期望 ${esc(scenarioOut.expected_status||'-')} · 实际 ${esc(scenarioOut.status)} · 写入 ${scenarioOut.writes} · 外发 ${scenarioOut.external_sends}</p>${scenarioOut.trace?`<details><summary>执行轨迹（${scenarioOut.trace.length} 步）</summary><pre>${esc(JSON.stringify(scenarioOut.trace,null,2))}</pre></details>`:''}`;
  return `<section class="demo-panel" style="margin-top:1.2rem"><div class="demo-panel-title"><h2>本地引擎控制台</h2><span>FUSION · 只读</span></div><div class="demo-metrics">${healthCard}</div><div style="display:flex;gap:.6rem;flex-wrap:wrap;margin:.9rem 0"><button id="local-health-btn" class="secondary">刷新模型状态</button><select id="local-scenario-sel">${SCENARIOS.map(s=>`<option value="${s}" ${s===lastInput.s?'selected':''}>${s}</option>`).join('')}</select><input id="local-scenario-q" placeholder="请求文本（试：自动审批这笔退款）" value="${esc(lastInput.q||'')}" style="flex:1;min-width:220px"><button id="local-scenario-run" class="secondary" ${busy?'disabled':''}>${busy?'执行中…':'执行场景'}</button></div><h3 style="margin:1rem 0 .4rem">真实复算引擎</h3>${replayHtml}<h3 style="margin:1rem 0 .4rem">场景状态机</h3>${scHtml}</section>`;
}

// 绑定本地面板事件（每次 render 后调用）
export function bindLocal(root){
  const hb=root.querySelector('#local-health-btn');if(hb)hb.onclick=async()=>{try{await loadHealth();}catch(e){/* 静默：面板显示离线 */}render();};
  const rb=root.querySelector('#local-replay-run');if(rb)rb.onclick=async()=>{try{await loadReplay();}catch(e){alert(e.message);}render();};
  const sb=root.querySelector('#local-scenario-run');if(sb)sb.onclick=async()=>{lastInput.s=root.querySelector('#local-scenario-sel').value;lastInput.q=root.querySelector('#local-scenario-q').value;try{await runScenario();}catch(e){alert(e.message);}render();};
  const sel=root.querySelector('#local-scenario-sel');if(sel)sel.onchange=()=>{lastInput.s=sel.value;};
  const q=root.querySelector('#local-scenario-q');if(q)q.onchange=()=>{lastInput.q=q.value;};
}

// 追加第五页签按钮（原生 nav 末尾插入）
export function appendTab(){const nav=document.querySelector('.demo-sidebar nav');if(!nav||nav.querySelector('[data-demo-tab="local"]'))return;const b=document.createElement('button');b.dataset.demoTab='local';b.innerHTML='⌬ <span>本地引擎</span>';nav.appendChild(b);}

// 供 app.js render() 调用的面板片段
export function localPanelHtml(){return panel();}
export {statusName};