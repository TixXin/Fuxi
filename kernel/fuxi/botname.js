'use strict';
// 浮汐新增（不属于上游）：消除上游代码多处硬编码的默认名「鲸鲸」，统一跟随 persona.name。
//
// 12-07 群里被拍一拍时浮汐曾脱口说出「拍了拍就冒个泡鲸鲸在呢」；排查线上记忆库发现
// compression.js / extractor.js / core/context.js / persona/prompt.js 多处写死了「鲸鲸」，
// 导致压缩摘要和每轮对话历史持续把「鲸鲸」喂回给模型。
//
// 不改上游文件，通过 preload 挂钩：
// 1. persona/prompt.js：把硬性要求里的「不要加「鲸鲸：」前缀」替换为实际 persona.name；
// 2. core/context.js：buildTurns 时把历史记忆块里的「鲸鲸」及群聊 JSON 里的「叫到鲸鲸」替换为 botName；
// 3. llm/client.js：后台摘要/抽取调用（非 chat 或含「鲸鲸：」转写）自动把对话标签替换为 persona.name；
// 4. memory/store.js：写入 assistant 消息时若 name 为默认「鲸鲸」，自动改为 persona.name。

const DEFAULT_UPSTREAM_NAME = '鲸鲸';

function activeBotName(configOrName) {
  let raw = '';
  if (typeof configOrName === 'string') {
    raw = configOrName;
  } else if (configOrName && typeof configOrName === 'object') {
    raw = configOrName.persona?.name || configOrName.botName || '';
  }
  const name = String(raw || '').trim();
  return name || DEFAULT_UPSTREAM_NAME;
}

function replaceUpstreamName(text, botName) {
  const s = String(text == null ? '' : text);
  const name = activeBotName(botName);
  if (!s || name === DEFAULT_UPSTREAM_NAME || !s.includes(DEFAULT_UPSTREAM_NAME)) return s;
  return s.replaceAll(DEFAULT_UPSTREAM_NAME, name);
}

function patchPromptText(text, botName) {
  const s = String(text == null ? '' : text);
  const name = activeBotName(botName);
  if (!s || name === DEFAULT_UPSTREAM_NAME) return s;
  return s.replaceAll(`不要加「${DEFAULT_UPSTREAM_NAME}：」前缀`, `不要加「${name}：」前缀`);
}

function patchTurns(turns, botName) {
  const name = activeBotName(botName);
  if (!Array.isArray(turns) || !turns.length || name === DEFAULT_UPSTREAM_NAME) return turns;
  let changed = false;
  const out = turns.map((t) => {
    if (!t || typeof t.content !== 'string') return t;
    if (!t.content.includes(`"叫到${DEFAULT_UPSTREAM_NAME}":`)) return t;
    changed = true;
    return { ...t, content: t.content.replaceAll(`"叫到${DEFAULT_UPSTREAM_NAME}":`, `"叫到${name}":`) };
  });
  return changed ? out : turns;
}

function patchBackgroundLlmParams(params, botName) {
  const name = activeBotName(botName);
  if (!params || typeof params !== 'object' || name === DEFAULT_UPSTREAM_NAME) return params;
  // 仅处理记忆压缩 / 人物抽取等后台转写调用，不改正常 chat 正文里的用户发言
  if (params.purpose === 'chat') return params;
  const sys = typeof params.system === 'string' ? params.system : '';
  const turns = Array.isArray(params.turns) ? params.turns : null;
  const hasTranscript = Boolean(turns && turns.some((t) => typeof t?.content === 'string' && t.content.includes(`${DEFAULT_UPSTREAM_NAME}：`)));
  const sysMentions = sys.includes(DEFAULT_UPSTREAM_NAME);
  if (!hasTranscript && !sysMentions) return params;
  return {
    ...params,
    ...(sysMentions ? { system: replaceUpstreamName(sys, name) } : {}),
    ...(hasTranscript ? {
      turns: turns.map((t) => (typeof t?.content === 'string'
        ? { ...t, content: t.content.replaceAll(`${DEFAULT_UPSTREAM_NAME}：`, `${name}：`) }
        : t)),
    } : {}),
  };
}

let installed = false;

function install() {
  if (installed) return;
  installed = true;

  // 1) persona/prompt.js：替换硬性要求里的「鲸鲸：」
  const promptMod = require('../src/persona/prompt');
  for (const fnName of ['buildSystem', 'buildLegacySystem']) {
    const orig = promptMod[fnName];
    if (orig && !orig.__fuxiBotName) {
      const wrapped = function patchedSystem(config, ...rest) {
        return patchPromptText(orig.call(this, config, ...rest), activeBotName(config));
      };
      wrapped.__fuxiBotName = true;
      promptMod[fnName] = wrapped;
    }
  }

  // 2) core/context.js：buildTurns 时清理旧记忆里的「鲸鲸」和群聊键名「叫到鲸鲸」
  const contextMod = require('../src/core/context');
  const origBuildTurns = contextMod.buildTurns;
  if (origBuildTurns && !origBuildTurns.__fuxiBotName) {
    const wrappedBuildTurns = function buildTurns(msg, history, memoryBlock, tailBlock, timeZone) {
      const name = activeBotName(msg?.botName);
      const nextMemory = name !== DEFAULT_UPSTREAM_NAME
        ? replaceUpstreamName(memoryBlock, name)
        : memoryBlock;
      const turns = origBuildTurns.call(this, msg, history, nextMemory, tailBlock, timeZone);
      return patchTurns(turns, name);
    };
    wrappedBuildTurns.__fuxiBotName = true;
    contextMod.buildTurns = wrappedBuildTurns;
  }

  // 3) llm/client.js：后台压缩与记忆抽取不再把机器人标成「鲸鲸：」
  const { DeepSeekClient } = require('../src/llm/client');
  const origComplete = DeepSeekClient.prototype.complete;
  if (origComplete && !origComplete.__fuxiBotName) {
    const wrappedComplete = function complete(params) {
      const name = activeBotName(this && this.config);
      return origComplete.call(this, patchBackgroundLlmParams(params, name));
    };
    wrappedComplete.__fuxiBotName = true;
    DeepSeekClient.prototype.complete = wrappedComplete;
  }

  // 4) memory/store.js：落盘 assistant 消息时不用默认「鲸鲸」
  const { Store } = require('../src/memory/store');
  const origAppend = Store.prototype.appendMessage;
  if (origAppend && !origAppend.__fuxiBotName) {
    const wrappedAppend = function appendMessage(key, message = {}) {
      const name = activeBotName(this && this.config);
      if (name !== DEFAULT_UPSTREAM_NAME && message && message.role === 'assistant'
          && (!message.name || message.name === DEFAULT_UPSTREAM_NAME)) {
        return origAppend.call(this, key, { ...message, name });
      }
      return origAppend.call(this, key, message);
    };
    wrappedAppend.__fuxiBotName = true;
    Store.prototype.appendMessage = wrappedAppend;
  }
}

module.exports = {
  install,
  activeBotName,
  replaceUpstreamName,
  patchPromptText,
  patchTurns,
  patchBackgroundLlmParams,
  DEFAULT_UPSTREAM_NAME,
};
