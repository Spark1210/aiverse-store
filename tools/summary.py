#!/usr/bin/env python3
"""把同步日志变成 Actions 摘要 + 失败计数。

输入：
  --log      sync_upstream.py 的控制台输出（tee 下来的）
  --before   上一轮 state/upstream.json（判断谁是这轮新增/升级）
  --summary  写 markdown 的文件（给 $GITHUB_STEP_SUMMARY 和 issue 正文用）
  --fail     写失败插件数量的文件（给告警步骤用）

只做展示，不影响同步结果。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

# 日志行格式："  OK      <id> <version>" / "  REJECT  <id>  <原因>"
LINE = re.compile(r"^ {2}(OK|SKIP|REJECT|FAIL|INFO|STALE|KNOWN|RETRY)\s+(\S+)\s*(.*)$")
HEADER = re.compile(r"可上架 (\d+) 个，跳过/拒绝 (\d+) 个")
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")


def semver_key(v: str) -> tuple:
    m = SEMVER.match(v or "")
    if not m:
        return (0, 0, 0, 0, "")
    pre = m.group(4)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if pre else 1, pre or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", type=Path, required=True)
    ap.add_argument("--before", type=Path)
    ap.add_argument("--summary", type=Path, required=True)
    ap.add_argument("--fail", type=Path, required=True)
    args = ap.parse_args()

    rows: dict[str, list[tuple[str, str]]] = {
        "OK": [], "SKIP": [], "REJECT": [], "FAIL": [], "INFO": [],
        "STALE": [], "KNOWN": [], "RETRY": [],
    }
    total_ok = total_other = 0
    for line in args.log.read_text(encoding="utf-8", errors="replace").splitlines():
        m = HEADER.search(line)
        if m:
            total_ok, total_other = int(m.group(1)), int(m.group(2))
            continue
        m = LINE.match(line)
        if m:
            rows[m.group(1)].append((m.group(2), (m.group(3) or "").strip()))

    before: dict = {}
    if args.before and args.before.is_file():
        try:
            before = json.loads(args.before.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            before = {}

    # 本轮实际在架的：新拿到的 OK + 沿用上一版的 STALE（行首第一个词是版本号）
    listed: dict[str, str] = {pid: ver for pid, ver in rows["OK"]}
    for pid, rest in rows["STALE"]:
        listed[pid] = rest.split()[0] if rest.split() else ""

    # 已被 keep-last-good 沿用上一版的插件，本轮的 FAIL/REJECT 已兜底：
    # 不进失败栏目、不进告警指纹与计数（原因已写在 STALE 行里）。
    stale_ids = {pid for pid, _ in rows["STALE"]}
    for key in ("REJECT", "FAIL"):
        rows[key] = [(pid, why) for pid, why in rows[key] if pid not in stale_ids]

    added = [pid for pid in listed if pid not in before]
    upgraded, downgraded = [], []
    for pid, ver in listed.items():
        old = (before.get(pid) or {}).get("version")
        if old and old != ver:
            (upgraded if semver_key(ver) > semver_key(old) else downgraded).append((pid, old, ver))
    removed = [pid for pid in before if pid not in listed]

    lines = [f"## 本次同步：{total_ok} 个上架，{total_other} 个未上架", ""]
    if added:
        lines.append(f"- **新增 {len(added)} 个**：" + "、".join(f"`{p}`" for p in added))
    if upgraded:
        lines.append(f"- **升级 {len(upgraded)} 个**：" + "、".join(f"`{p}` {o}→{v}" for p, o, v in upgraded))
    if downgraded:
        lines.append(f"- **降级 {len(downgraded)} 个**：" + "、".join(f"`{p}` {o}→{v}" for p, o, v in downgraded))
    if removed:
        lines.append(f"- **下架 {len(removed)} 个**：" + "、".join(f"`{p}`" for p in removed))
    if not added and not upgraded and not downgraded and not removed:
        lines.append("- 上架清单与上一轮一致（内容没变就不会产生提交）")

    for key, title in (("REJECT", "未通过校验"), ("FAIL", "抓取失败"),
                       ("RETRY", "暂时失败（API/网络，下一轮重试）"),
                       ("STALE", "本轮失败，沿用上一版"),
                       ("KNOWN", "已知不兼容（仅提示，不告警）"),
                       ("SKIP", "跳过"), ("INFO", "提示")):
        if rows[key]:
            lines += ["", f"### {title}（{len(rows[key])}）", ""]
            for pid, why in rows[key]:
                lines.append(f"- `{pid}` — {why[:300]}")

    # 告警去重指纹：只看会触发告警的失败集合（REJECT+FAIL 的 id 与原因），
    # 摘要里其他内容（计数、新增名单等）变化不再导致重复评论。
    fail_lines = sorted(f"{k} {pid} {why}" for k in ("REJECT", "FAIL") for pid, why in rows[k])
    fingerprint = hashlib.sha256("\n".join(fail_lines).encode("utf-8")).hexdigest()[:16]
    lines += ["", f"<!-- sync-fail-fingerprint: {fingerprint} -->"]

    args.summary.write_text("\n".join(lines), encoding="utf-8")
    # KNOWN（已知不兼容）与 RETRY/STALE（暂时失败已兜底）不计入告警
    args.fail.write_text(str(len(rows["REJECT"]) + len(rows["FAIL"])), encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
