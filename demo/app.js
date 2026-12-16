// app.js（真实引擎驱动版，2026-12-16 清理虚假功能后重写）
// 变更：去除平台 DEMO 的四个合成演示页签（业务工作台/证据与引用/执行与审计/场景评估，
//       均跑合成编排 SCENE-DEMO 样本）与合成编排源文件依赖；
//       保留真实引擎两页签（本地引擎：Python 复算 + GLM4；智能体对话：GLM4 多轮 + KB）为主界面。
// 红线：全部数据经 /api/local/* 只读端点（真实引擎）；无合成样本、无假场景、无假身份下拉。
import {localEngineView,chatView,bindLocal,bindChat,loadHealth} from './local.js';
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let tab='local',pendingMessage='';

function render(){
 document.title='促销规则与活动复盘 · 业务核对助手';
 document.getElementById('demo-app').innerHTML=`<div class="demo-shell"><aside class="demo-sidebar"><div class="demo-brand"><b>促</b><div><strong>促销规则与活动复盘</strong><small>FDE / REAL ENGINE</small></div></div><div class="demo-project">星澜电商<small>真实引擎工作空间 · v2.0</small></div><nav aria-label="工作区">${[['local','⌬','本地引擎'],['chat','💬','智能体对话']].map(([id,icon,title])=>`<button data-demo-tab="${id}" class="${tab===id?'active':''}">${icon} <span>${title}</span></button>`).join('')}</nav><div class="demo-scope"><small>本次交付边界</small><p>只读核对与人工交接；不执行任何写回线上动作。模型输出仅作解释与分类辅助，不作为放行/改价/发资金依据。</p><span>只读工具 · 人工确认</span></div><div class="demo-offline">本地 Python 引擎 + GLM4<small>复算、场景状态机、对话均由真实代码执行</small></div><div id="local-model-badge" style="margin-top:.6rem;font-size:.8rem"><small>检测本地模型…</small></div></aside><main><header class="demo-top"><span>促销规则与活动复盘 / 真实引擎</span><div><span class="demo-status-dot"></span> 本地引擎环境 <button id="demo-back">刷新页面 ↗</button></div></header><section class="demo-heading"><div><div class="demo-eyebrow">FROM BUSINESS PROBLEM TO REAL ENGINE</div><h1>业务核对助手</h1><p>真实复算引擎（满减/券/补贴叠加 + 退款拆单门槛重算）· GLM4 真实模型调用 · KB 知识库依据</p></div><span class="demo-version">真实引擎 / v2.0</span></section>${tab==='local'?localEngineView():chatView()}<footer>合成训练样本不代表真实客户记录或实际经营结果 · 训练记录与实际客户验收分别确认</footer></main></div><div id="demo-message" role="status">${esc(pendingMessage)}</div>`;
 bind();
}
function bind(){document.querySelectorAll('[data-demo-tab]').forEach(b=>b.onclick=()=>{tab=b.dataset.demoTab;render();});document.getElementById('demo-back').onclick=()=>location.reload();if(tab==='local')bindLocal(msg=>message(msg),()=>render());if(tab==='chat')bindChat(msg=>message(msg),()=>render());}
function message(text){pendingMessage=text;const el=document.getElementById('demo-message');if(el){el.textContent=text;if(text)setTimeout(()=>{pendingMessage='';if(el)el.textContent='';},5000);}}
// 本地模型状态（GLM4/Ollama）：初始化预检 + 侧栏常驻显示，离线时明确提示降级
async function probeLocalModel(){let localModel;try{const r=await fetch('/api/local/health');localModel=await r.json();}catch{localModel={ok:false,error:'服务不可达'};}const el=document.getElementById('local-model-badge');if(el)el.innerHTML=localModel.ok?`<span style="color:#1a7f37">● GLM4 在线</span> <small>（${esc(localModel.model||'')}）</small>`:`<span style="color:#cf222e">● GLM4 离线</span> <small>（${esc(localModel.error||'未启动')}）· 复算与断言不受影响</small>`;}
render();probeLocalModel();