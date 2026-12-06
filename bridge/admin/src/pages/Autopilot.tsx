import { RefreshCw } from "lucide-react";
import { Tag } from "../components/controls";
import { Button, Card, ErrorNote, Group, PageHead, Row, Skeleton } from "../components/ui";
import { api } from "../lib/api";
import { useBridgeEvent } from "../lib/bus";
import { useApi } from "../lib/useApi";

const MODE: Record<string, string> = { off: "关", triage: "只分诊", pr: "出 PR", merge: "自动合并", beta: "自动合并并发 beta" };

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
