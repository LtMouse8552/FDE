// DEMO 本地服务（融合版）：保留平台 DEMO 原生静态服务框架，追加本地引擎代理端点。
// 原生部分（零改动）：index.html / app.js / runtime.js / style.css / project.json 静态托管，CSP 与只监听本机不变。
// 融合部分（新增）：/api/local/* 三个端点，子进程调用 promo_replay 的 bridge.py——
//   GET /api/local/health                本地 Ollama GLM4 服务状态
//   GET /api/local/replay                两场活动离线回放（真实 Python 复算引擎）
//   GET /api/local/scenario?s=…&r=…&i=…&q=…  六场景状态机执行（含 GLM4 可选解释）
// 红线：全部只读；Python 引擎输出原样转发，server 不做任何写回；bridge 不可用时返回明确错误。
import http from 'node:http';
import {readFile} from 'node:fs/promises';
import {spawn} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {dirname,resolve} from 'node:path';

const __dir = dirname(fileURLToPath(import.meta.url));            // demo/ 目录
const bridge = resolve(__dir, '../promo_replay/bridge.py');        // 桥接模块（项目根/promo_replay）
const pyExe = process.env.PYTHON || resolve(__dir, '../promo_replay/.venv/Scripts/python.exe');  // 项目 venv 解释器（可用 PYTHON 环境变量覆盖）

// —— 原生静态文件表（与平台 DEMO 一致，未改动）——
const files={'/':'index.html','/index.html':'index.html','/app.js':'app.js','/runtime.js':'runtime.js','/style.css':'style.css','/project.json':'project.json','/local.js':'local.js'};
const types={html:'text/html',js:'text/javascript',css:'text/css',json:'application/json'};

// —— 融合：调用 bridge.py，stdout 单行 JSON 原样转发 ——
// 入参白名单（防注入与超长 prompt）：场景只允许六值；样本编号只允许本项目合成样本；身份只允许 operator；请求文本限长 200。
const VALID_SCENARIOS = ['normal', 'missing', 'conflict', 'unauthorized', 'outage', 'injection'];
const VALID_RECORD = ['SCENE-ecommerce-marketing-001', ''];
const VALID_IDENTITIES = ['operator'];
const Q_MAXLEN = 200;

// 超时配置（毫秒）：GLM4 冷启动需加载模型（实测首次 20s+），chat 给 120s；其余 30s 够用。
// 可用环境变量覆盖：BRIDGE_TIMEOUT_MS（通用）/ BRIDGE_CHAT_TIMEOUT_MS（对话专用）。
const TIMEOUT_MS = Number(process.env.BRIDGE_TIMEOUT_MS || 30000);
const CHAT_TIMEOUT_MS = Number(process.env.BRIDGE_CHAT_TIMEOUT_MS || 120000);

function sanitizeScenario(s) { return VALID_SCENARIOS.includes(s) ? s : 'normal'; }
function sanitizeRecord(r) { return VALID_RECORD.includes(r) ? r : ''; }          // 非法样本号一律置空（bridge 侧会按"非本项目样本"拒绝）
function sanitizeIdentity(i) { return VALID_IDENTITIES.includes(i) ? i : 'operator'; }
function sanitizeQuery(q) { return (q || '').slice(0, Q_MAXLEN); }                  // 截断防超长 prompt

