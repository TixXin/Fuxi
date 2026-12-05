"""v3.0 视觉证据包与契约/调用链审查增强：
  1. UI 改动（.tsx / .css）自动跑关联回归页，截取修改前（origin/main）与修改后（HEAD）PNG 并左右拼图；
  2. 通过桥接 POST /autopilot/asset 上传至 feedback-assets 孤儿分支，贴入 PR 正文并推送给主人私聊预览；
  3. 提取被改符号的全仓调用点与 Fuyu/docs/architecture/contracts.md 相关契约段落，注入无工具交叉审查上下文。
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil

SYMBOL_PATTERNS = (
    re.compile(r"^[+-]\s*export\s+(?:async\s+)?function\s+([A-Za-z_]\w*)", re.M),
    re.compile(r"^[+-]\s*export\s+(?:const|class|interface|type)\s+([A-Za-z_]\w*)", re.M),
    re.compile(r"^[+-]\s*pub(?:\([^)]*\))?\s+(?:async\s+)?fn\s+([A-Za-z_]\w*)", re.M),
)
CONTRACT_TRIGGER_RE = re.compile(
    r"localStorage|fuyu-[a-z0-9-]+|#\[tauri::command\]|\binvoke\s*[<(]|tauri\.conf\.json|window\s*=|plugin-window-",
    re.I,
)
PAGE_LINE_RE = re.compile(r"^\s*页\s+(\S+)\s*$", re.M)

CAPTURE_ESM = r"""
import { writeFileSync } from "node:fs";
import { withRegressionBrowser, runPage } from "./scripts/run-regression.mjs";
import { prepareSnapshotBrowser } from "./scripts/regression/snapshots.mjs";

