'use strict';
const fs = require('node:fs');
const path = require('node:path');

// 每次启动只有一个实例。普通网络事件不释放已经用掉的取码额度。
function loginGuard(directory, qq, qrFile, exit, now = Date.now) {
  if (!/^[1-9]\d{4,11}$/.test(qq)) throw Error('缺少明确的登录账号');
  fs.mkdirSync(directory, { recursive: true });
  const marker = path.join(directory, `${qq}.txt`);
  const block = path.join(directory, `${qq}.blocked`);
  const used = path.join(directory, `${qq}.pending`);
  let requested = false, pictured = false, stopped = false, online = false;
  function stop(reason = 'qr') {
    if (stopped) return;
    stopped = true;
    try {
      if (reason !== 'qr') fs.writeFileSync(block, reason);
      fs.writeFileSync(marker, new Date(now()).toISOString());
      fs.rmSync(used, { force: true });
      fs.rmSync(qrFile, { force: true });
    } finally {
      exit(75);
    }
  }
  if (fs.existsSync(block)) throw Error('账号已锁定，需人工核查');
  if (fs.existsSync(marker)) {
    const paused = Date.parse(fs.readFileSync(marker, 'utf8').trim());
    if (!Number.isFinite(paused) || now() - paused < 900000) throw Error('扫码暂停中');
  }
  if (fs.existsSync(used)) stop();
  return {
    stop,
    check(value) {
      const seen = new WeakSet();
      const info = JSON.stringify(value, (_, v) => {
        if (v instanceof Error) return v.message;
        if (v && typeof v === 'object') {
          if (seen.has(v)) return undefined;
          seen.add(v);
        }
        return typeof v === 'bigint' ? String(v) : v;
      });
      if (/冻结|封禁|封号|限制|违规|强制下线|被踢|异地登录|其他设备登录|kick|frozen|banned|restricted|forced.?offline/i.test(info)) stop('restricted');
    },
    request(service) {
      if (requested || online || stopped) return stop();
      requested = true;
      try {
        fs.writeFileSync(used, '1', { flag: 'wx' });
        const result = service.getQRCodePicture();
        if (result === false) stop();
        if (result?.then) Promise.resolve(result).then(value => {
          if (!online && value === false) stop();
        }, () => { if (!online) stop(); });
      } catch { stop(); }
    },
    picture(value) {
      if (!requested || pictured || stopped || online) return stop();
      pictured = true;
      const bytes = Buffer.from(String(value?.pngBase64QrcodeData || '').replace(/^data:image\/png;base64,/i, ''), 'base64');
      if (bytes.subarray(0, 8).toString('hex') !== '89504e470d0a1a0a') return stop();
      try { fs.writeFileSync(qrFile, bytes, { mode: 0o600 }); return qrFile; } catch { stop(); }
    },
    success(uin) {
      if (String(uin) !== qq) return stop('identity');
      online = true;
      fs.rmSync(used, { force: true });
      fs.rmSync(qrFile, { force: true });
    }
  };
}
module.exports = { loginGuard };
