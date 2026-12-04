'use strict';
// 浮汐新增（不属于上游）：隔离每轮桥接参考资料与历史记忆、清理 @ 提及误解析、
// 屏蔽产品助手群里的过期未闭环话题、按需开启深度思考、以及防半词硬截断。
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
// 3. 产品助手群记忆防过时（fuxi_assistant）：
//    上游人物卡的「- 没聊完：…」会把几周前的 bug / 需求一直当成未闭环话题喂给模型，
//    导致新版本已经上线或修复后仍主动翻旧账复述「下个版本会做 / 还没修」。
//    产品助手群的每一轮在 buildTurns 时剔除「- 没聊完：」并追加历史记忆时效提示。
// 4. 净化 @ 提及提取（mentions.extractMentionNames）：
//    抽 @ 名字前先去掉截图识别、引用内容和旧注入段落，避免 OCR 里的「@8.86%」或提示词里的
//    「@ 你；…」污染 mentionedNames。
// 5. 按需思考（fuxi_thinking）与防半词截断：
//    复杂产品答疑 / 版本说明时桥接可传 fuxi_thinking=true；单轮开启思考，并在 _finalizeOnce 中
//    放宽单轮字数上限（默认 600 字）且在句/行/分句边界平滑收尾，避免被上游拦腰截断在半个词上。
//
// 须在 require('../src/pipeline/chat') 之前 install()：chat.js 加载时会解构 core/mentions。

const { AsyncLocalStorage } = require('node:async_hooks');
const { ownWords } = require('./intent');

const turnStore = new AsyncLocalStorage();
const pendingMeta = new Map();

// 匹配历史消息里旧版桥接拼在末尾的资料/指令块（不伤正常正文、图片内容和引用内容）
const INJECTED_SUFFIX_RE = /\n{1,2}（(?:以下是浮屿|相关浮屿|浮屿资料里没找到|浮屿仓库的|群友在反馈浮屿|对方正在接着刚才的对话|对方正在补充刚才反馈|群里在聊浮屿|群里没直接 @|这位群友在追问自己之前报过|提示：未能看清|注意：图里内容未能看清)[\s\S]*$/;

const BAD_MENTION_RE = /[；;（）()％%/\\]|^你$/;

const MEMORY_FRESHNESS_NOTICE =
  '【历史记忆时效提示】以上事件与摘要仅作历史背景，可能已过时（旧问题可能已在新版本修复或上线）。' +
  '涉及浮屿版本、功能、排期、bug 状态时，严禁凭历史记忆主动翻旧账或复述「还没修 / 下个版本会做 / 还没定」，' +
  '只以本轮最新资料为准；对方没问旧事就别主动提。';

// 产品答疑 / 版本说明（fuxiThinking=true）在 _finalizeOnce 里允许的最小字数上限
const RESEARCH_MAX_CHARS = 600;
const HARD_MAX_CHARS = 4000;
const CONTROL_TAG_RE = /\[\[(?:silence|sticker):[^\]]{1,48}\]\]/gi;
const DIARY_TAG_RE = /\[\[diary:[^\]]{1,32}\]\]/i;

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

/**
 * 产品助手群专用：剔除人物卡里的「- 没聊完：…」行（避免新版本上线后仍翻旧账），
 * 并在剩余历史事件/摘要后补上时效提醒。
 */
function sanitizeAssistantMemory(memoryBlock) {
  const raw = String(memoryBlock || '').trim();
  if (!raw) return '';
  const sections = raw.split(/\n{2,}/);
  const kept = [];
  let scopeNotice = '';

  for (const sec of sections) {
    const trimmed = sec.trim();
    if (!trimmed) continue;
    if (/^（这些只来自当前这个聊天/.test(trimmed)) {
      scopeNotice = trimmed;
      continue;
    }
    if (trimmed.startsWith('【这个聊天里的 TA】')) {
      const lines = trimmed.split('\n').filter((line) => !/^\s*-\s*没聊完[：:]/.test(line));
      // 去掉「没聊完」后如果只剩标题行，整段丢弃
      if (lines.length <= 1) continue;
      kept.push(lines.join('\n'));
      continue;
    }
    kept.push(trimmed);
  }

  if (!kept.length) return '';
  kept.push(MEMORY_FRESHNESS_NOTICE);
  if (scopeNotice) kept.push(scopeNotice);
  return kept.join('\n\n');
}

