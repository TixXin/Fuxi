'use strict';
// 主人私聊须知 + 桥接补记接口的单元测试：node --test kernel/fuxi/test/
const test = require('node:test');
const assert = require('node:assert/strict');
const owner = require('../owner');
const { noteEntry } = require('../note');

owner.install();
const context = require('../../src/core/context');

test('主人私聊在本轮状态末尾带上须知，群聊和非主人不带', () => {
  const history = [
    { role: 'user', text: '/fix 49 y' },
    { role: 'assistant', text: 'FB-49 → issue #1370，已派给 Mac 后台修复' },
    { role: 'assistant', text: '【代理出 PR 了】PR #1371：待办每日重复失效\nhttps://github.com/TixXin/Fuyu/pull/1371' },
  ];
  const turns = context.buildTurns({ isMaster: true, chatType: 'private', text: '合并' }, history, '', '【本轮状态】心情不错');
  const last = turns[turns.length - 1].content;
  assert.match(last, /^合并/);
  assert.match(last, /【本轮状态】心情不错\n\n【和主人私聊须知】/);
  assert.match(last, /不要让主人去发 \/反馈/);
  // 自身状态是真的、必须用；不许空头承诺
  assert.match(last, /【浮汐实时自身状态】是系统刚读出来的真实数据/);
  assert.match(last, /不许说「查不到」「读不了」「没接口」/);
  assert.match(last, /不许答应「跑完私发你」/);
  // 桥接补记的指令和通知都在历史里，模型能看到「合并」接的是哪条
  assert.deepEqual(turns.map((t) => t.role), ['user', 'assistant', 'assistant', 'user']);
  assert.match(turns[2].content, /pull\/1371/);

  const stranger = context.buildTurns({ isMaster: false, chatType: 'private', text: '合并' }, [], '', '');
  assert.doesNotMatch(stranger[stranger.length - 1].content, /私聊须知/);
  const group = context.buildTurns({ isMaster: true, chatType: 'group', text: '合并', chatId: 'g' }, [], '', '');
  assert.doesNotMatch(group[0].content, /私聊须知/);
});

test('install 重复调用不会套两层', () => {
  owner.install();
  const turns = context.buildTurns({ isMaster: true, chatType: 'private', text: 'hi' }, [], '', '');
  const last = turns[turns.length - 1].content;
  assert.equal(last.split('【和主人私聊须知】').length, 2);
});

test('noteEntry：桥接通知记成 assistant，主人指令记成 user，按私聊/群聊分会话', () => {
  const a = noteEntry({ chat: 'wxid_owner', text: '【代理出 PR 了】PR #1371', id: 'abc', ts: 1700000000000 }, '浮汐');
  assert.equal(a.key, 'wechat:u:wxid_owner');
  assert.deepEqual(a.entry, { role: 'assistant', text: '【代理出 PR 了】PR #1371', ts: 1700000000000, msgId: 'note:abc', name: '浮汐' });

  const u = noteEntry({ chat: 'g@chatroom', group: true, role: 'user', text: '/fix 49 y', uid: 'wxid_owner', name: '煜哥' }, '浮汐');
  assert.equal(u.key, 'wechat:g:g@chatroom');
  assert.equal(u.entry.role, 'user');
  assert.equal(u.entry.uid, 'wxid_owner');
  assert.equal(u.entry.name, '煜哥');
  assert.ok(!('msgId' in u.entry));

  assert.equal(noteEntry({ chat: '', text: 'x' }), null);
  assert.equal(noteEntry({ chat: 'a\nb', text: 'x' }), null);
  assert.equal(noteEntry({ chat: 'wxid_owner', text: '   ' }), null);
  assert.equal(noteEntry({ chat: 'wxid_owner', text: 'x'.repeat(3000) }).entry.text.length, 1500);
});

test('POST /api/fuxi/note：验 token、落库、按 id 去重', async () => {
  const { PassThrough } = require('node:stream');
  const routes = {};
  require('../note')({ post: (path, fn) => { routes[path] = fn; } });
  const appended = [];
  const seen = new Set();
  const runtime = {
    config: { persona: { name: '浮汐' } },
    logger: { warn() {} },
    gateways: new Map([['wechat', { verifyToken: (req) => req.headers['x-bot-token'] === 'tok' }]]),
    store: {
      ensureSession() {},
      isDuplicate: (key, id) => seen.has(key + id),
      appendMessage: (key, entry) => { seen.add(key + entry.msgId); appended.push({ key, ...entry }); },
    },
  };
  const call = async (body, token = 'tok') => {
    const req = new PassThrough();
    req.headers = { 'x-bot-token': token };
    const res = { status: 0, body: null, writeHead(s) { this.status = s; }, end(b) { this.body = JSON.parse(b); } };
    const done = routes['/api/fuxi/note'](runtime, req, res);
    req.end(JSON.stringify(body));
    await done;
    return res;
  };
  assert.equal((await call({ chat: 'wxid_owner', text: 'x' }, 'bad')).status, 403);
  assert.equal((await call({ chat: '', text: 'x' })).status, 400);
  const ok = await call({ chat: 'wxid_owner', text: '【代理出 PR 了】', id: 'n1' });
  assert.deepEqual([ok.status, ok.body], [200, { ok: true }]);
  const dup = await call({ chat: 'wxid_owner', text: '【代理出 PR 了】', id: 'n1' });
  assert.deepEqual(dup.body, { ok: true, duplicate: true });
  assert.equal(appended.length, 1);
  assert.equal(appended[0].key, 'wechat:u:wxid_owner');
  assert.equal(appended[0].role, 'assistant');
});
