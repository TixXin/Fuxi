import { RefreshCw } from "lucide-react";
import { Tag } from "../components/controls";
import { Button, Card, ErrorNote, Group, PageHead, Row, Skeleton } from "../components/ui";
import { api } from "../lib/api";
import { useBridgeEvent } from "../lib/bus";
import { useApi } from "../lib/useApi";

const MODE: Record<string, string> = { off: "关", triage: "只分诊", pr: "出 PR", merge: "自动合并", beta: "自动合并并发 beta" };

const DM: Record<string, string> = { each: "每条都私聊", batch: "攒成一张", auto: "多了再攒" };
const POOL: Record<string, string> = { gemini: "Gemini", claude: "Claude / GPT" };
const hm = (ts: number) => new Date(ts * 1000).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
const pct = (v: number | null | undefined) => (v === null || v === undefined ? "—" : `${Math.round(v * 100)}%`);

export function Autopilot({ onMenu }: { onMenu: () => void }) {
  const q = useApi(() => api.autopilot());
  useBridgeEvent(["feedback"], () => void q.reload());
  const d = q.data;
  const h = d?.health;
  const conf = d?.loop.confirm;
  const st = d?.loop.stages;
  const p = d?.profiles;
  return (
    <div className="page">
      <PageHead title="自动驾驶" onMenu={onMenu} aside={<Button icon={<RefreshCw />} onClick={() => void q.reload()}>刷新</Button>} />
      {!d && q.error && (
        <Card>
          <ErrorNote message={q.error} onRetry={q.reload} />
        </Card>
      )}
      {!d && !q.error && <Skeleton height={240} />}
      {d && h && conf && st && (
        <>
          <Group title="修得怎么样" meta={`模式：${MODE[d.mode] ?? d.mode}`} footer="近 7 天出过 PR 的条目；确认率按 30 天内发版回访的条目算。">
            <Card>
              <Row title="出 PR" desc={`24 小时内出 ${h.prs_24h} 个、合并 ${h.merged_24h} 个`}>
                <Tag>{h.pr_total_7d}</Tag>
              </Row>
              <Row title="首轮 CI 绿灯" desc={`没首轮过的：只是重跑抖动 ${h.ci_rerun_only_7d}，改代码修 ${h.ci_code_fix_7d}`}>
                <Tag tone={h.ci_first_pass_rate_7d >= 0.6 ? "mint" : "warn"}>{pct(h.ci_first_pass_rate_7d)}</Tag>
              </Row>
              <Row title="平均耗时" desc={`平均 ${h.avg_rounds_7d} 轮实现与审查`}>
                <Tag>{h.avg_cycle_min_7d ? `${h.avg_cycle_min_7d} 分钟` : "—"}</Tag>
              </Row>
              <Row title="你推翻的决定" desc={`近 7 天分诊 ${h.triaged_7d} 条里，你 /别做 或 /别合 的`}>
                <Tag tone={h.owner_override_rate_7d > 0.2 ? "warn" : undefined}>{h.owner_override_7d}</Tag>
              </Row>
              <Row title="发版后重开或回退" desc="发版后又被报坏、或被撤回的比例">
                <Tag tone={h.slop_rate_7d > 0 ? "bad" : "mint"}>{pct(h.slop_rate_7d)}</Tag>
              </Row>
            </Card>
          </Group>
          {d.quota && (
            <Group
              title="额度路由"
              meta={d.quota.ample ? "额度充足：今天上限放宽" : undefined}
              footer={`Mac 上 agy 的两个额度池，${hm(d.quota.at)} 报的；低于 20% 或撞了额度就换下一个模型，都不够就排队。`}
            >
              <Card>
                {Object.entries(d.quota.pools).map(([k, v]) => {
                  const hold = d.quota?.holds[k];
                  const held = hold !== undefined && hold * 1000 > Date.now();
                  return (
                    <Row key={k} title={POOL[k] ?? k} desc={held ? `撞了额度，冷却到 ${hm(hold)}` : v.reset ? `${hm(v.reset)} 重置` : undefined}>
                      <Tag tone={held || v.pct < 20 ? "bad" : v.pct < 60 ? "warn" : "mint"}>{v.pct}%</Tag>
                    </Row>
                  );
                })}
                <Row title="分诊走" desc="便宜的先用">
                  <Tag>{d.quota.routes.triage || "排队"}</Tag>
                </Row>
                <Row title="实现走" desc="强的先用">
                  <Tag>{d.quota.routes.impl || "排队"}</Tag>
                </Row>
              </Card>
            </Group>
          )}
          {d.dm && (
            <Group
              title="私聊和动态"
              meta={DM[d.dm.mode] ?? d.dm.mode}
              footer="攒卡时只把要你拍板的（先问你、高风险、等合并、修不动的）合成一张私聊；进展只记在这里。微信里 /autopilot 拍板 立刻发。"
            >
              <Card>
                <Row title="近 24 小时私聊" desc={d.dm.batching ? "现在攒成一张发" : "现在每条都发"}>
                  <Tag tone={d.dm.batching ? "warn" : undefined}>{d.dm.dm_24h}</Tag>
                </Row>
                {d.dm.pending > 0 && (
                  <Row title="攒着待发">
                    <Tag tone="warn">{d.dm.pending}</Tag>
                  </Row>
                )}
                {d.feed.slice(0, 20).map((f, i) => (
                  <Row key={`${f.at}-${i}`} title={`${hm(f.at)} ${f.code}`} desc={f.text.replace(/^🤖\s*/, "").split("\n")[0].slice(0, 120)}>
                    <Tag tone={f.kind === "decide" ? "warn" : undefined}>{f.kind === "decide" ? "要拍板" : "进展"}</Tag>
                  </Row>
                ))}
              </Card>
            </Group>
          )}
          <Group title="群反馈闭环" footer="发版通知会 @ 反馈人请他回「好了 / 还不行」；超过 7 天没回算没回。">
            <Card>
              <Row title="已合并、还没发版">
                <Tag>{st.merged}</Tag>
              </Row>
              <Row title="已发版">
                <Tag>{st.released}</Tag>
              </Row>
              <Row title="反馈人确认好了">
                <Tag tone="mint">{st.confirmed}</Tag>
              </Row>
              <Row title="30 天回访" desc={`好了 ${conf.confirmed}，还不行 ${conf.broken}，没回 ${conf.silent}，等回复 ${conf.waiting}`}>
                <Tag tone={conf.rate === null ? undefined : conf.rate >= 0.8 ? "mint" : "warn"}>{pct(conf.rate)}</Tag>
              </Row>
            </Card>
          </Group>
          <Group title="反馈人和测试员" footer="群友说「报名测试员」就会加进来；/实测 在微信里点名。">
            <Card>
              <Row title="有档案的群友" desc={`知道平台 ${p?.platform ?? 0}（Windows ${p?.windows ?? 0}、macOS ${p?.macos ?? 0}），知道版本 ${p?.version ?? 0}`}>
                <Tag>{p?.total ?? 0}</Tag>
              </Row>
              <Row title="测试员" desc={`其中在测试版通道 ${p?.beta ?? 0}`}>
                <Tag>{p?.testers ?? 0}</Tag>
              </Row>
              {d.calls.map((c) => (
                <Row key={c.id} title={`实测 ${c.id}`} desc={`${c.title} · 点了 ${c.testers} 位`}>
                  <Tag tone={c.results ? "mint" : undefined}>{c.state === "preview" ? "预览中" : `回报 ${c.results}`}</Tag>
                </Row>
              ))}
            </Card>
          </Group>
        </>
      )}
    </div>
  );
}
