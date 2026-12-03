'use strict';
// 浮汐新增（不属于上游）：隔离每轮桥接参考资料与历史记忆、清理 @ 提及误解析、支持按需开启深度思考。
//
// 1. 隔离 RAG / 行为提示（fuxi_context）：
//    以前桥接把「以下是浮屿说明资料」「群友在反馈…没再 @ 你」直接拼在 payload.text 末尾，导致：
//    - 44%+ 的群聊 messages.jsonl 字节全是重复资料和系统提示，严重挤占 dialogueBudget；
//    - 模型常把这些段落误当成群友发的文字；
//    - 上游 extractMentionNames 把「没再 @ 你；结合上文…」解析成 @ 提及对象。
//    现在桥接只把纯用户话放进 payload.text，把当轮资料和行为提示放进 payload.fuxi_context；
//    这里通过 Gateway.handleInbound → Bot.normalize → context.buildTurns 把它注入本轮 tailBlock，
//    绝不写入 messages.jsonl，也不破坏 system 前缀缓存。
// 2. 清理历史里的旧污染：
//    已落盘的旧消息里还残留着以前拼进去的 RAG 资料和行为提示，buildTurns 时顺手剥掉，
//    同时滤掉 mentionedNames 里混进来的指令片段或 OCR 噪音，立刻释放上下文空间。
// 3. 净化 @ 提及提取（mentions.extractMentionNames）：
//    抽 @ 名字前先去掉截图识别、引用内容和旧注入段落，避免 OCR 里的「@8.86%」或提示词里的
//    「@ 你；…」污染 mentionedNames。
// 4. 按需思考（fuxi_thinking）：
//    复杂产品答疑时桥接可传 fuxi_thinking=true；用 AsyncLocalStorage 在单轮 _handleOnce
//    作用域内为 purpose='chat' 打开 thinking，不影响日常闲聊与并发会话。
//
// 须在 require('../src/pipeline/chat') 之前 install()：chat.js 加载时会解构 core/mentions。

const { AsyncLocalStorage } = require('node:async_hooks');
const { ownWords } = require('./intent');

const turnStore = new AsyncLocalStorage();
const pendingMeta = new Map();

// 匹配历史消息里旧版桥接拼在末尾的资料/指令块（不伤正常正文、图片内容和引用内容）
const INJECTED_SUFFIX_RE = /\n{1,2}（(?:以下是浮屿|相关浮屿|浮屿资料里没找到|浮屿仓库的|群友在反馈浮屿|对方正在接着刚才的对话|对方正在补充刚才反馈|群里在聊浮屿|群里没直接 @|这位群友在追问自己之前报过|提示：未能看清|注意：图里内容未能看清)[\s\S]*$/;

const BAD_MENTION_RE = /[；;（）()％%/\\]|^你$/;

/** 去掉旧版桥接拼在正文末尾的资料块和行为提示（保留用户原话、图片识别和引用）。 */
function stripInjectedSuffix(text) {
  const s = String(text || '');
  if (!s) return '';
  return s.replace(INJECTED_SUFFIX_RE, '').trimEnd();
}

/** 过滤 mentionedNames 里的明显非人名噪音（旧提示词片段、OCR 百分比、代词「你」）。 */
function cleanMentionList(list) {
  if (!Array.isArray(list) || !list.length) return [];
  return list.filter((item) => {
    const s = String(item || '').trim();
    if (!s || s.length > 24) return false;
    return !BAD_MENTION_RE.test(s);
  });
}

/** 抽 @ 提及前只看用户自己打的字：去掉图片识别、引用和任何注入尾注。 */
function textForMentions(text) {
  return ownWords(stripInjectedSuffix(text));
}

function metaKey(chatId, msgId) {
  const cid = String(chatId || '');
  const mid = String(msgId || '');
  return mid ? `id:${cid}:${mid}` : '';
}

function stashMeta(payload) {
  if (!payload || typeof payload !== 'object') return '';
  const body = payload.data && typeof payload.data === 'object' && !Array.isArray(payload.data)
    ? { ...payload, ...payload.data }
    : payload;
  const fuxiContext = String(body.fuxi_context ?? body.fuxiContext ?? '').trim().slice(0, 3200);
  const fuxiThinking = body.fuxi_thinking === true || body.fuxiThinking === true;
  if (!fuxiContext && !fuxiThinking) return '';
  const chatId = body.chat_id ?? body.chatId ?? body.room_id ?? body.roomId ?? body.sender_id ?? body.user_id ?? '';
  const msgId = body.msg_id ?? body.msgId ?? body.message_id ?? body.id ?? '';
  const key = metaKey(chatId, msgId);
  if (!key) return '';
  pendingMeta.set(key, { fuxiContext, fuxiThinking, at: Date.now() });
  // 防止极端异常残留泄漏内存
  if (pendingMeta.size > 200) {
    const cutoff = Date.now() - 120000;
    for (const [k, v] of pendingMeta) {
      if (v.at < cutoff) pendingMeta.delete(k);
    }
  }
  return key;
}

function peekMeta(msg) {
  if (!msg || typeof msg !== 'object') return null;
  const directCtx = String(msg.fuxiContext || msg.fuxi_context || '').trim();
  const directThink = msg.fuxiThinking === true || msg.fuxi_thinking === true;
  if (directCtx || directThink) {
    return { fuxiContext: directCtx, fuxiThinking: directThink };
  }
  const key = metaKey(msg.chatId ?? msg.chat_id, msg.msgId ?? msg.msg_id);
  return key ? (pendingMeta.get(key) || null) : null;
}

