// 浮汐新增（不属于上游）：POST /api/fuxi/complete {system, text, maxTokens?} → {ok, text}
// 给桥接做后台整理（群反馈分类、分诊、只读工具调研、主人代理路由）用：服务商、模型、Key 全部沿用内核的聊天配置，
// 桥接不用另存 Key。关闭思考、低温度稳定采样、非流式，单次最长 120 秒。
//
// 不走上游 llm.complete() 的中文聊天跑飞检测（looksDegenerate）：
// 上游 looksDegenerate 把「≥90 字且无中文标点/换行」判成聊飞并重试一次，但桥接的分诊 / 工具调研 / 归类
// 要求模型输出单行 JSON，几乎每次 >90 字都会误触发白跑一轮。这里直接复用 DeepSeekClient 的
// buildPayload / _open / _readAll / _recordUsage，既保留多服务商参数降级与用量统计，又彻底避免误重试。
'use strict';
const { json, readBody } = require('../src/http/util');
const { pickText, stripThinking, LlmError, FRIENDLY } = require('../src/llm/client');

const MAX_TEXT = 60000;

function hasLowLevelClient(llm) {
  return Boolean(
    llm
    && typeof llm.buildPayload === 'function'
    && typeof llm._open === 'function'
    && typeof llm._readAll === 'function'
    && typeof llm._errorFrom === 'function'
  );
}

async function completeDirect(llm, { system, turns, maxTokens, signal }) {
  const plan = typeof llm.thinkingPlan === 'function' ? llm.thinkingPlan() : { off: [], canDisable: true };
  const candidates = typeof llm._thinkingCandidates === 'function'
    ? llm._thinkingCandidates(plan, false)
    : [...(plan.off || []), {}];
  let candIdx = 0;
  let lastErr = null;

  for (let attempt = 0; attempt < 3; attempt += 1) {
    if (signal && signal.aborted) throw new LlmError('aborted', { code: 'aborted' });
    const thinkingParam = candidates[Math.min(candIdx, candidates.length - 1)];
    const payload = llm.buildPayload({
      system,
      turns,
      stream: false,
      maxTokens,
      safe: true,
      thinking: false,
      allowOverflow: true,
      thinkingParam,
    });
    try {
      const { res } = await llm._open(payload, { stream: false, signal });
      if (res.statusCode !== 200) throw await llm._errorFrom(res, { signal });
      const raw = await llm._readAll(res, { signal });
      let data;
      try {
        data = JSON.parse(raw);
      } catch {
        throw new LlmError(FRIENDLY.empty, { code: 'bad_json', detail: 'invalid json' });
      }
      if (typeof llm._recordUsage === 'function') {
        llm._recordUsage(data, 'background');
      }
      if (data && data.error) {
        const detail = String((data.error && (data.error.message || data.error.msg)) || data.error).slice(0, 300);
        throw new LlmError(detail || FRIENDLY.default, { code: 'api_error', detail, retryable: true });
      }
      const choice = (data && data.choices && data.choices[0]) || {};
      const out = stripThinking(pickText(choice.message)).trim();
      if (out) return out;
      if (candIdx + 1 < candidates.length) {
        candIdx += 1;
        continue;
      }
      throw new LlmError(FRIENDLY.empty, { code: 'empty', retryable: true });
    } catch (err) {
      if (signal && signal.aborted) throw new LlmError('aborted', { code: 'aborted' });
      lastErr = err;
      const status = Number(err && err.status) || 0;
      if ((status === 400 || status === 422) && candIdx + 1 < candidates.length) {
        candIdx += 1;
        continue;
      }
      if (err && err.retryable && attempt < 2) {
        await new Promise((r) => setTimeout(r, 400 * (attempt + 1)));
        continue;
      }
      throw err;
    }
  }
  throw lastErr || new LlmError(FRIENDLY.default);
}

async function complete(runtime, { system, text, maxTokens }) {
  const llm = runtime.llm;
  if (!llm || typeof llm.complete !== 'function') throw Object.assign(new Error('内核没有可用的模型'), { statusCode: 409 });
  if (llm.isMock) throw Object.assign(new Error('内核处于模拟模式，没有真实模型'), { statusCode: 409 });
  const opts = {
    system: String(system || '').slice(0, 8000),
    turns: [{ role: 'user', content: String(text).slice(0, MAX_TEXT) }],
    maxTokens: Math.max(100, Math.min(4000, Number(maxTokens) || 1500)),
    thinking: false,
    purpose: 'background',
    signal: AbortSignal.timeout(120000),
  };
  if (hasLowLevelClient(llm)) {
    return completeDirect(llm, opts);
  }
  return llm.complete(opts);
}

module.exports = function register(router) {
  router.post('/api/fuxi/complete', async (runtime, req, res) => {
    try {
      const body = await readBody(req, MAX_TEXT * 4 + 40000);
      if (!body || !String(body.text || '').trim()) return json(res, 400, { ok: false, error: '缺少 text' });
      const text = await complete(runtime, body);
      return json(res, 200, { ok: true, text: String(text || '').trim() });
    } catch (err) {
      runtime.logger.warn('后台整理调用模型失败：' + (err && err.message));
      return json(res, err.statusCode || 502, { ok: false, error: String((err && err.message) || err) });
    }
  });
};
module.exports.complete = complete;
module.exports.completeDirect = completeDirect;
