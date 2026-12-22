'use strict';
const fs = require('node:fs');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { fileURLToPath } = require('node:url');

async function privateFile(files, raw) {
  // 网络和内联数据仍交给原解析器，本机附件只验证实际可读性。
  const ref = raw.trim();
  const remote = /^(?:https?:|base64:|data:|\/download\?)/i.test(ref);
  if (remote) return files.resolve(ref);
  const file = /^file:/i.test(ref) ? fileURLToPath(ref) : ref;
  const local = path.resolve(file);
  const stat = await fs.promises.stat(local);
  if (!stat.isFile() || !stat.size) throw Error('私聊附件必须是非空的普通文件');
  const handle = await fs.promises.open(local, 'r');
  try {
    if (!(await handle.read(Buffer.alloc(1), 0, 1, 0)).bytesRead) throw Error('私聊附件不可读');
  } finally {
    await handle.close();
  }
  return local;
}

// 仅按收到过的消息段查找，绝不把请求里的 file 当成本机路径读取。
async function getMedia(core, store, type, params) {
  const id = String(params.file_id || params.file || '');
  if (!id) throw Error('缺少媒体标识');
  const matches = new Map();
  for (const event of store.messages.values()) {
    if (event.synthetic || event.type !== 'message') continue;
    for (const { type: kind, data } of event.elements || []) {
      if (kind !== type || !data || ![data.file, data.file_uuid, data.md5].includes(id)) continue;
      const key = data.md5 || data.file_uuid || event.message_id;
      matches.set(key, { event, data });
    }
  }
  if (matches.size !== 1) throw Error('未找到唯一的媒体消息');
  let { event, data } = matches.values().next().value;
  if (type === 'image' && core.hydrateMessage) {
    const hydrated = await core.hydrateMessage(event);
    data = hydrated.elements[event.elements.findIndex(el => el.data === data)].data;
  }
  const file = data.path;
  if (!file || !path.isAbsolute(file) || /^[\\/]{2}/.test(file) || data.thumb) throw Error('原始媒体未就绪');
  const stat = await fs.promises.lstat(file);
  if (!stat.isFile() || !stat.size || stat.size > 30 * 1024 ** 2) throw Error('无效的媒体文件或超过 30 MiB');
  const bytes = await fs.promises.readFile(file);
  if (bytes.length !== stat.size || (data.file_size && Number(data.file_size) !== bytes.length)) throw Error('媒体大小不一致');
  if (data.md5 && createHash('md5').update(bytes).digest('hex') !== String(data.md5).toLowerCase()) throw Error('媒体校验失败');
  if (type === 'record') {
    const format = String(params.out_format || '').toLowerCase();
    const wav = bytes.length >= 44 && bytes.toString('ascii', 0, 4) === 'RIFF' && bytes.toString('ascii', 8, 12) === 'WAVE';
    const silk = bytes.length > 10 && bytes.subarray(0, 10).includes('#!SILK_V3');
    const amr = bytes.subarray(0, 6).includes('#!AMR');
    const actual = wav ? 'wav' : silk ? 'silk' : amr ? 'amr' : '';
    if (!actual || (format && actual !== format)) throw Error('语音格式不匹配，当前无转码器');
  } else if (!require('./source/qqproto/lib/image-source').sniffImage(bytes)) throw Error('图片格式不支持');
  return { file, file_name: path.basename(file), file_size: bytes.length, base64: bytes.toString('base64'), url: core.localFileUrl?.(file) };
}
module.exports = { privateFile, getMedia };
