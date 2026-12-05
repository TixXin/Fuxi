// 浮汐新增（不属于上游）：主人私聊时，在本轮状态末尾加一段「须知」，不改上游文件。
//
// 主人的操作类指令（查反馈、开 issue / 派修、合并 PR、发版公告、设置、暂停、定时消息、人设规则……）
// 由桥接层的指令路由处理（bridge/fuxi_bridge/owner_agent.py），走到内核的都是被判成聊天的话。
// 以前路由没认出来时，她会编「我这边没有记录」「我没有权限」，还让开发者本人去发 /反馈 转给开发 ——
// 她不知道对面是谁，也不知道这些事归谁管。
//
// 桥接每轮给主人私聊 / 主人 @ 附上【浮汐实时自身状态】（bridge/fuxi_bridge/selfstate.py），
// 须知里明确它是真的、必须用：以前她会说「查不到 / 没接口 / 今天没干啥」。
//
// 放在最后一条 user 消息（tailBlock）里而不是 system：system 要保持稳定，前缀缓存才不会被打断。
// chat.js 每次都通过 context.buildTurns 调用（不是加载时解构），所以换掉模块导出就能生效。
'use strict';
const context = require('../src/core/context');

const OWNER_CARD = [
  '【和主人私聊须知】对面是你的主人，也是浮汐和浮屿的开发者。',
  '查群反馈、开 issue / 派修、合并 PR、查或补发发版公告、改设置、暂停回复、定时消息、改人设规则这些操作，',
  '由浮汐的指令路由处理，不归你管；这句话能交到你手上，说明它被当成了聊天。',
  '如果主人其实是要你执行这类操作：直说这句没接住，请主人换个说法（带上编号、版本号或 PR 号），或者发 /帮助 看指令。',
  '不要说「没有记录」「没有权限」这类你确认不了的话，也不要让主人去发 /反馈 转给开发者——主人就是开发者。',
  '你历史里那些通知（代理出 PR、发版、反馈摘要）是浮汐自己发的，主人的简短回复多半是在接它们。',
  '本轮资料里的【浮汐实时自身状态】是系统刚读出来的真实数据：主人问你能做什么、在做什么、今天干了啥、能不能查某样东西，',
  '必须照它回答；里面列出来的能力和数据你都看得到、做得到，不许说「查不到」「读不了」「没接口」，也不许说「今天没干啥」。',
  '你这条回复发出去就结束了，背后没有任务在跑：不许答应「跑完私发你」「稍后给你」「开跑」；',
  '要电脑去办的事，直接问主人要不要派给 Mac 上的 Claude，不要教主人说什么固定暗号。',
].join('');

/** 主人私聊才加须知；群聊、非主人原样返回。 */
function withOwnerCard(msg, tailBlock) {
  if (!msg || msg.isMaster !== true || msg.chatType === 'group') return tailBlock;
  const tail = String(tailBlock || '').trim();
  return tail ? tail + '\n\n' + OWNER_CARD : OWNER_CARD;
}

function install() {
  const current = context.buildTurns;
  if (current && current.__fuxiOwnerCard) return;
  const wrapped = function buildTurns(msg, history, memoryBlock, tailBlock, timeZone) {
    return current(msg, history, memoryBlock, withOwnerCard(msg, tailBlock), timeZone);
  };
  wrapped.__fuxiOwnerCard = true;
  context.buildTurns = wrapped;
}

module.exports = { install, withOwnerCard, OWNER_CARD };