function withFuxiContext(msg, tailBlock) {
  const ctx = String((msg && msg.fuxiContext) || '').trim();
  if (!ctx) return tailBlock;
  const block = '【本轮系统参考资料与回复提示（系统提供，非群友发言）】\n' + ctx;
  const tail = String(tailBlock || '').trim();
  return tail ? tail + '\n\n' + block : block;
}

function sanitizeHistory(history) {
  if (!Array.isArray(history) || !history.length) return history;
  let changed = false;
  const out = history.map((ev) => {
    if (!ev || typeof ev !== 'object') return ev;
    const rawText = typeof ev.text === 'string' ? ev.text : '';
    const cleanedText = ev.role === 'user' ? stripInjectedSuffix(rawText) : rawText;
    const rawMentions = ev.mentionedNames;
    const cleanedMentions = Array.isArray(rawMentions) ? cleanMentionList(rawMentions) : rawMentions;
    const textChanged = cleanedText !== rawText;
    const mentionsChanged = Array.isArray(rawMentions) && cleanedMentions.length !== rawMentions.length;
    if (!textChanged && !mentionsChanged) return ev;
    changed = true;
    return {
      ...ev,
      text: cleanedText,
      ...(Array.isArray(rawMentions) ? { mentionedNames: cleanedMentions } : {}),
    };
  });
  return changed ? out : history;
}

let installed = false;

function install() {
  if (installed) return;
  installed = true;

  // 1) 包一层 core/mentions.extractMentionNames（须在 chat.js 加载前）
  const mentions = require('../src/core/mentions');
  const origExtract = mentions.extractMentionNames;
  if (origExtract && !origExtract.__fuxiClean) {
    const wrappedExtract = function extractMentionNames(text, aliases) {
      return cleanMentionList(origExtract(textForMentions(text), aliases));
    };
    wrappedExtract.__fuxiClean = true;
    mentions.extractMentionNames = wrappedExtract;
  }

  // 2) 包一层 core/context.buildTurns：清理历史旧污染 + 把 fuxiContext 放进本轮 tailBlock
  const context = require('../src/core/context');
  const origBuildTurns = context.buildTurns;
  if (origBuildTurns && !origBuildTurns.__fuxiContext) {
    const wrappedBuildTurns = function buildTurns(msg, history, memoryBlock, tailBlock, timeZone) {
      const cleanHist = sanitizeHistory(history);
      const nextMsg = msg && Array.isArray(msg.mentionedNames)
        ? { ...msg, mentionedNames: cleanMentionList(msg.mentionedNames) }
        : msg;
      return origBuildTurns(nextMsg, cleanHist, memoryBlock, withFuxiContext(nextMsg, tailBlock), timeZone);
    };
    wrappedBuildTurns.__fuxiContext = true;
    context.buildTurns = wrappedBuildTurns;
  }

  // 3) 包一层 Gateway.prototype.handleInbound：从 webhook payload 暂存 fuxi_context / fuxi_thinking
  const { Gateway } = require('../src/adapters/gateway');
  const origInbound = Gateway.prototype.handleInbound;
  if (origInbound && !origInbound.__fuxiContext) {
    const wrappedInbound = async function handleInbound(payload, opts) {
      const key = stashMeta(payload);
      try {
        return await origInbound.call(this, payload, opts);
      } finally {
        if (key) pendingMeta.delete(key);
      }
    };
    wrappedInbound.__fuxiContext = true;
    Gateway.prototype.handleInbound = wrappedInbound;
  }

  // 4) 包一层 Bot.prototype.normalize & _handleOnce：透传 fuxiContext，按需开启 thinking
  const { Bot } = require('../src/pipeline/chat');
  const origNormalize = Bot.prototype.normalize;
  if (origNormalize && !origNormalize.__fuxiContext) {
    const wrappedNormalize = function normalize(rawMsg) {
      const out = origNormalize.call(this, rawMsg);
      const meta = peekMeta(rawMsg) || peekMeta(out);
      if (meta) {
        if (meta.fuxiContext) out.fuxiContext = meta.fuxiContext;
        if (meta.fuxiThinking) out.fuxiThinking = true;
      }
      return out;
    };
    wrappedNormalize.__fuxiContext = true;
    Bot.prototype.normalize = wrappedNormalize;
  }

  const origHandleOnce = Bot.prototype._handleOnce;
  if (origHandleOnce && !origHandleOnce.__fuxiThinking) {
    const wrappedHandleOnce = function _handleOnce(rawMsg, opts) {
      const meta = peekMeta(rawMsg);
      if (!meta || !meta.fuxiThinking) {
        return origHandleOnce.call(this, rawMsg, opts);
      }
      return turnStore.run({ fuxiThinking: true }, () => origHandleOnce.call(this, rawMsg, opts));
    };
    wrappedHandleOnce.__fuxiThinking = true;
    Bot.prototype._handleOnce = wrappedHandleOnce;
  }

  // 5) 包一层 DeepSeekClient.prototype.complete：仅在当前异步上下文 fuxiThinking=true 且 purpose='chat' 时开思考
  const { DeepSeekClient } = require('../src/llm/client');
  const origComplete = DeepSeekClient.prototype.complete;
  if (origComplete && !origComplete.__fuxiThinking) {
    const wrappedComplete = function complete(params) {
      const store = turnStore.getStore();
      if (store && store.fuxiThinking && params && params.purpose === 'chat' && params.thinking === undefined) {
        return origComplete.call(this, { ...params, thinking: true });
      }
      return origComplete.call(this, params);
    };
    wrappedComplete.__fuxiThinking = true;
    DeepSeekClient.prototype.complete = wrappedComplete;
  }
}

module.exports = {
  install,
  stripInjectedSuffix,
  cleanMentionList,
  textForMentions,
  withFuxiContext,
  sanitizeHistory,
  stashMeta,
  peekMeta,
  turnStore,
};
