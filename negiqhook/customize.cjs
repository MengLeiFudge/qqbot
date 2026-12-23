'use strict';
// 只生成审计快照的 JS 副本，不执行任何入口。快照变化时必须重新审计。
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const vm = require('node:vm');
const input = path.resolve(__dirname, '../.codex/tmp/negi-85269455/NegiQhook-85269455');
const output = path.join(__dirname, 'source');
const edits = {
  'qqproto/core/index.js': ['8345237a2b9b5bd1a412ae06972b3593335a012c4de025cd766e5f90bfe82fa2', s => s
    .replace('const { FileSource,', "const { privateFile } = require('../../../media.cjs');\nconst { FileSource,")
    .replace('const file = await this.files.resolve(reference);', `const file = channel?.scene === 'private'
          ? await privateFile(this.files, reference) : await this.files.resolve(reference);`)],
  // 只登记静态识别信息。上游 BUILD_PROFILES 的成员会自动获得写权限。
  'qqproto/lib/compat.js': ['d56f01640484540c8eb6cc36703bb01ef6032f1ca080f25149bfae4991c1fc6d', s => s
    .replace('const BUILD_PROFILES =', `const STATIC_BUILDS = Object.freeze({
  '9.9.38-55723': { family: '9.9.38', notes: 'Windows x64，蓝铃已验证入站和心跳，写入按实例精确授权' }
});
const BUILD_PROFILES =`)
    .replace('const profile = BUILD_PROFILES[version] || null;', `const tested = version ? TESTED_QQ_VERSIONS.includes(version) : null;
  const profile = tested ? BUILD_PROFILES[version] : STATIC_BUILDS[version];`)
    .replace('  const tested = version ? !!profile : null;\n', '')
    .replaceAll('version && !profile', 'version && !tested')
    .replace('if (version && !tested) {', `if (version === '9.9.38-55723' && allowUntested && !criticalMissing.length) {
    warnings.push('QQ 9.9.38-55723: writes enabled by local policy');
  } else if (version && !tested) {`)],
  'src/headless/app.main.js': ['72761675f112ce4b46bc600a099c5c60415743bffd7af526314d18e683e55546', s => s
    .replace('const logFile =', `const guard = require('../../../login-guard.cjs').loginGuard(
  path.resolve(__dirname, '../../../data/login-pause'), quickUin(), QR_PATH, code => process.exit(code));
const logFile =`)
    .replace('    this.qrAttempts = 0;', '')
    .replace(/  onQRCodeGetPicture\(value\) \{[\s\S]*?  onQRCodeSessionUserScaned/, `  onQRCodeGetPicture(value) { const f = guard.picture(value); if (f) log('qrcode saved', f, 'ready'); }
  onQRCodeSessionUserScaned`)
    .replace(/  onQRCodeSessionFailed\([\s\S]*?  onLogoutSucceed/, `  onQRCodeSessionFailed(...args) { guard.check(args); guard.stop(); }
  onLoginFailed() { guard.stop('login'); }
  onPasswordLoginFailed() { guard.stop('password'); }
  onQRCodeSessionQuickLoginFailed() { guard.stop('quick'); }
  OnConfirmUnusualDeviceFailed() { guard.stop('device'); }
  onQQLoginNumLimited() { guard.stop('restricted'); }
  onLogoutSucceed`)
    .replace("log('login: state', args[0]);", 'guard.check(args);')
    .replace("log('engine: onShowErrUITips', args[0]);", 'guard.check(args);')
    .replace("log('login: already logged in', userid);", "guard.stop('conflict');")
    .replace('accepted = !!result', 'guard.check(result);\n      accepted = !!result')
    .replace("log('login: quick exception', e.message);", "guard.check(e.message); guard.stop('quick');")
    .replace(/      log\('login: quick accepted without event[^\n]*\n      return [^\n]*/, "      guard.stop('unconfirmed');")
    .replace("log('login: quick login failed; falling back to QR');", "guard.stop('quick');")
    .replace(/  let requested = false;[\s\S]*?  const event = await Promise.race/, `  guard.request(loginService);
  const event = await Promise.race`)
    .replace("throw new Error('login timeout');", 'guard.stop();')
    .replace('  ctx.self = await loginSequence(ctx);', '  ctx.self = await loginSequence(ctx);\n  guard.success(ctx.self.uin);')
    .replace('    headless: true,', "    onForcedOffline: () => guard.stop('kicked'),\n    headless: true,")],
  'scripts/proto_bridge.js': ['a01da3cd95bb1313d6afedab461ad497edf14e2ee8fb9bd2b900441e488f83fb', s => s
    .replace(/  function fileInfoOf\(file, name\) \{[\s\S]*?    let fileName =/, `  function fileInfoOf(file, name) {
    const hash = crypto.createHash('md5');
    const block = Buffer.allocUnsafe(1024 * 1024);
    const fd = fs.openSync(file, 'r');
    let size = 0;
    try {
      for (;;) {
        const n = fs.readSync(fd, block, 0, block.length, null);
        if (!n) break;
        hash.update(block.subarray(0, n));
        size += n;
      }
    } finally { fs.closeSync(fd); }
    const md5 = hash.digest('hex');
    let fileName =`)
    .replace('return { md5: md5, size: buf.length, fileName: fileName };', 'return { md5, size, fileName };')
    .replace('file: text(ptt.fileName),', 'file: text(ptt.fileName), path: text(ptt.filePath), file_uuid: text(ptt.fileUuid),')
    .replace('onKickedOffLine: (info) => emit({', 'onKickedOffLine: (info) => { try { emit({')
    .replace('self_id: currentSelf().uin, payload: info || {}\n      })', 'self_id: currentSelf().uin, payload: info || {}\n      }); } finally { fileConfig.onForcedOffline?.(); } }')],
  'qqproto/index.js': ['ed6848ac7f1909c672eea01bebbc23c8678ca2d41018c2dbe0109907ceac9413', s => s
    .replace('mediaRoots: [...new Set([resolveRepoPath(), os.homedir(), ...options.uiDirs])],',
      "mediaRoots: [...new Set([resolveRepoPath(), os.homedir(), ...(options.instance ? [path.resolve(options.instance, '..', 'data')] : []), ...(options.configFile ? [path.resolve(path.dirname(options.configFile), '..', 'data')] : []), ...options.uiDirs])],")
    .replace(/      const who = event.sender [^\n]*\n      logger.debug\(`event [^\n]*/, "      logger.debug('message', event.is_group ? 'group' : 'private');")],
  'qqproto/protocols/onebot11/events.js': ['1c95f8567a1d45b51f857e6c1610fbfe72062bdbdd810a62d064cd4fea6311c0', s => s
    .replace("      group_id: num(event.group_id),\n      user_id: senderUin",
      "      group_id: num(event.group_id),\n      user_id: senderUin,\n      real_seq: str(event.sequence),\n      message_seq: num(event.sequence)")],
  'qqproto/protocols/onebot11/actions.js': ['370518850cc24c14906017f605ec036ec2f05c147f99bf84acf83382cf0ad5bb', s => s
    .replace("const { validFileName }", "const { getMedia, privateFile } = require('../../../../media.cjs');\nconst { validFileName }")
    .replace('    upload_private_file: async', `    get_image: params => getMedia(core, store, 'image', params),
    get_record: params => getMedia(core, store, 'record', params),
    upload_private_file: async`)
    .replace("const file=await core.files.resolve(str(required(params,'file')));\n      const result=await kernel('upload_private_file'", "const file=await privateFile(core.files,str(required(params,'file')));\n      const result=await kernel('upload_private_file'")
    .replace(/      if \(retcode === RC.INTERNAL\) logger.error[^\n]*\n      else logger.debug[^\n]*/, "      logger.debug('OneBot action failed', retcode);")]
};
const files = new Map();
for (const name of fs.readdirSync(input, {recursive:true})) {
  const key = name.split(path.sep).join('/');
  if (!edits[key] && !/^qqproto\/.*\.js$/.test(key)) continue;
  const bytes = fs.readFileSync(path.join(input, name));
  let text = bytes.toString('utf8');
  if (edits[key]) {
    const [expected, transform] = edits[key];
    if (crypto.createHash('sha256').update(bytes).digest('hex') !== expected) throw Error(`上游版本不符 ${key}`);
    text = transform(text);
  }
  new vm.Script(text, {filename:key});
  files.set(key,text);
}
for (const key of Object.keys(edits)) if (!files.has(key)) throw Error(`缺少 ${key}`);
for (const [name,text] of files) {
  const dest = path.join(output,name);
  fs.mkdirSync(path.dirname(dest), {recursive:true});
  if (fs.existsSync(dest)) {
    if (fs.readFileSync(dest,'utf8') !== text) throw Error(`已有不同副本 ${name}`);
  } else fs.writeFileSync(dest,text,{flag:'wx'});
}
console.log(`JS 解析通过 ${files.size} 个文件`);
