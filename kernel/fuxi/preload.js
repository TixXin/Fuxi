// 浮汐新增（不属于上游）：`node -r ./fuxi/preload.js server.js` 预加载，给内核路由表追加浮汐自己的接口，
// 不改上游文件。server.js 启动时解构 require('./src/http/routes').createRouter，这里先把它包一层。
'use strict';
// 固定话术的判断收紧（见 intent.js）、上下文隔离 / @ 净化（见 context.js）与默认名字去「鲸鲸」化（见 botname.js）。
// 要排在下面 require routes 之前：chat.js 加载时就解构了 canned 和 mentions 的导出。
require('./intent').install();
require('./context').install();
require('./botname').install();

const routes = require('../src/http/routes');

// 链接阅读增强：替换上游 links 模块导出的 describeLink / formatForPrompt（见 links.js）
require('./links').install();

// 看图关思考增强：避免 deepseek-flash / glm-4.6v-flash 思考吃光 max_tokens 导致空响应（见 vision.js）
require('./vision').install();

// 主人私聊须知：包一层 context.buildTurns（见 owner.js）
require('./owner').install();

const original = routes.createRouter;
routes.createRouter = function createRouter(runtime) {
  const router = original(runtime);
  require('./asr')(router);
  require('./complete')(router);
  require('./note')(router);
  return router;
};
