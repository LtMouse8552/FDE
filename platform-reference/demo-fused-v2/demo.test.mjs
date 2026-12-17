import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
// —— 真实引擎静态断言（2026-12-16 清理虚假功能后重写）——
// 原依赖 runtime.js 的合成断言（evaluateProjectDemo/runProjectDemo/SCENE-DEMO 样本）已移除；
// 改为断言：虚假功能已清除 + 真实引擎页签挂接 + 文件语法可解析。

test('虚假功能已清除（无 runtime.js 依赖、无合成页签）',async()=>{
 const app=await readFile(new URL('./app.js',import.meta.url),'utf8');
 // app.js 不再引用 runtime.js 与合成编排函数
 assert.ok(!app.includes('runtime.js'),'app.js 仍引用 runtime.js（合成编排未清除）');
 assert.ok(!app.includes('runProjectDemo'),'app.js 仍调用 runProjectDemo（合成编排未清除）');
 assert.ok(!app.includes('evaluateProjectDemo'),'app.js 仍调用 evaluateProjectDemo（合成评估未清除）');
 // 四个合成页签已从 nav 移除（只留 local/chat 两个真实页签）
 assert.ok(!app.includes("'workspace'"),'合成页签 workspace 未清除');
 assert.ok(!app.includes("'evidence'"),'合成页签 evidence 未清除');
 assert.ok(!app.includes("'audit'"),'合成页签 audit 未清除');
 assert.ok(!app.includes("'evaluation'"),'合成页签 evaluation 未清除');
 // runtime.js 文件已删除（合成编排源清除）
 let runtimeGone=false;
 try{await readFile(new URL('./runtime.js',import.meta.url),'utf8');}catch{runtimeGone=true;}
 assert.ok(runtimeGone,'runtime.js 未删除（合成编排源仍在）');
});

test('真实引擎页签已挂接',async()=>{
 const app=await readFile(new URL('./app.js',import.meta.url),'utf8');
 const local=await readFile(new URL('./local.js',import.meta.url),'utf8');
 assert.ok(app.includes("['local','⌬','本地引擎']"),'app.js 未挂接本地引擎页签');
 assert.ok(app.includes("['chat','💬','智能体对话']"),'app.js 未挂接智能体对话页签');
 assert.ok(app.includes('localEngineView()'),'app.js 未调用 localEngineView');
 assert.ok(app.includes('chatView()'),'app.js 未调用 chatView');
 assert.ok(local.includes('localEngineView'),'local.js 未导出 localEngineView');
 assert.ok(local.includes('chatView'),'local.js 未导出 chatView');
 assert.ok(local.includes('/api/local/'),'local.js 未走本地引擎端点');
});

test('真实引擎文件齐备且语法可解析',async()=>{
 const {spawnSync}=await import('node:child_process');
 const {fileURLToPath}=await import('node:url');
 for(const f of ['app.js','local.js','server.mjs']){
   const fp=fileURLToPath(new URL('./'+f,import.meta.url));   // 解码为真实文件系统路径（中文目录安全）
   assert.ok(await readFile(new URL('./'+f,import.meta.url),'utf8'),f+' 缺失');
   const r=spawnSync(process.execPath,['--check',fp],{encoding:'utf8'});
   assert.equal(r.status,0,f+' 语法检查失败: '+(r.stderr||'').slice(0,200));
 }
});

test('project.json 为真实引擎描述',async()=>{
 const c=JSON.parse(await readFile(new URL('./project.json',import.meta.url),'utf8'));
 assert.equal(c.engine,'real','project.json 未标记真实引擎');
 assert.ok(c.endpoints&&c.endpoints.replay,'project.json 缺真实引擎端点声明');
 // 合成 pipeline/attemptId/trainingHref 已清除
 assert.ok(!c.pipeline,'project.json 仍含合成 pipeline');
 assert.ok(!c.attemptId,'project.json 仍含合成 attemptId');
 assert.ok(!c.trainingHref,'project.json 仍含训练平台跳转');
});