'use strict';
// 看图关思考（vision.js）与后台 JSON 补全免误判跑飞（complete.js）单元测试：node --test kernel/fuxi/test/
const test = require('node:test');
const assert = require('node:assert/strict');

const fuxiVision = require('../vision');
const fuxiComplete = require('../complete');
const upstreamVision = require('../../src/adapters/vision');
const { looksDegenerate, LlmError } = require('../../src/llm/client');

test('vision.offCandidatesFor 为 DeepSeek / GLM / Qwen 返回正确的关思考参数', () => {
  assert.deepEqual(fuxiVision.offCandidatesFor('deepseek', 'deepseek-flash'), [{ thinking: { type: 'disabled' } }]);
  assert.deepEqual(fuxiVision.offCandidatesFor('zhipu', 'glm-4.6v-flash'), [{ thinking: { type: 'disabled' } }]);
  assert.deepEqual(fuxiVision.offCandidatesFor('qwen', 'qwen3.8-max'), [
    { enable_thinking: false },
    { thinking: { type: 'disabled' } },
  ]);
  assert.deepEqual(fuxiVision.offCandidatesFor('openai', 'gpt-5'), []);
});

test('vision.describe 为 deepseek-flash 附带 thinking.disabled，直接返回识别结果不回退', async () => {
  const sent = [];
  let fallbackCalled = 0;
  const cfg = {
    vision: {
      provider: 'deepseek',
      model: 'deepseek-flash',
      baseUrl: 'https://api.deepseek.com',
      apiKey: 'sk-test-key',
      timeoutMs: 15000,
    },
  };
  const out = await fuxiVision.describe(
    cfg,
    { imageBase64: upstreamVision.TEST_IMAGE, prompt: '描述这张图' },
    {
      transport: async (url, body) => {
        sent.push({ url, body });
        return {
          status: 200,
          json: { choices: [{ message: { content: '右键菜单列表截图（亮色主题）' } }] },
        };
      },
      fallback: async () => {
        fallbackCalled += 1;
        return 'fallback';
      },
    },
  );
  assert.equal(out, '右键菜单列表截图（亮色主题）');
  assert.equal(fallbackCalled, 0);
  assert.equal(sent.length, 1);
  assert.deepEqual(sent[0].body.thinking, { type: 'disabled' });
});

test('vision.describe 遇到 400 拒收参数时逐档降级，仍拒收则无缝回退上游', async () => {
  const tried = [];
  let fallbackCalled = 0;
  const cfg = {
    vision: {
      provider: 'qwen',
      model: 'qwen3.8-max',
      baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
      apiKey: 'sk-test-key',
    },
  };
  const out = await fuxiVision.describe(
    cfg,
    { imageBase64: upstreamVision.TEST_IMAGE },
    {
      transport: async (_url, body) => {
        tried.push({ enable_thinking: body.enable_thinking, thinking: body.thinking });
        if (body.enable_thinking === false) {
          return { status: 400, json: { error: { message: 'unknown field enable_thinking' } } };
        }
        return { status: 200, json: { choices: [{ message: { content: '第二档成功' } }] } };
      },
      fallback: async () => {
        fallbackCalled += 1;
        return 'fallback';
      },
    },
  );
  assert.equal(out, '第二档成功');
  assert.equal(fallbackCalled, 0);
  assert.equal(tried.length, 2);

  // 两档都 400 → 交给上游 origDescribe
  const out2 = await fuxiVision.describe(
    cfg,
    { imageBase64: upstreamVision.TEST_IMAGE },
    {
      transport: async () => ({ status: 400, json: { error: { message: 'unsupported param' } } }),
      fallback: async () => {
        fallbackCalled += 1;
        return 'upstream-ok';
      },
    },
  );
  assert.equal(out2, 'upstream-ok');
  assert.equal(fallbackCalled, 1);
});

test('complete.js 对超过 90 字的单行 JSON 只发 1 次请求，不再误触发上游跑飞重试', async () => {
  const longJson = JSON.stringify({
    calls: [
      { tool: 'get_release_notes', args: { tag: 'v0.3.16-beta.2' } },
      { tool: 'search_docs', args: { query: 'plugin debug devtools' } },
    ],
    need_handoff: false,
  });
  // 确认这段单行 JSON 确实会命中上游 looksDegenerate 误判
  assert.equal(looksDegenerate(longJson), true);

  let openCalls = 0;
  let recordedPurpose = '';
  let lastBuildOpts = null;
  const fakeLlm = {
    isMock: false,
    complete: async () => {
      throw new Error('should use completeDirect');
    },
    thinkingPlan: () => ({ off: [{ thinking: { type: 'disabled' } }], canDisable: true }),
    _thinkingCandidates: (plan) => [...plan.off, {}],
    buildPayload: (opts) => {
      lastBuildOpts = opts;
      return { model: 'deepseek-flash', ...opts.thinkingParam };
    },
    _open: async () => {
      openCalls += 1;
      return { res: { statusCode: 200 } };
    },
    _readAll: async () => JSON.stringify({ choices: [{ message: { content: longJson } }] }),
    _errorFrom: async () => new LlmError('err'),
    _recordUsage: (_data, purpose) => {
      recordedPurpose = purpose;
    },
  };

  const out = await fuxiComplete.complete({ llm: fakeLlm }, { system: '输出 JSON', text: '测试', maxTokens: 260 });
  assert.equal(out, longJson);
  assert.equal(openCalls, 1);
  assert.equal(recordedPurpose, 'background');
  assert.equal(lastBuildOpts.safe, true);
  assert.equal(lastBuildOpts.thinking, false);
  assert.equal(lastBuildOpts.allowOverflow, true);
});

test('complete.js 遇 400 思考参数拒收时自动降级到下一档，简单 mock 回退到 llm.complete', async () => {
  const paramsTried = [];
  const fakeLlm = {
    isMock: false,
    complete: async () => 'fallback',
    thinkingPlan: () => ({ off: [{ thinking: { type: 'disabled' } }], canDisable: true }),
    _thinkingCandidates: (plan) => [...plan.off, {}],
    buildPayload: (opts) => {
      paramsTried.push(opts.thinkingParam);
      return opts.thinkingParam;
    },
    _open: async (payload) => ({ res: { statusCode: payload && payload.thinking ? 400 : 200 } }),
    _readAll: async () => JSON.stringify({ choices: [{ message: { content: '{"action":"ignore"}' } }] }),
    _errorFrom: async (res) => new LlmError('bad param', { status: res.statusCode }),
    _recordUsage: () => {},
  };

  const out = await fuxiComplete.complete({ llm: fakeLlm }, { system: 's', text: 't' });
  assert.equal(out, '{"action":"ignore"}');
  assert.deepEqual(paramsTried, [{ thinking: { type: 'disabled' } }, {}]);

  // 简单 stub（无 _open）回退到 llm.complete
  let calledStub = false;
  const outStub = await fuxiComplete.complete(
    { llm: { isMock: false, complete: async () => { calledStub = true; return 'stub-ok'; } } },
    { system: 's', text: 't' },
  );
  assert.equal(outStub, 'stub-ok');
  assert.equal(calledStub, true);
});