/**
 * 在句子/换行/分句边界平滑裁断超长回复，避免上游按字符硬切在半个词上
 * （且上游还会剥掉末尾省略号，导致半截词直接裸露）。
 */
function trimAtBoundary(text, maxChars) {
  const raw = String(text == null ? '' : text);
  const limit = Math.max(20, Math.floor(Number(maxChars) || 0));
  if (!raw || !limit || DIARY_TAG_RE.test(raw)) return raw;

  const tags = [];
  const body = raw.replace(CONTROL_TAG_RE, (m) => {
    tags.push(m);
    return '';
  }).trim();

  const chars = Array.from(body);
  if (chars.length <= limit) return raw;

  const minKeep = Math.max(12, Math.floor(limit * 0.55));
  const head = chars.slice(0, limit);

  let cut = -1;
  // 1) 优先找最后一个完整句末或换行边界（不含英文句点，避免在 v0.3.16 / beta.2 处误切）
  for (let i = head.length - 1; i >= minKeep; i -= 1) {
    const ch = head[i];
    if (ch === '\n') {
      cut = i;
      break;
    }
    if (ch === '。' || ch === '！' || ch === '？' || ch === '!' || ch === '?') {
      cut = i + 1;
      break;
    }
  }

  // 2) 其次找主分句边界（分号/逗号），裁掉末尾标点避免悬空
  if (cut < 0) {
    for (let i = head.length - 1; i >= minKeep; i -= 1) {
      const ch = head[i];
      if (ch === '；' || ch === ';' || ch === '，' || ch === ',') {
        cut = i;
        break;
      }
    }
  }

  // 3) 再次找顿号并列边界（尽量不把「A、B 和 C」截成只剩 A）
  if (cut < 0) {
    for (let i = head.length - 1; i >= minKeep; i -= 1) {
      if (head[i] === '、') {
        cut = i;
        break;
      }
    }
  }

  // 3) 实在没有标点：按上限截断，尽量不劈开末尾的英文/代码词
  let trimmed;
  if (cut >= minKeep) {
    trimmed = head.slice(0, cut).join('').trimEnd();
  } else {
    let end = head.length;
    if (end < chars.length && /[A-Za-z0-9_./-]/.test(head[end - 1]) && /[A-Za-z0-9_./-]/.test(chars[end])) {
      let back = end - 1;
      while (back > minKeep && /[A-Za-z0-9_./-]/.test(head[back - 1])) back -= 1;
      if (back >= minKeep) end = back;
    }
    trimmed = head.slice(0, end).join('').trimEnd();
  }

  // 避免留下未闭合的行内反引号（如切断在 `fuyu-plugin data` 中间）
  const ticks = (trimmed.match(/`/g) || []).length;
  if (ticks % 2 === 1) {
    const lastTick = trimmed.lastIndexOf('`');
    if (lastTick >= minKeep) {
      trimmed = trimmed.slice(0, lastTick).trimEnd();
    } else {
      trimmed = trimmed.replace(/`([^`]*)$/, '$1').trimEnd();
    }
  }

  // 清掉末尾悬空的顿号/逗号/冒号/连字符
  trimmed = trimmed.replace(/[，,、；;：:\-—\s]+$/u, '').trimEnd();
  if (!trimmed) trimmed = head.slice(0, limit).join('').trimEnd();

  return tags.length ? `${trimmed} ${tags.join(' ')}`.trim() : trimmed;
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
  const fuxiAssistant = body.fuxi_assistant === true || body.fuxiAssistant === true;
  if (!fuxiContext && !fuxiThinking && !fuxiAssistant) return '';
  const chatId = body.chat_id ?? body.chatId ?? body.room_id ?? body.roomId ?? body.sender_id ?? body.user_id ?? '';
  const msgId = body.msg_id ?? body.msgId ?? body.message_id ?? body.id ?? '';
  const key = metaKey(chatId, msgId);
  if (!key) return '';
  pendingMeta.set(key, { fuxiContext, fuxiThinking, fuxiAssistant, at: Date.now() });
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
  const directAssistant = msg.fuxiAssistant === true || msg.fuxi_assistant === true;
  if (directCtx || directThink || directAssistant) {
    return { fuxiContext: directCtx, fuxiThinking: directThink, fuxiAssistant: directAssistant };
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

  // 2) 包一层 core/context.buildTurns：清理历史旧污染 + 过滤产品助手群过期未闭环话题 + 注入 fuxiContext
  const context = require('../src/core/context');
  const origBuildTurns = context.buildTurns;
  if (origBuildTurns && !origBuildTurns.__fuxiContext) {
    const wrappedBuildTurns = function buildTurns(msg, history, memoryBlock, tailBlock, timeZone) {
      const cleanHist = sanitizeHistory(history);
      const nextMsg = msg && Array.isArray(msg.mentionedNames)
        ? { ...msg, mentionedNames: cleanMentionList(msg.mentionedNames) }
        : msg;
      const nextMemory = nextMsg && nextMsg.fuxiAssistant
        ? sanitizeAssistantMemory(memoryBlock)
        : memoryBlock;
      return origBuildTurns(nextMsg, cleanHist, nextMemory, withFuxiContext(nextMsg, tailBlock), timeZone);
    };
    wrappedBuildTurns.__fuxiContext = true;
    context.buildTurns = wrappedBuildTurns;
  }

  // 3) 包一层 Gateway.prototype.handleInbound：从 webhook payload 暂存 fuxi_context / fuxi_thinking / fuxi_assistant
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

  // 4) 包一层 Bot.prototype.normalize / _handleOnce / _finalizeOnce
  const { Bot } = require('../src/pipeline/chat');
  const origNormalize = Bot.prototype.normalize;
  if (origNormalize && !origNormalize.__fuxiContext) {
    const wrappedNormalize = function normalize(rawMsg) {
      const out = origNormalize.call(this, rawMsg);
      const meta = peekMeta(rawMsg) || peekMeta(out);
      if (meta) {
        if (meta.fuxiContext) out.fuxiContext = meta.fuxiContext;
        if (meta.fuxiThinking) out.fuxiThinking = true;
        if (meta.fuxiAssistant) out.fuxiAssistant = true;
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

  const origFinalizeOnce = Bot.prototype._finalizeOnce;
  if (origFinalizeOnce && !origFinalizeOnce.__fuxiSafeTrim) {
    const wrappedFinalizeOnce = function _finalizeOnce(decision, text, opts) {
      const chatCfg = this && this.config && this.config.chat;
      const msg = decision && decision.msg;
      if (!chatCfg || !decision || decision.action === 'command') {
        return origFinalizeOnce.call(this, decision, text, opts);
      }
      const isGroup = Boolean(msg && msg.chatType === 'group');
      const limitKey = isGroup ? 'groupMaxChars' : 'privateMaxChars';
      const origLimit = chatCfg[limitKey];
      const baseLimit = Math.max(20, Math.min(Number(origLimit) || 120, HARD_MAX_CHARS));
      const boosted = msg && msg.fuxiThinking ? Math.max(baseLimit, RESEARCH_MAX_CHARS) : baseLimit;
      const safeText = trimAtBoundary(text, boosted);
      if (boosted === origLimit) {
        return origFinalizeOnce.call(this, decision, safeText, opts);
      }
      chatCfg[limitKey] = boosted;
      try {
        return origFinalizeOnce.call(this, decision, safeText, opts);
      } finally {
        chatCfg[limitKey] = origLimit;
      }
    };
    wrappedFinalizeOnce.__fuxiSafeTrim = true;
    Bot.prototype._finalizeOnce = wrappedFinalizeOnce;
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
  sanitizeAssistantMemory,
  trimAtBoundary,
  withFuxiContext,
  sanitizeHistory,
  stashMeta,
  peekMeta,
  turnStore,
  MEMORY_FRESHNESS_NOTICE,
  RESEARCH_MAX_CHARS,
};
