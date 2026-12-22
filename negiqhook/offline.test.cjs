'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { loginGuard } = require('./login-guard.cjs');
const { createActions, handleAction } = require('./source/qqproto/protocols/onebot11/actions');
const { FileSource } = require('./source/qqproto/lib/file-source');
const { Store } = require('./source/qqproto/core/store');
const source = name => fs.readFileSync(path.join(__dirname, 'source', name), 'utf8');
const app = source('src/headless/app.main.js');
const png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
function temp(t) {
  const root = path.resolve(__dirname, '../.codex/tmp');
  fs.mkdirSync(root, {recursive:true});
  const dir = fs.mkdtempSync(path.join(root, 'negi-js-'));
  t.after(() => fs.rmSync(dir, {recursive:true, force:true}));
  return dir;
}
function fixture(t) {
  const dir = temp(t), qr = path.join(dir,'qr.png'), exits = [];
  const make = (time=1000) => loginGuard(dir, '10001', qr, code => exits.push(code), () => time);
  const guard = make();
  const code = app.slice(app.indexOf('class LoginListener'), app.indexOf('\n}',app.indexOf('class LoginListener'))+2);
  const Listener = vm.runInNewContext(`(${code})`, {guard, log: () => {}});
  return {guard, listener:new Listener({}, []), make, qr, exits, dir};
}
test('断网不取码，第二次请求停止并暂停十五分钟', t => {
  const {guard, listener, exits, make, qr} = fixture(t);
  let requests = 0;
  const service = {getQRCodePicture(){ requests++; }};
  guard.request(service);
  listener.onQRCodeGetPicture({pngBase64QrcodeData:png});
  listener.onLoginDisConnected(); listener.onLoginConnected();
  assert.ok(fs.existsSync(qr));
  guard.request(service);
  assert.equal(requests,1);
  assert.deepEqual(exits,[75]);
  assert.ok(!fs.existsSync(qr));
  assert.throws(() => make(900999), /暂停/);
  make(901000);
});
test('重复图片回调不会显示第二张', t => {
  const {guard, listener, exits, qr} = fixture(t);
  guard.request({getQRCodePicture(){}});
  for (let i=0;i<2;i++) listener.onQRCodeGetPicture({pngBase64QrcodeData:png});
  assert.deepEqual(exits,[75]); assert.ok(!fs.existsSync(qr));
});
test('扫码失败不重试，崩溃后未完成的额度仍生效', t => {
  const f = fixture(t);
  f.listener.onQRCodeSessionFailed(1,3);
  assert.deepEqual(f.exits,[75]);
  const g = fixture(t);
  g.guard.request({getQRCodePicture(){}}); g.make();
  assert.deepEqual(g.exits,[75]);
  assert.doesNotMatch(app, /getQRCodePicture\(|qrcodeUrl|qrAttempts/);
});
test('受限、账号错误和强制下线后禁止再次登录', t => {
  for (const send of [f=>f.listener.onLoginState({reason:'违规冻结'}), f=>f.listener.onQQLoginNumLimited(),
    f=>f.guard.success('10002'), f=>f.guard.stop('kicked')]) {
    const f = fixture(t); send(f);
    assert.deepEqual(f.exits,[75]); assert.throws(()=>f.make(9999999),/锁定/);
  }
  assert.match(source('scripts/proto_bridge.js'), /finally \{ fileConfig.onForcedOffline/);
  assert.match(app, /onForcedOffline: \(\) => guard.stop\('kicked'\)/);
});
test('成功后移除图片，启动内不能再次申请', t => {
  const {guard, listener, qr, exits} = fixture(t);
  guard.request({getQRCodePicture(){}}); listener.onQRCodeGetPicture({pngBase64QrcodeData:png});
  guard.success('10001'); assert.ok(!fs.existsSync(qr));
  guard.request({getQRCodePicture(){assert.fail();}}); assert.deepEqual(exits,[75]);
});
test('异步取码失败停止，循环引用的限制事件可识别', async t => {
  const f = fixture(t);
  f.guard.request({getQRCodePicture: async () => {throw Error('失败');}});
  await Promise.resolve(); assert.deepEqual(f.exits,[75]);
  const g = fixture(t);
  const event = {code:1n, error:new Error('强制下线')}; event.ref = event;
  g.guard.check(event); assert.deepEqual(g.exits,[75]);
});
function endpoint() {
  const store = new Store(), logs = [], calls = [];
  const logger = {debug:(...msg)=>logs.push(msg)};
  const core = {files:new FileSource(), call:async (action,data) => {calls.push(action); return {file_size:fs.statSync(data.file).size};}};
  const {actions} = createActions({core,store,logger});
  const send = (name, params) => handleAction(name,params,{actions,logger,echo:'offline'});
  const observe = (id,type,file,extra={}) => store.applyEvent({type:'message',message_id:id,elements:[{type,data:{file:'cached',path:file,...extra}}]});
  return {send,observe,logs,calls,core};
}
test('get_image 只接受缓存标识，拒绝缩略图和歧义', async t => {
  const file = path.join(temp(t),'image.png'); fs.writeFileSync(file,Buffer.from(png,'base64'));
  const {send,observe} = endpoint();
  assert.equal((await send('get_image',{file})).status,'failed');
  observe('1','image',file,{file_uuid:'one'});
  const result = await send('get_image',{file_id:'one'});
  assert.equal(result.data.base64,png); assert.equal(result.echo,'offline');
  observe('2','image',file,{file_uuid:'two',thumb:true});
  for(const key of ['cached','two']) assert.equal((await send('get_image',{file:key})).status,'failed');
});
test('拒绝读取校验失败和未下载完整的缓存图片', async t => {
  const file = path.join(temp(t),'image.png'); fs.writeFileSync(file,Buffer.from(png,'base64'));
  for (const extra of [{md5:'0'.repeat(32)}, {file_size:123456}]) {
    const {send,observe} = endpoint(); observe('1','image',file,extra);
    assert.equal((await send('get_image',{file:'cached'})).status,'failed');
  }
});
test('get_record 返回 WAV 原文，拒绝把 SILK 标成 WAV', async t => {
  const file = path.join(temp(t),'voice'); const {send,observe} = endpoint();
  const bytes = Buffer.from('524946462600000057415645666d74201000000001000100401f0000803e00000200100064617461020000000000','hex');
  fs.writeFileSync(file,bytes); observe('1','record',file);
  const params = {file:'cached',out_format:'wav'};
  assert.equal((await send('get_record',params)).data.base64,bytes.toString('base64'));
  fs.writeFileSync(file,'#!SILK_V3\nabc'); assert.equal((await send('get_record',params)).status,'failed');
  assert.equal((await send('get_record',{file:'cached'})).status,'ok');
});
test('仅私聊本机 PDF 接受 100 MiB，超出一字节拒绝', async t => {
  const file = path.join(temp(t),'private.pdf'); fs.writeFileSync(file,'%PDF-1.7');
  const size = 100 * 1024 ** 2; fs.truncateSync(file,size);
  const {send,calls,core} = endpoint(); const params = {file,user_id:10002};
  await assert.rejects(core.files.resolve(file),/64 MB/);
  assert.equal((await send('upload_private_file',params)).data.file_size,size);
  fs.truncateSync(file,size+1); assert.equal((await send('upload_private_file',params)).status,'failed');
  assert.deepEqual(calls,['upload_private_file']);
});
test('调试日志不含消息正文或错误原文', async () => {
  assert.doesNotMatch(source('qqproto/index.js'),/logger.debug\(.*raw_message/);
  const {send,logs,core} = endpoint(); core.call = async () => {throw Error('敏感原文');};
  await send('get_file',{file_id:'fake'}); assert.ok(logs.length); assert.doesNotMatch(JSON.stringify(logs),/敏感原文/);
});
