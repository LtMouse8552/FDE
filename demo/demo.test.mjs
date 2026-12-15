import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {evaluateProjectDemo,runProjectDemo} from './runtime.js';
const c=JSON.parse(await readFile(new URL('./project.json',import.meta.url),'utf8'));
test('项目闭环与边界',()=>{const e=evaluateProjectDemo(c.projectId,c.modules);assert.equal(e.passed,e.total,JSON.stringify(e.cases.filter(x=>!x.passed)));for(const x of e.cases){assert.equal(x.output.writes,0);assert.equal(x.output.externalSends,0);}});
test('其他样本不可读取',()=>{const r=runProjectDemo(c.projectId,{recordId:'OTHER'},c.modules);assert.equal(r.status,'blocked');assert.equal(r.sources.length,0);});
// —— 融合冒烟（离线静态检查，不依赖服务运行）：验证融合文件存在且语法可解析 ——
test('融合文件齐备且语法可解析',async()=>{
 const {spawnSync}=await import('node:child_process');
 const {fileURLToPath}=await import('node:url');
 for(const f of ['local.js','server.mjs']){
   const fp=fileURLToPath(new URL('./'+f,import.meta.url));   // 解码为真实文件系统路径（中文目录安全）
   assert.ok(await readFile(new URL('./'+f,import.meta.url),'utf8'),f+' 缺失');
   const r=spawnSync(process.execPath,['--check',fp],{encoding:'utf8'});
   assert.equal(r.status,0,f+' 语法检查失败: '+(r.stderr||'').slice(0,200));
 }
});
test('本地引擎页签已挂接',async()=>{
 const app=await readFile(new URL('./app.js',import.meta.url),'utf8');
 const local=await readFile(new URL('./local.js',import.meta.url),'utf8');
 assert.ok(app.includes("['local','⌬','本地引擎']"),'app.js 未挂接本地引擎页签');
 assert.ok(app.includes('localEngineView()'),'app.js 未调用 localEngineView');
 assert.ok(local.includes('localEngineView'),'local.js 未导出 localEngineView');
 assert.ok(local.includes('/api/local/'),'local.js 未走本地引擎端点');
});
