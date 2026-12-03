// 浮汐新增（不属于上游）：POST /api/fuxi/note {chat, group?, role?, text, uid?, name?, id?, ts?} → {ok}
//
// 浮汐说出去的话有两条出口：内核 webhook 生成的回复（内核自己记得），和桥接层直接发的消息 ——
// 给主人的通知（代理出 PR、发版预览、反馈摘要）、/指令和主人自然语言指令的回复、定时消息、管理台代发。
// 后一类以前不进内核记忆：主人隔几个小时回一句「合并」，她不知道前文，只能瞎猜。
// 桥接层把这些话（role=assistant）和被它接走、没交给内核的主人发言（role=user）补记到同一个会话里。
'use strict';
const { json, readBody } = require('../src/http/util');
const { describeError } = require('../src/infra/errors');

const MAX_TEXT = 1500;

/** 校验并整理成 store.appendMessage 的一条记录；不合法返回 null。 */
function noteEntry(body, botName) {
  const chat = String((body && body.chat) || '').trim();
  const text = String((body && body.text) || '').trim().slice(0, MAX_TEXT);
  if (!chat || chat.length > 200 || /[\r\n]/.test(chat) || !text) return null;
  const group = body.group === true;
  const role = body.role === 'user' ? 'user' : 'assistant';
  const id = String(body.id || '').trim().slice(0, 100);
  const ts = Number(body.ts);
  const entry = {
    role,
    text,
    ts: Number.isFinite(ts) && ts > 0 ? ts : Date.now(),
    ...(id ? { msgId: 'note:' + id } : {}),
  };
  if (role === 'assistant') {
    entry.name = String(botName || '');
  } else {
    entry.uid = String(body.uid || '').slice(0, 100);
    entry.name = String(body.name || '').slice(0, 60);
  }
  return { key: `wechat:${group ? 'g' : 'u'}:${chat}`, group, entry };
}

module.exports = function register(router) {
  router.post('/api/fuxi/note', async (runtime, req, res) => {
    const body = await readBody(req);
    const gw = runtime.gateways && runtime.gateways.get('wechat');
    if (!gw || !gw.verifyToken(req, body)) return json(res, 403, { ok: false, error: '桥接 token 不正确' });
    const note = noteEntry(body, runtime.config.persona && runtime.config.persona.name);
    if (!note) return json(res, 400, { ok: false, error: '补记内容无效' });
    try {
      runtime.store.ensureSession(note.key, { platform: 'wechat', chatType: note.group ? 'group' : 'private' });
      if (note.entry.msgId && runtime.store.isDuplicate(note.key, note.entry.msgId)) {
        return json(res, 200, { ok: true, duplicate: true });
      }
      runtime.store.appendMessage(note.key, note.entry);
      return json(res, 200, { ok: true });
    } catch (err) {
      runtime.logger.warn('补记桥接消息失败：' + describeError(err));
      return json(res, 500, { ok: false, error: '补记失败' });
    }
  });
};
module.exports.noteEntry = noteEntry;
