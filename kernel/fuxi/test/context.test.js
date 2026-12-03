'use strict';
// 上下文隔离、历史净化、@ 提及清理与按需思考的单元测试：node --test kernel/fuxi/test/
const test = require('node:test');
const assert = require('node:assert/strict');

const fuxiContext = require('../context');
fuxiContext.install();

const mentions = require('../../src/core/mentions');
const context = require('../../src/core/context');
const { Bot } = require('../../src/pipeline/chat');

test('extractMentionNames 不再把截图 OCR 或旧注入提示里的 @ 当成群友', () => {
  const ocrMsg = '[图片]（图片内容：截图文字(OCR)：未标题-1@8.86%（RGB / 工厂背书.psd@58.9%（RGB/8））';
  assert.deepEqual(mentions.extractMentionNames(ocrMsg, ['浮汐']), []);

  const legacyHint = '大部分吧\n\n（对方正在接着刚才的对话补充细节或回答你的问题，没再 @ 你；结合上文简短自然地确认已补充记下即可）';
  assert.deepEqual(mentions.extractMentionNames(legacyHint, ['浮汐']), []);

  const normal = '@煜哥 这个问题你看下';
  assert.deepEqual(mentions.extractMentionNames(normal, ['浮汐']), ['煜哥']);
});

test('stripInjectedSuffix 剥掉旧版注入的资料和行为提示，但保留原话、图片和引用', () => {
  const raw = '谢谢\n\n（以下是浮屿的说明资料，回答问题时以它为准）\n【交流群 › 浮汐每晚自动换】\n/换码';
  assert.equal(fuxiContext.stripInjectedSuffix(raw), '谢谢');

  const withImg = '有个报错\n[图片]（图片内容：TLS error 10054）\n\n（群友在反馈浮屿的问题或建议，没直接 @ 你；请自然接住）';
  assert.equal(fuxiContext.stripInjectedSuffix(withImg), '有个报错\n[图片]（图片内容：TLS error 10054）');

  const withQuote = '是的\n（引用 煜哥 的消息：收到）\n\n（对方正在接着刚才的对话补充细节，没再 @ 你；）';
  assert.equal(fuxiContext.stripInjectedSuffix(withQuote), '是的\n（引用 煜哥 的消息：收到）');
});

test('buildTurns 把 fuxiContext 放进本轮尾部，且清洗历史里的旧污染', () => {
  const history = [
    {
      role: 'user',
      name: '阿海',
      uid: 'u1',
      text: '谢谢\n\n（以下是浮屿的说明资料）\n【交流群 › 浮汐每晚自动换】\n/换码',
      mentionedNames: ['你；结合上文简短自然地确认', '煜哥'],
    },
  ];
  const msg = {
    chatId: 'g1',
    chatType: 'group',
    senderId: 'u2',
    senderName: '俊',
    text: '快捷键怎么改',
    fuxiContext: '【快捷键】默认 Alt+A',
    mentionedNames: ['你', '8.86%（RGB'],
  };
  const turns = context.buildTurns(msg, history, '', '【本轮状态】正常');
  const content = turns[0].content;
  assert.doesNotMatch(content, /浮汐每晚自动换/);
  assert.doesNotMatch(content, /你；结合上文/);
  assert.match(content, /"内容":"谢谢"/);
  assert.match(content, /【本轮系统参考资料与回复提示（系统提供，非群友发言）】\n【快捷键】默认 Alt\+A/);
  // 原历史对象本身没有被原地修改
  assert.match(history[0].text, /浮汐每晚自动换/);
});

test('stashMeta + Bot.normalize 透传 fuxi_context 和 fuxi_thinking，不污染 msg.text', () => {
  const key = fuxiContext.stashMeta({
    chat_id: 'g1@chatroom',
    msg_id: 'm123',
    text: '怎么配置代理',
    fuxi_context: '【代理】支持系统代理',
    fuxi_thinking: true,
  });
  assert.ok(key);
  const bot = Object.create(Bot.prototype);
  const norm = bot.normalize({
    platform: 'wechat',
    chatId: 'g1@chatroom',
    chatType: 'group',
    senderId: 'u1',
    senderName: '张三',
    text: '怎么配置代理',
    msgId: 'm123',
  });
  assert.equal(norm.text, '怎么配置代理');
  assert.equal(norm.fuxiContext, '【代理】支持系统代理');
  assert.equal(norm.fuxiThinking, true);
});
