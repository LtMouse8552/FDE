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
function runBridge(args){
  return new Promise((done)=>{
    const child = spawn(pyExe, [bridge, ...args], {cwd: resolve(__dir, '../promo_replay'), windowsHide: true});
    let out = '', err = '';
    const timer = setTimeout(()=>{ child.kill(); done({ok:false, error:'bridge 超时（30s）'}); }, 30000);
    child.stdout.on('data', d=>{ out += d; });
    child.stderr.on('data', d=>{ err += d; });
    child.on('close', ()=>{
      clearTimeout(timer);
      try { done(JSON.parse(out.trim().split('\n').pop())); }   // 取最后一行 JSON
      catch { done({ok:false, error:'bridge 输出不可解析', stderr: err.slice(0, 300)}); }
    });
    child.on('error', e=>{ clearTimeout(timer); done({ok:false, error:'bridge 启动失败: '+e.message}); });
  });
}

function sendJson(res, code, obj){
  res.writeHead(code, {'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'});
  res.end(JSON.stringify(obj));
}

const server=http.createServer(async(req,res)=>{
  const url = new URL(req.url, 'http://localhost');
  // —— 融合端点（新增，只读）——
  if (url.pathname.startsWith('/api/local/')) {
    if (req.method !== 'GET') { sendJson(res, 405, {ok:false, error:'仅支持 GET（只读红线）'}); return; }
    let result;
    if (url.pathname === '/api/local/health') result = await runBridge(['health']);
    else if (url.pathname === '/api/local/replay') result = await runBridge(['replay']);
    else if (url.pathname === '/api/local/scenario') {
      const s = url.searchParams.get('s') || 'normal';            // 场景 id
      const r = url.searchParams.get('r') || '';                   // 样本编号
      const i = url.searchParams.get('i') || 'operator';           // 演示身份
      const q = url.searchParams.get('q') || '';                   // 请求文本（越界拦截用）
      result = await runBridge(['scenario', s, r, i, q]);
    } else result = {ok:false, error:'未知本地端点'};
    sendJson(res, result.ok === false && result.error ? 502 : 200, result);
    return;
  }
  // —— 原生静态服务（平台 DEMO 原样保留）——
  const file=files[url.pathname];
  if(req.method!=='GET'||!file){res.writeHead(404);return res.end('Not found');}
  try{res.writeHead(200,{'Content-Type':types[file.split('.').at(-1)]+'; charset=utf-8','Cache-Control':'no-store','Content-Security-Policy':"default-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'"});res.end(await readFile(new URL(file,import.meta.url)));}catch{res.writeHead(500);res.end('File unavailable');}
});
server.listen(Number(process.env.PORT||4180),'127.0.0.1',()=>console.log('Demo(融合版): http://127.0.0.1:'+server.address().port+' · 本地引擎端点 /api/local/{health,replay,scenario}'));