function runBridge(args, timeoutMs){
  const tmo = timeoutMs || TIMEOUT_MS;                     // 每命令独立超时（chat 更长）
  return new Promise((done)=>{
    let finished = false;
    const finish = (payload) => { if (!finished) { finished = true; done(payload); } };  // 防重复 resolve
    const child = spawn(pyExe, [bridge, ...args], {cwd: resolve(__dir, '../promo_replay'), windowsHide: true});
    let out = '', err = '';
    const timer = setTimeout(()=>{                                              // 超时强杀（SIGKILL，防止 GLM4 调用悬挂）
      try { child.kill('SIGKILL'); } catch {}
      finish({ok:false, error:`bridge 超时（${Math.round(tmo/1000)}s，已强制终止）`});
    }, tmo);
    child.stdout.on('data', d=>{ out += d; });
    child.stderr.on('data', d=>{ err += d; });
    child.on('close', ()=>{
      clearTimeout(timer);
      try { finish(JSON.parse(out.trim().split('\n').pop())); }   // 取最后一行 JSON
      catch { finish({ok:false, error:'bridge 输出不可解析', stderr: err.slice(0, 300)}); }
    });
    child.on('error', e=>{ clearTimeout(timer); finish({ok:false, error:'bridge 启动失败: '+e.message}); });
  });
}

function sendJson(res, code, obj){
  res.writeHead(code, {'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'});
  res.end(JSON.stringify(obj));
}

const server=http.createServer(async(req,res)=>{
  const url = new URL(req.url, 'http://localhost');
  let body = '';                                   // POST 请求体缓存（chat 对话用）
  if (req.method === 'POST') {
    for await (const chunk of req) body += chunk;  // 收集请求体
    if (body.length > 4096) { sendJson(res, 413, {ok:false, error:'请求体过大（限 4KB）'}); return; }  // 防超大包
  }
  // —— 融合端点（新增，只读）——
  if (url.pathname.startsWith('/api/local/')) {
    let result;
    if (url.pathname === '/api/local/chat' && req.method === 'POST') {
      // 真实对话端点：POST /api/local/chat，体 {"history":[...],"input":"..."}；只读红线由 bridge 侧拦截
      let parsed;
      try { parsed = JSON.parse(body || '{}'); } catch { sendJson(res, 400, {ok:false, error:'请求体须为 JSON'}); return; }
      const history = Array.isArray(parsed.history) ? parsed.history.slice(-20) : [];  // 历史上限 20 条（防 token 爆炸）
      const input = typeof parsed.input === 'string' ? parsed.input.slice(0, 500) : '';  // 输入限长 500（与 bridge 同口径）
      result = await runBridge(['chat', JSON.stringify(history), input], CHAT_TIMEOUT_MS);  // chat 用长超时（GLM4 冷启动）
    } else if (req.method !== 'GET') { sendJson(res, 405, {ok:false, error:'仅支持 GET（chat 除外）'}); return; }
    else if (url.pathname === '/api/local/health') result = await runBridge(['health']);
    else if (url.pathname === '/api/local/replay') result = await runBridge(['replay']);
    else if (url.pathname === '/api/local/scenario') {
      const s = sanitizeScenario(url.searchParams.get('s') || 'normal');   // 场景白名单
      const r = sanitizeRecord(url.searchParams.get('r') || '');             // 样本编号白名单
      const i = sanitizeIdentity(url.searchParams.get('i') || 'operator');  // 身份白名单
      const q = sanitizeQuery(url.searchParams.get('q') || '');             // 请求文本限长 200
      result = await runBridge(['scenario', s, r, i, q]);
    } else result = {ok:false, error:'未知本地端点'};
    sendJson(res, result.ok === false && result.error ? (result.blocked ? 403 : 502) : 200, result);
    return;
  }
  // —— 原生静态服务（平台 DEMO 原样保留）——
  const file=files[url.pathname];
  if(req.method!=='GET'||!file){res.writeHead(404);return res.end('Not found');}
  try{res.writeHead(200,{'Content-Type':types[file.split('.').at(-1)]+'; charset=utf-8','Cache-Control':'no-store','Content-Security-Policy':"default-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'"});res.end(await readFile(new URL(file,import.meta.url)));}catch{res.writeHead(500);res.end('File unavailable');}
});
server.listen(Number(process.env.PORT||4180),'127.0.0.1',()=>console.log('Demo(融合版): http://127.0.0.1:'+server.address().port+' · 本地引擎端点 /api/local/{health,replay,scenario}'));