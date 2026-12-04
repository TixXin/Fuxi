'use strict';
// 浮汐新增（不属于上游）：看图默认关闭思考模式（不改上游 adapters/vision.js）。
//
// 线上看图常用 deepseek-flash / glm-4.6v-flash / qwen-vl 等默认开启 thinking 的多模态模型，
// 上游 adapters/vision.js 没传关思考参数，导致复杂桌面截图时 reasoning_content 吃光
// max_tokens（耗时 15s+ 后 message.content 返回空串，桥接被迫降级到低准确度本地 OCR）。
//
// 这里复用上游 llm/client 的 thinkingPlan(provider, model)：
// - 对支持关思考的模型（DeepSeek / GLM / Qwen 等），请求体附带对应 off 参数（如 thinking:{type:'disabled'}）；
// - 若网关/旧模型返回 400/422 拒收该参数，自动尝试下一档或无缝回退到上游 origDescribe；
// - 未知模型或 canDisable=false 直接走上游 origDescribe，不引入额外风险。

const http = require('node:http');
const https = require('node:https');
const { resolveVisionConfig, resolveRuntime, isLocalUrl } = require('../src/infra/config');
const { thinkingPlan, pickText, stripThinking } = require('../src/llm/client');
const vision = require('../src/adapters/vision');

const DEFAULT_PROMPT = [
  '把这张图看清，用纯文本回答（不要 JSON、不要 markdown 代码块）：',
  '1. 如果是微信截图：只看气泡位置判断说话人——左边气泡一律写「对方：」，右边绿色气泡一律写「本人：」，不要根据内容猜谁是谁。',
  '2. 逐条转写文字，顺序从上到下；顶部的群名、时间、未读数、电量也写出来。',
  '3. 如果是其他截图：把界面上的按钮、数字、标题按位置简单说清。照片或表情包：说清主体、场景、动作、画面里的字。',
  '最后一行用一句话总结这张图在说什么。',
  '看不清的字写「模糊」，绝对不要编造。总长度控制在 900 字以内。',
].join('\n');

function postJson(url, body, headers, timeoutMs = 30000) {
  return new Promise((resolve, reject) => {
    const payload = Buffer.from(JSON.stringify(body), 'utf8');
    let u;
    try {
      u = new URL(url);
    } catch {
      reject(new Error('看图接口地址不合法：' + url));
      return;
    }
    const isHttps = u.protocol === 'https:';
    const transport = isHttps ? https : http;
    const req = transport.request(
      {
        hostname: u.hostname,
        port: u.port || (isHttps ? 443 : 80),
        path: u.pathname + u.search,
        method: 'POST',
        headers: vision.requestHeaders(url, {
          'Content-Type': 'application/json',
          'Content-Length': payload.length,
          ...headers,
        }),
        timeout: timeoutMs,
      },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const raw = Buffer.concat(chunks).toString('utf8');
          try {
            resolve({ status: res.statusCode, json: JSON.parse(raw) });
          } catch {
            const snippet = raw.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 120);
            const err = new Error(
              '看图接口返回的不是 JSON（HTTP ' + res.statusCode + '）' +
              (snippet ? '：' + snippet : '')
            );
            err.statusCode = res.statusCode;
            reject(err);
          }
        });
      }
    );
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', reject);
    req.write(payload);
    req.end();
  });
}

function resolveProvider(config, vc) {
  const direct = String((vc && vc.provider) || '').trim();
  if (direct) return direct;
  if (vc && vc.auto) {
    try {
      return String(resolveRuntime(config).provider || '').trim();
    } catch { /* ignore */ }
  }
  const baseUrl = String((vc && vc.baseUrl) || '').toLowerCase();
  if (baseUrl.includes('deepseek.com')) return 'deepseek';
  if (baseUrl.includes('bigmodel.cn')) return 'zhipu';
  if (baseUrl.includes('dashscope')) return 'qwen';
  return '';
}

function offCandidatesFor(provider, model) {
  const plan = thinkingPlan(provider, model);
  if (!plan || plan.canDisable === false || !Array.isArray(plan.off) || !plan.off.length) {
    return [];
  }
  return plan.off.filter((p) => p && typeof p === 'object' && Object.keys(p).length > 0);
}

let origDescribe = vision.describe;
let installed = false;

async function describe(config, opts = {}, { transport = postJson, fallback = origDescribe } = {}) {
  const { imageBase64, mime = 'image/jpeg', prompt = '' } = opts || {};
  const vc = resolveVisionConfig(config);
  const baseUrl = String(vc.baseUrl || 'https://open.bigmodel.cn/api/paas/v4').replace(/\/+$/, '');
  const model = String(vc.model || 'glm-4.6v-flash').trim();
  const provider = resolveProvider(config, vc);
  const offCandidates = offCandidatesFor(provider, model);

  if (!offCandidates.length || !imageBase64 || vc.supported === false) {
    return fallback(config, opts);
  }
  const apiKey = vision.resolveKey(config);
  if (!apiKey && !isLocalUrl(baseUrl)) {
    return fallback(config, opts);
  }
  const realMime = vision.sniffMime(imageBase64) || mime || 'image/jpeg';
  if (realMime === 'image/wxgf') {
    return fallback(config, opts);
  }

  const cleanB64 = String(imageBase64).replace(/^data:[^,]*,/, '').replace(/\s+/g, '');
  const baseBody = {
    model,
    messages: [
      {
        role: 'user',
        content: [
          { type: 'image_url', image_url: { url: `data:${realMime};base64,${cleanB64}` } },
          { type: 'text', text: prompt || DEFAULT_PROMPT },
        ],
      },
    ],
    temperature: 0.1,
    max_tokens: Number(vc.maxTokens) || (/bigmodel\.cn/i.test(baseUrl) ? 1024 : 1600),
  };
  const headers = apiKey ? { Authorization: 'Bearer ' + apiKey } : {};
  const timeoutMs = Number(vc.timeoutMs) || 30000;

  for (const offParam of offCandidates) {
    const resp = await transport(baseUrl + '/chat/completions', { ...baseBody, ...offParam }, headers, timeoutMs);
    if (resp.status === 200) {
      const choice = resp.json && resp.json.choices && resp.json.choices[0];
      const text = stripThinking(pickText(choice && choice.message)).trim();
      if (text) return text;
      // 偶发空响应时再交给上游不带额外参数尝试一次
      return fallback(config, opts);
    }
    if (resp.status === 400 || resp.status === 422) {
      continue;
    }
    const msg = (resp.json && resp.json.error && (resp.json.error.message || resp.json.error.code)) || ('HTTP ' + resp.status);
    throw new Error('视觉模型返回：' + msg);
  }
  return fallback(config, opts);
}

function install() {
  if (installed) return;
  installed = true;
  if (vision.describe && !vision.describe.__fuxiNoThink) {
    origDescribe = vision.describe;
    const wrapped = function describeNoThink(config, opts) {
      return describe(config, opts, { transport: postJson, fallback: origDescribe });
    };
    wrapped.__fuxiNoThink = true;
    vision.describe = wrapped;
  }
}

module.exports = {
  install,
  describe,
  offCandidatesFor,
  resolveProvider,
};