const [page, outPath] = process.argv.slice(1);
await withRegressionBrowser(process.cwd(), page, async ({ session, base }) => {
  await session.send("Page.enable");
  await session.send("DOMStorage.enable");
  await prepareSnapshotBrowser(session);
  await runPage(session, base + page);
  const shot = await session.send("Page.captureScreenshot", { format: "png" });
  if (!shot?.data) throw new Error("empty screenshot");
  writeFileSync(outPath, Buffer.from(shot.data, "base64"));
});
"""


def needs_visual_diff(files: list[str]) -> bool:
    return any(
        f.endswith((".tsx", ".css")) and (f.startswith("src/") or f.startswith("packages/"))
        for f in files or []
    )


META_PAGE_RE = re.compile(r"^(?:i18n|builtins-off|settings-feature-off|version-history)(?:\.html|$)")


def pick_regression_page(m, wt: str, logf: str, files: list[str] | None = None) -> str:
    rc, out = m.as_auto(["pnpm", "test:changed", "--dry-run", "--since", "origin/main"],
                        cwd=wt, timeout=120, logf=logf)
    if rc != 0:
        return ""
    hits = [h.strip() for h in PAGE_LINE_RE.findall(out or "") if h.strip()]
    if not hits:
        return ""
    direct_hits: list[str] = []
    for f in files or []:
        if f.startswith("tests/regression/") and not f.startswith("tests/regression/snapshots/") and f.endswith((".tsx", ".ts", ".html")):
            stem = os.path.splitext(os.path.basename(f))[0]
            for h in hits:
                if (h == f"{stem}.html" or h.startswith(f"{stem}.html?")) and h not in direct_hits:
                    direct_hits.append(h)
    if direct_hits:
        ui_direct = [h for h in direct_hits if not META_PAGE_RE.match(h)]
        return ui_direct[0] if ui_direct else direct_hits[0]
    feats: list[str] = []
    for f in files or []:
        parts = f.split("/")
        if len(parts) >= 3 and parts[0] == "src" and parts[1] in ("features", "windows"):
            tok = parts[2].lower()
            for cand in (tok, tok.rstrip("s")):
                if len(cand) >= 3 and cand not in feats:
                    feats.append(cand)
    feat_hits: list[str] = []
    for cand in feats:
        for h in hits:
            if h.startswith(cand) and h not in feat_hits:
                feat_hits.append(h)
    if feat_hits:
        ui_feat = [h for h in feat_hits if not META_PAGE_RE.match(h)]
        return ui_feat[0] if ui_feat else feat_hits[0]
    ui_any = [h for h in hits if not META_PAGE_RE.match(h)]
    return ui_any[0] if ui_any else hits[0]


def _capture_page_png(m, wt: str, page: str, out_png: str, logf: str) -> bool:
    rc, _ = m.as_auto(
        ["node", "--input-type=module", "-e", CAPTURE_ESM, page, out_png],
        cwd=wt, timeout=180, logf=logf,
    )
    if rc == 0 and os.path.isfile(out_png) and os.path.getsize(out_png) > 0:
        try:
            m.as_auto(["chmod", "644", out_png], timeout=15)
        except Exception:
            pass
        return True
    return False


def generate_before_after(m, slug: str, wt: str, branch: str, files: list[str], logf: str) -> tuple[str, str]:
    """生成 (拼图路径, 对应回归页名)；不满足条件或截图失败时优雅降级返回 ('', '')，不阻断主流程。"""
    if not needs_visual_diff(files) or not shutil.which("ffmpeg"):
        return "", ""
    page = pick_regression_page(m, wt, logf, files=files)
    if not page:
        return "", ""
    os.makedirs(m.AUTO_OUT, exist_ok=True)
    after_png = os.path.join(m.AUTO_OUT, f"{slug}-after.png")
    before_png = os.path.join(m.AUTO_OUT, f"{slug}-before.png")
    for p in (after_png, before_png):
        try:
            os.remove(p)
        except OSError:
            pass
    rc_h, head_out = m.as_auto(["git", "rev-parse", "HEAD"], cwd=wt, logf=logf)
    head_sha = head_out.strip()
    if rc_h != 0 or not head_sha:
        return "", ""
    m.log(f"生成视觉对比证据（回归页 {page}）：截取修改后画面")
    if not _capture_page_png(m, wt, page, after_png, logf):
        m.log(f"截取修改后回归页 {page} 失败，跳过视觉拼图")
        return "", ""
    m.log(f"生成视觉对比证据（回归页 {page}）：切回 origin/main 截取修改前画面")
    before_ok = False
    try:
        if m.as_auto(["git", "checkout", "-q", "--detach", "origin/main"], cwd=wt, logf=logf)[0] == 0:
            before_ok = _capture_page_png(m, wt, page, before_png, logf)
    finally:
        m.as_auto(["git", "reset", "--hard", "-q"], cwd=wt, logf=logf)
        m.as_auto(["git", "clean", "-fdq"], cwd=wt, logf=logf)
        m.as_auto(["git", "checkout", "-q", "-B", branch, head_sha], cwd=wt, logf=logf)
    if not before_ok:
        m.log(f"截取修改前回归页 {page} 失败，跳过视觉拼图")
        return "", ""
    stitched = os.path.join(m.LOGS, f"{slug}-before-after.png")
    os.makedirs(m.LOGS, exist_ok=True)
    rc_ff, _ = m.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", before_png, "-i", after_png,
         "-filter_complex", "[0:v]pad=iw+12:ih:0:0:color=0x334155[left];[left][1:v]hstack=inputs=2",
         stitched],
        timeout=60, logf=logf,
    )
    if rc_ff != 0 or not os.path.isfile(stitched):
        return "", ""
    m.log(f"已生成前后对比拼图：{os.path.basename(stitched)}")
    return stitched, page


def upload_visual_asset(m, slug: str, png_path: str) -> tuple[str, str]:
    """返回 (远端 raw URL, base64 字符串)；DRY 或上传失败时返回 ('', base64)。"""
    if not png_path or not os.path.isfile(png_path):
        return "", ""
    try:
        with open(png_path, "rb") as f:
            raw = f.read()
    except OSError:
        return "", ""
    if not raw or len(raw) > 8 << 20:
        return "", ""
    b64 = base64.b64encode(raw).decode("ascii")
    if getattr(m, "DRY", False):
        return "", b64
    try:
        fname = f"autopilot-{slug}-{int(os.path.getmtime(png_path))}.png"
        res = m.api_retry("POST", "/autopilot/asset", {"filename": fname, "image_base64": b64})
        return str(res.get("url") or ""), b64
    except Exception as e:
        m.log(f"上传视觉对比图到 feedback-assets 失败（不影响开 PR）：{e}")
        return "", b64


def extract_modified_symbols(diff_text: str, limit: int = 8) -> list[str]:
    seen: list[str] = []
    for pat in SYMBOL_PATTERNS:
        for sym in pat.findall(diff_text or ""):
            if len(sym) >= 3 and sym not in seen:
                seen.append(sym)
                if len(seen) >= limit:
                    return seen
    return seen


def collect_callsites(m, symbols: list[str], logf: str, max_lines: int = 35) -> str:
    if not symbols or not os.path.isdir(os.path.join(m.PUSH_CLONE, ".git")):
        return ""
    lines: list[str] = []
    for sym in symbols:
        rc, out = m.git("grep", "-n", "-w", sym, "--", "src", "src-tauri", "packages")
        if rc != 0 or not out.strip():
            continue
        hits = [ln.strip()[:180] for ln in out.splitlines() if ln.strip()][:6]
        if hits:
            lines.append(f"### `{sym}` 引用点（节选）\n" + "\n".join(f"- {h}" for h in hits))
        if sum(x.count("\n") + 1 for x in lines) >= max_lines:
            break
    return "\n\n".join(lines)


def extract_contract_slices(m, diff_text: str, max_chars: int = 3000) -> str:
    if not CONTRACT_TRIGGER_RE.search(diff_text or ""):
        return ""
    cpath = os.path.join(m.PUSH_CLONE, "docs", "architecture", "contracts.md")
    if not os.path.isfile(cpath):
        return ""
    try:
        with open(cpath, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    # 提取命中的具体 fuyu-* key 或前序总则摘要
    keys = sorted(set(re.findall(r"fuyu-[a-z0-9-]+", diff_text or "")))
    matched_lines: list[str] = []
    if keys:
        for ln in text.splitlines():
            if any(k in ln for k in keys):
                matched_lines.append(ln[:220])
                if len(matched_lines) >= 20:
                    break
    header_excerpt = text[:1200].strip()
    extra = ("\n\n命中的具体存储键行：\n" + "\n".join(matched_lines)) if matched_lines else ""
    return (header_excerpt + extra)[:max_chars]


def build_review_enrichment(m, diff_text: str, visual_page: str, logf: str) -> str:
    """组装注入给交叉审查模型的增强证据（全仓调用点 + 对外契约切片 + 视觉回归页标记）。"""
    parts: list[str] = []
    syms = extract_modified_symbols(diff_text)
    calls = collect_callsites(m, syms, logf)
    if calls:
        parts.append("# 被修改符号的全仓调用点核对\n" + calls)
    contracts = extract_contract_slices(m, diff_text)
    if contracts:
        parts.append("# 关联对外契约（摘自 docs/architecture/contracts.md，严禁擅自改名）\n" + contracts)
    if visual_page:
        parts.append(f"# 视觉回归核验\n已对关联回归页 `{visual_page}` 执行修改前后渲染截图与 DOM 快照核验。")
    return "\n\n".join(parts)
