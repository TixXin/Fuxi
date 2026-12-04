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

test('stashMeta + Bot.normalize 透传 fuxi_context、fuxi_thinking 和 fuxi_assistant，不污染 msg.text', () => {
  const key = fuxiContext.stashMeta({
    chat_id: 'g1@chatroom',
    msg_id: 'm123',
    text: '怎么配置代理',
    fuxi_context: '【代理】支持系统代理',
    fuxi_thinking: true,
    fuxi_assistant: true,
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
  assert.equal(norm.fuxiAssistant, true);
});

test('sanitizeAssistantMemory 剔除人物卡「没聊完」并加时效提示；非产品助手群不受影响', () => {
  const memWithOnlyThread = [
    '【这个聊天里的 TA】',
    '- 没聊完：插件的开发者调试方式还没得到解答',
    '',
    '【这段之前聊过】',
    '煜哥决定下个版本做出插件调试方式，等煜哥确定是走文档还是调试面板。',
    '',
    '（这些只来自当前这个聊天；别提别的聊天里的事，被问到就说“这个我不清楚”。）',
  ].join('\n');

  const cleaned = fuxiContext.sanitizeAssistantMemory(memWithOnlyThread);
  assert.doesNotMatch(cleaned, /没聊完/);
  assert.doesNotMatch(cleaned, /【这个聊天里的 TA】/);
  assert.match(cleaned, /【这段之前聊过】/);
  assert.match(cleaned, /【历史记忆时效提示】/);
  assert.ok(cleaned.indexOf('【历史记忆时效提示】') < cleaned.indexOf('（这些只来自当前这个聊天'));

  // 有性格/偏好时保留人物卡头部，只删「没聊完」
  const memWithTrait = [
    '【这个聊天里的 TA】',
    '- 性格：说话直接',
    '- 没聊完：旧 bug 尚未修复',
    '',
    '（这些只来自当前这个聊天；别提别的聊天里的事，被问到就说“这个我不清楚”。）',
  ].join('\n');
  const cleanedTrait = fuxiContext.sanitizeAssistantMemory(memWithTrait);
  assert.match(cleanedTrait, /【这个聊天里的 TA】\n- 性格：说话直接/);
  assert.doesNotMatch(cleanedTrait, /没聊完/);

  // 人物卡里只有「没聊完」且无事件/摘要时整块清空
  const onlyThread = [
    '【这个聊天里的 TA】',
    '- 没聊完：旧问题还没解决',
    '',
    '（这些只来自当前这个聊天；别提别的聊天里的事，被问到就说“这个我不清楚”。）',
  ].join('\n');
  assert.equal(fuxiContext.sanitizeAssistantMemory(onlyThread), '');

  // buildTurns：仅在 fuxiAssistant=true 时生效，普通私聊原样保留「没聊完」
  const groupTurn = context.buildTurns(
    { chatId: 'g1', chatType: 'group', senderId: 'u1', senderName: 'zhanchen', text: '右键没有暗黑模式', fuxiAssistant: true },
    [],
    memWithOnlyThread,
    '',
  );
  assert.doesNotMatch(groupTurn[0].content, /没聊完/);
  assert.match(groupTurn[0].content, /【历史记忆时效提示】/);

  const privateTurn = context.buildTurns(
    { chatId: 'u1', chatType: 'private', senderId: 'u1', senderName: '煜哥', text: '早' },
    [],
    memWithOnlyThread,
    '',
  );
  assert.match(privateTurn[0].content, /没聊完/);
  assert.doesNotMatch(privateTurn[0].content, /【历史记忆时效提示】/);
});

test('trimAtBoundary 在句/行/分句边界平滑收尾，不切半词、不留半个反引号、保留控制标记', () => {
  const sample =
    '是我说岔了，道歉。我刚翻了 release 说明，调试功能确实在 beta 里已经有了：\n\n' +
    '- beta.1 就有 `fuyu-plugin dev`，终端实时打日志，重新构建后浮屿自动重载；还有 `fuyu-plugin logs` 和 `dev --inspect` 打断点。\n' +
    '- beta.2 又加了设置 → 插件里开发中插件旁边的「日志」「重新加载」按钮，有新报错插件名旁冒红点；各窗口的 console 输出和报错也进开发日志，会标是哪个窗口；还有个 `fuyu-plugin data` 看插件存的数据、设置和密钥名，`--reset` 重置成刚装好的样子。\n\n' +
    '上次是我没查清楚就说「下个版本会做」，这锅我背。';

  const cut260 = fuxiContext.trimAtBoundary(sample, 260);
  assert.ok(Array.from(cut260).length <= 260);
  assert.ok(!cut260.endsWith('、设'));
  assert.ok(cut260.endsWith('会标是哪个窗口'));
  assert.equal((cut260.match(/`/g) || []).length % 2, 0);

  // 带控制标记时保留 [[sticker:...]]
  const withTag = '第一句说完了。第二句也非常长，里面有很多详细解释用来超过限制，测试是不是保留贴纸标记。 [[sticker:apology]]';
  const cutTag = fuxiContext.trimAtBoundary(withTag, 25);
  assert.match(cutTag, /\[\[sticker:apology\]\]$/);
  assert.match(cutTag, /第一句说完了/);

  // 日记标记不截断
  const diary = '看看那天 [[diary:2026-12-01]] ' + '字'.repeat(300);
  assert.equal(fuxiContext.trimAtBoundary(diary, 50), diary);
});

test('_finalizeOnce 对 fuxiThinking 群答疑放宽字数上限不截断，普通群回复则平滑截断且还原配置', () => {
  const makeBot = (groupMaxChars) => {
    const bot = Object.create(Bot.prototype);
    bot.config = {
      persona: { name: '浮汐', emoji: '少' },
      chat: { groupMaxChars, privateMaxChars: 160, maxBubbles: 2, discussionMaxChars: 600 },
    };
    bot.store = { appendMessage() {}, checkpoint() {} };
    bot.now = () => new Date();
    bot.rng = () => 0.99;
    bot.logger = null;
    return bot;
  };

  const fullReply =
    '是我说岔了，道歉。我刚翻了 release 说明，调试功能确实在 beta 里已经有了：\n\n' +
    '- beta.1 就有 `fuyu-plugin dev`，终端实时打日志，重新构建后浮屿自动重载；还有 `fuyu-plugin logs` 和 `dev --inspect` 打断点。\n' +
    '- beta.2 又加了设置 → 插件里开发中插件旁边的「日志」「重新加载」按钮，有新报错插件名旁冒红点；各窗口的 console 输出和报错也进开发日志，会标是哪个窗口；还有个 `fuyu-plugin data` 看插件存的数据、设置和密钥名，`--reset` 重置成刚装好的样子。\n\n' +
    '上次是我没查清楚就说「下个版本会做」，这锅我背。';

  // 1) fuxiThinking=true（产品答疑/版本说明）：335 字完整发出不截断，且 groupMaxChars 恢复为 260
  const bot1 = makeBot(260);
  const b1 = bot1._finalizeOnce(
    { action: 'reply', key: 'wechat:g:1', msg: { chatType: 'group', senderId: 'u1', fuxiThinking: true } },
    fullReply,
  );
  assert.equal(bot1.config.chat.groupMaxChars, 260);
  assert.equal(b1.length, 2);
  assert.match(b1.join('\n'), /--reset/);
  assert.match(b1.join('\n'), /这锅我背/);

  // 2) 普通群回复（fuxiThinking=false，groupMaxChars=260）：按分句边界截断，绝不断在「、设」
  const bot2 = makeBot(260);
  const b2 = bot2._finalizeOnce(
    { action: 'reply', key: 'wechat:g:1', msg: { chatType: 'group', senderId: 'u1', fuxiThinking: false } },
    fullReply,
  );
  assert.equal(bot2.config.chat.groupMaxChars, 260);
  const joined2 = b2.join('\n');
  assert.ok(!joined2.includes('、设'));
  assert.match(joined2, /会标是哪个窗口$/);
});
