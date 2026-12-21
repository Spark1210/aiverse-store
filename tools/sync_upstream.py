#!/usr/bin/env python3
"""把 AiCode / Nox / liulei92 插件商店的 index.json 转换成 AiVerse 可直接安装的商店仓库。

干的事：拉上游 index -> 解析每个插件的包（Release 资产或 package_url）
-> 按 AiVerse 的 manifest 规则静态校验 -> 必要時重打包 -> 落地 packages/ 与 icons/ -> 重写 index.json。

用法：
  python3 tools/sync_upstream.py --config sources.json --out dist --dry-run
  GITHUB_TOKEN=xxx python3 tools/sync_upstream.py ...   # 解析 Release 资产需要 token

设计要点（对应 AiVerse 客户端的硬约束）：
  1. index 的 id / author / repository / version 必须与包内 plugin.json 完全一致，
     否则安装预览会以 FIELD_INVALID / REPOSITORY_MISMATCH 拒绕。
  2. 客户端优先用 package_url 直链下载，命中就不再调 GitHub API 列 packages/ 目录。
  3. 幂等：内容 sha256 没变就不落盘、不提交；上游下架的插件默认移除。
  4. 本轮拿不到合格新版不立刻下架（keep-last-good）：抓取 FAIL/RETRY、以及曾上架
     插件本轮校验 REJECT 时，沿用上一轮的包与索引条目，连续失败超过
     MAX_STALE_ROUNDS 轮才真正下架并告警；插件从所有上游索引消失时直接下架。
     上一轮的包若已被 prune，按上一轮条目的 package_url 回源恢复并校验 sha256。
  5. GitHub API 暂时不可用（限流/5xx/网络）单独记 RETRY，与「资产不存在」区分，
     不会因为一次限流把整仓插件误报成抓取失败。
  6. 已知不兼容插件（sources.json 的 known_incompatible）降级为提示级 KNOWN，
     不计入告警；拒绝原因一旦变化（出现预期外的新错误）立刻恢复 REJECT 告警。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from audit_plugin import audit_archive

API = "https://api.github.com"
UA = "aiverse-store-sync"
MAX_INDEX = 2 * 1024 * 1024
MAX_ARCHIVE = 16 * 1024 * 1024
MAX_ENTRIES = 512
MAX_FILE = 4 * 1024 * 1024
MAX_UNPACKED = 32 * 1024 * 1024
# keep-last-good 的容忍轮数：每 6 小时一轮，8 轮约 48 小时。
# 连续失败超过这个轮数仍恢复不了，才下架并计入告警，避免永久保留僵尸条目。
MAX_STALE_ROUNDS = 8


class ApiUnavailable(RuntimeError):
    """GitHub API 暂时不可用（限流/5xx/网络），属于可重试的暂时失败，不是「资产不存在」。"""

# ---------- AiVerse 侧常量（对齐 PluginManifestParser / PluginManifest / PluginIndexParser）----------
TOP_KEYS = {
    "$schema", "manifestVersion", "id", "name", "version", "publisher", "repository",
    "description", "license", "engines", "runtime", "contributes", "configPage",
    "styleTokens", "icon",
}
CONTRIB_KEYS = {
    "skills", "agents", "workspaceTools", "uiEntries", "tools", "hooks", "mcp",
    "providers", "sessionSources", "shizuku", "ssh", "overlay", "backup",
    "modelAccess", "configPage", "styleTokens",
}
SLOTS = {
    "settings.general", "settings.ai", "settings.environment", "settings.permissions",
    "settings.data", "settings.help", "drawer.footer", "chat.header.menu",
    "chat.welcome", "chat.session.menu", "files.tree.menu", "editor.selection.menu",
    "backup.data",
}
ACTION_ONLY = {"files.tree.menu", "editor.selection.menu"}
DATA_ONLY = {"backup.data"}
EVENTS = {
    "app.started", "agent.run.started", "agent.run.finished", "agent.request.started",
    "agent.request.finished", "agent.tool.started", "agent.tool.finished",
    "agent.compaction", "agent.tool.before", "agent.tool.after", "agent.http.before",
    "agent.permission.review", "plugin.installed", "plugin.uninstalled",
    "plugin.enabled", "plugin.disabled", "backup.export.before", "backup.import.finished",
}
TRANSFORM_EVENTS = {"agent.tool.before", "agent.tool.after", "agent.http.before"}
REVIEW_EVENTS = {"agent.permission.review"}
HOST_API = (1, 0, 0)

PLUGIN_ID = re.compile(r"^([\w\u00c0-\uffff-]{1,32})\.([\w\u00c0-\uffff-]{1,32})$")
PUBLISHER = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
AUTHOR = re.compile(r"^[\w\u00c0-\uffff-]{1,32}$")
HANDLER = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
TAGSET = {"provider", "tool", "skill", "agent", "mcp", "ui", "integration", "other"}
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$")
HTTP = {"User-Agent": UA}


# ------------------------------- 网络 -------------------------------
def _headers(accept_json: bool = False) -> dict[str, str]:
    h = dict(HTTP)
    if accept_json:
        h["Accept"] = "application/vnd.github+json"
        h["X-GitHub-Api-Version"] = "2022-11-28"
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def ascii_url(url: str) -> str:
    """插件 id 允许中文，包地址可能含非 ASCII；urllib 只接受 ASCII URL。"""
    return urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")


def localize(url: str, base: Path) -> str:
    """源地址与包地址允许写仓库内相对路径（自托管插件不进上游也能同步），
    统一转成 file:// URI 走同一套 get_bytes。"""
    if url.startswith(("http://", "https://", "file://")):
        return url
    return (base / url).resolve().as_uri()


def get_bytes(url: str, limit: int = MAX_ARCHIVE, accept_json: bool = False) -> bytes:
    req = urllib.request.Request(ascii_url(url), headers=_headers(accept_json))
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read(limit + 1)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {url}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"网络失败 {url}: {e.reason}") from e
    if len(data) > limit:
        raise RuntimeError(f"响应超过 {limit} 字节: {url}")
    return data


def get_json(url: str):
    return json.loads(get_bytes(url, limit=MAX_INDEX, accept_json=True))


def http_code(err: Exception) -> int | None:
    m = re.search(r"HTTP (\d{3})", str(err))
    return int(m.group(1)) if m else None


def is_transient(err: Exception) -> bool:
    """暂时失败：限流、服务端错误、网络问题——下一轮大概率自愈，不应触发下架/告警。"""
    code = http_code(err)
    if code is not None:
        return code in (403, 408, 429) or code >= 500
    return "网络失败" in str(err) or "timed out" in str(err).lower()


# ------------------------------- 校验 -------------------------------
def semver_ok(v: str) -> bool:
    return bool(v) and not v.startswith("v") and SEMVER.match(v) is not None


def semver_key(v: str) -> tuple:
    """粗粒度排序键：正式版 > 预发布；数字段按数值比较。"""
    m = SEMVER.match(v or "")
    if not m:
        return (0, 0, 0, 0, ())
    pre = m.group(4)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if pre else 1, pre or "")


def api_range_ok(text: str) -> bool:
    """只接受 ^x / ~x / >=x / 精确版本；范围必须包含宿主 1.0.0。"""
    t = text.strip()
    m = re.match(r"^(\^|~|>=|=)?(\d+)\.(\d+)\.(\d+)(?:\s+[<>]=?\d+\.\d+\.\d+)?$", t)
    if not m:
        m2 = re.match(r"^>=(\d+\.\d+\.\d+)\s+<(\d+\.\d+\.\d+)$", t)
        if not m2:
            return False
        lo = tuple(int(x) for x in m2.group(1).split("."))
        hi = tuple(int(x) for x in m2.group(2).split("."))
        return lo <= HOST_API < hi
    op = m.group(1) or "="
    major, minor, patch = (int(m.group(i)) for i in (2, 3, 4))
    if op == "^":
        return major == HOST_API[0]
    if op == "~":
        return (major, minor) == HOST_API[:2]
    if op == ">=":
        return HOST_API >= (major, minor, patch)
    return (major, minor, patch) == HOST_API


def safe_path(p: str, ext: tuple[str, ...]) -> bool:
    if not isinstance(p, str) or not p or len(p) > 200 or p.startswith("/"):
        return False
    if "\\" in p or ".." in p.split("/") or "" in p.split("/"):
        return False
    return p.lower().endswith(ext)


def check_archive(zf: zipfile.ZipFile) -> list[str]:
    errs = []
    names = zf.namelist()
    if len(names) > MAX_ENTRIES:
        errs.append(f"条目过多 {len(names)}")
    total = 0
    seen = set()
    for info in zf.infolist():
        if info.file_size > MAX_FILE:
            errs.append(f"单文件过大 {info.filename}")
        total += info.file_size
        low = info.filename.lower()
        if low in seen:
            errs.append(f"重复条目 {info.filename}")
        seen.add(low)
        if info.filename.startswith("/") or ".." in info.filename.split("/"):
            errs.append(f"路径不安全 {info.filename}")
    if total > MAX_UNPACKED:
        errs.append(f"解压后过大 {total}")
    return errs


def check_manifest(m: dict, host_api=HOST_API) -> tuple[list[str], list[str]]:
    """返回 (阻断安装的硬错误, 仅提示的软警告)。"""
    errs: list[str] = []
    warns: list[str] = []

    for k in m:
        if k not in TOP_KEYS:
            errs.append(f"UNSUPPORTED_FIELD:{k}")
    if m.get("manifestVersion") != 1:
        errs.append("manifestVersion != 1")

    pid = m.get("id", "")
    mm = PLUGIN_ID.match(pid) if isinstance(pid, str) else None
    if not mm:
        errs.append(f"id 非法:{pid}")
    pub = m.get("publisher", "")
    if not isinstance(pub, str) or not PUBLISHER.match(pub):
        errs.append(f"publisher 非法（需小写 ASCII）:{pub}")
    elif mm and pid.split(".")[0] != pub:
        errs.append(f"publisher != id 首段:{pub}")

    for field, limit, nl in (("name", 80, False), ("description", 600, True)):
        v = m.get(field)
        if isinstance(v, str):
            if not v.strip() or len(v) > limit:
                errs.append(f"{field} 非法")
        elif isinstance(v, dict):
            if not v:
                errs.append(f"{field} 空映射")
            for tag, text in v.items():
                if not isinstance(text, str) or not text.strip() or len(text) > limit:
                    errs.append(f"{field}.{tag} 非法")
                if not nl and "\n" in text:
                    errs.append(f"{field} 含换行")
        else:
            errs.append(f"{field} 缺失或类型错误")

    if not semver_ok(m.get("version", "")):
        errs.append(f"version 非法:{m.get('version')}")
    repo = m.get("repository", "")
    if not isinstance(repo, str) or not repo.startswith("https://") or "?" in repo or "#" in repo:
        errs.append(f"repository 非法:{repo}")

    api = (m.get("engines") or {}).get("pluginApi")
    if not api or not api_range_ok(api):
        errs.append(f"engines.pluginApi 不兼容:{api}")

    c = m.get("contributes")
    if not isinstance(c, dict) or not c:
        errs.append("contributes 缺失或为空")
        c = {}
    for k in c:
        if k not in CONTRIB_KEYS:
            errs.append(f"UNSUPPORTED_CONTRIBUTION:{k}")

    ui = c.get("uiEntries") or []
    if len(ui) > 4:
        warns.append(f"uiEntries 数量 {len(ui)}（每插件上限 2 条，可能被拒）")
    for e in ui:
        slot = e.get("slot")
        if slot not in SLOTS:
            errs.append(f"slot 未知:{slot}")
        page, handler, confirm = e.get("page"), e.get("handler"), e.get("confirm")
        if slot in DATA_ONLY:
            if page or handler or confirm:
                errs.append("backup.data 只接受 id/title/icon")
        elif bool(page) == bool(handler):
            errs.append(f"uiEntry {e.get('id')} 的 page/handler 必须二选一")
        if slot in ACTION_ONLY and page:
            errs.append(f"动作槽位不接受 page:{slot}")
        if isinstance(slot, str) and slot.startswith("settings.") and handler:
            errs.append(f"设置槽位不接受 handler:{slot}")
        if page and not safe_path(page, (".html", ".htm")):
            errs.append(f"page 非法:{page}")

    for h in c.get("hooks") or []:
        ev, mode = h.get("event"), (h.get("mode") or "observe")
        if ev not in EVENTS:
            errs.append(f"hook 事件未知:{ev}")
        elif ev in TRANSFORM_EVENTS and mode != "transform":
            errs.append(f"hook {h.get('id')} 需 mode=transform")
        elif ev in REVIEW_EVENTS and mode != "review":
            errs.append(f"hook {h.get('id')} 需 mode=review")
        elif ev not in TRANSFORM_EVENTS | REVIEW_EVENTS and mode != "observe":
            errs.append(f"hook {h.get('id')} 只能 mode=observe")
        if not HANDLER.match(str(h.get("handler", ""))):
            errs.append(f"hook handler 非法:{h.get('handler')}")

    for t in c.get("tools") or []:
        if not HANDLER.match(str(t.get("handler", ""))):
            errs.append(f"tool handler 非法:{t.get('handler')}")
        if not safe_path(t.get("inputSchema", ""), (".json",)):
            errs.append(f"tool inputSchema 非法:{t.get('inputSchema')}")

    for p in c.get("providers") or []:
        if p.get("format") != "openai":
            errs.append("providers.format 只支持 openai")
        if not str(p.get("baseUrl", "")).startswith(("http://", "https://")):
            errs.append("providers.baseUrl 非法")

    for s in c.get("skills") or []:
        if not safe_path(s.get("file", ""), (".md",)):
            errs.append(f"skill file 非法:{s.get('file')}")
    for a in c.get("agents") or []:
        if not safe_path(a.get("file", ""), (".md",)):
            errs.append(f"agent file 非法:{a.get('file')}")

    for w in c.get("workspaceTools") or []:
        if not safe_path(w.get("pageFile", ""), (".html", ".htm")):
            errs.append(f"workspaceTool pageFile 非法:{w.get('pageFile')}")
    if c.get("configPage") and not safe_path(c["configPage"], (".html", ".htm")):
        errs.append(f"configPage 非法:{c['configPage']}")

    ov = c.get("overlay")
    if ov:
        for s in ov.get("surfaces") or []:
            if not safe_path(s.get("page", ""), (".html", ".htm")):
                errs.append(f"overlay page 非法:{s.get('page')}")

    rt = m.get("runtime")
    if rt:
        typ, entry = rt.get("type"), rt.get("entry", "")
        if typ not in ("javascript", "python"):
            errs.append(f"runtime.type 非法:{typ}")
        elif not safe_path(entry, ((".js", ".mjs", ".cjs") if typ == "javascript" else (".py",))):
            errs.append(f"runtime.entry 非法:{entry}")
    needs_runtime = bool(c.get("tools")) or bool(c.get("hooks")) or any(
        isinstance(e, dict) and e.get("handler") for e in (c.get("uiEntries") or [])
    )
    if needs_runtime and not rt:
        errs.append("声明了 tools/hooks/动作入口但缺 runtime")

    icon = m.get("icon")
    if icon is not None:
        if not isinstance(icon, str) or (
            not icon.lower().endswith((".png", ".webp")) and not re.match(r"^[a-z][a-z0-9-]{0,31}$", icon)
        ):
            errs.append(f"icon 非法:{icon}")

    return errs, warns


def check_index_entry(p: dict) -> list[str]:
    errs = []
    pid = p.get("id", "")
    if not PLUGIN_ID.match(pid):
        errs.append(f"index id 非法:{pid}")
    author = p.get("author", "")
    if not AUTHOR.match(str(author)):
        errs.append(f"index author 非法:{author}")
    elif pid and pid.split(".")[0] != author:
        errs.append(f"index author 与 id 首段不一致:{author}")
    if not str(p.get("repository", "")).startswith("https://github.com/"):
        errs.append("repository 必须是 github.com https 地址")
    if p.get("version") and not semver_ok(p["version"]):
        errs.append(f"version 非法:{p.get('version')}")
    tags = p.get("tags") or []
    if len(tags) > 4 or len(set(tags)) != len(tags) or any(t not in TAGSET for t in tags):
        errs.append(f"tags 非法:{tags}")
    for key in ("logo", "homepage"):
        if p.get(key) and not str(p[key]).startswith("https://"):
            errs.append(f"{key} 必须是 https")
    return errs


# ------------------------------- 补丁 / 包解析 -------------------------------
TEXT_PATCH_EXT = {
    ".js", ".mjs", ".cjs", ".ts", ".html", ".htm", ".json", ".md",
    ".yaml", ".yml", ".txt", ".css", ".vue", ".xml", ".svg",
}


def ascii_id_ok(pid: str) -> bool:
    """id 两段是否都已是 ASCII 小写字母开头（补丁退役的必要条件，不是充分条件）。"""
    parts = pid.split(".")
    return len(parts) == 2 and all(re.match(r"^[a-z][a-z0-9-]{0,31}$", p) for p in parts)


def store_repo_url(public_base: str) -> str:
    """raw.githubusercontent.com/<owner>/<repo>/main -> https://github.com/<owner>/<repo>"""
    m = re.match(r"^https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/", public_base)
    return f"https://github.com/{m.group(1)}/{m.group(2)}" if m else public_base


def oversized_match(blob: bytes, patch: dict) -> bool:
    """补丁的 replace_oversized_file 规则在当前包里是否仍命中超限文件。"""
    rule = patch.get("replace_oversized_file") or {}
    pattern = rule.get("pattern")
    if not pattern:
        return False
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        return any(fnmatch.fnmatch(info.filename, pattern) and info.file_size > MAX_FILE
                   for info in zf.infolist())


def repack(blob: bytes, patch: dict, old_id: str, store_repo: str) -> bytes:
    """按补丁重写 plugin.json，并把包内写死的旧 id 全量替换。

    new_id/new_publisher 可缺省（id 本就合规、只需修包内文件的补丁，如超限字体）：
    缺省时 id/publisher 原样保留，也不做文本 id 替换。
    replace_oversized_file：命中的超限文件内容替换为包内 with_sibling_pattern
    命中的未超限同族文件（文件名不变，CSS @font-face 等引用零改动；找不到
    替代文件时移除该条目，浏览器对缺失字体自动回退系统字体）。

    逐条保留原 entry 顺序、压缩方式与时间戳，保证同一输入两次重打包产出字节一致
    （同步流水线靠 sha256 判断「有没有变」，不确定性会让它每轮都误判成有更新）。
    """
    src = zipfile.ZipFile(io.BytesIO(blob))
    new_id = patch.get("new_id") or old_id
    rule = patch.get("replace_oversized_file") or {}
    pattern, sibling_pattern = rule.get("pattern"), rule.get("with_sibling_pattern")
    replacement = None
    if pattern and sibling_pattern:
        for info in sorted(src.infolist(), key=lambda i: i.filename):
            if fnmatch.fnmatch(info.filename, sibling_pattern) \
                    and not fnmatch.fnmatch(info.filename, pattern) \
                    and info.file_size <= MAX_FILE:
                replacement = src.read(info)
                break
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            name = info.filename
            if pattern and fnmatch.fnmatch(name, pattern) and info.file_size > MAX_FILE:
                if replacement is None:
                    continue  # 无替代文件：移除超限条目，引用方回退系统字体
                data = replacement
            elif name == "plugin.json":
                manifest = json.loads(data.decode("utf-8"))
                if patch.get("new_id"):
                    manifest["id"] = new_id
                if patch.get("new_publisher"):
                    manifest["publisher"] = patch["new_publisher"]
                if patch.get("repository") == "store":
                    manifest["repository"] = store_repo
                append = patch.get("description_append") or {}
                desc = manifest.get("description")
                if append and isinstance(desc, str):
                    manifest["description"] = desc + (append.get("default") or "")
                elif append and isinstance(desc, dict):
                    for key in list(desc):
                        suffix = append.get(key) or append.get("default") or ""
                        desc[key] = desc[key] + suffix
                data = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            elif new_id != old_id and Path(name).suffix.lower() in TEXT_PATCH_EXT:
                try:
                    data = data.decode("utf-8").replace(old_id, new_id).encode("utf-8")
                except UnicodeDecodeError:
                    pass
            zi = zipfile.ZipInfo(name, date_time=info.date_time)
            zi.compress_type = info.compress_type
            zi.external_attr = info.external_attr
            dst.writestr(zi, data)
    return out.getvalue()


def resolve_nox(entry: dict, repo_root: Path) -> tuple[str, str] | None:
    url = entry.get("package_url")
    return (localize(url, repo_root), entry.get("version", "")) if url else None


def resolve_release(entry: dict, cache: dict) -> tuple[str, str] | None:
    """在插件自己的仓库里按 Release 资产名 {id}_{version}.zip 查找（tag 规则各仓库不统一，不能拼 URL）。"""
    repo_url = entry.get("repository", "")
    m = re.match(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", repo_url)
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if (owner, repo) not in cache:
        try:
            cache[(owner, repo)] = get_json(f"{API}/repos/{owner}/{repo}/releases?per_page=100")
        except RuntimeError as e:
            if http_code(e) == 404:
                # 仓库不存在/转私有：资产确实拿不到，按「找不到包」处理
                cache[(owner, repo)] = []
            else:
                # 限流/5xx/网络：不能把 API 故障误判成资产不存在，整仓插件会一起被误杀
                raise ApiUnavailable(f"{owner}/{repo} releases 查询失败: {e}") from e
    releases = cache[(owner, repo)] or []
    want = f"{entry['id']}_{entry['version']}.zip"
    for rel in releases:
        if rel.get("draft"):
            continue
        for asset in rel.get("assets") or []:
            if asset.get("name") == want:
                return asset["browser_download_url"], entry["version"]
    return None


# ------------------------------- 主流程 -------------------------------
def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def build_index(out_dir: Path, cfg: dict, public_base: str, patches: dict,
                audit_mode: str, dry_run: bool, repo_root: Path) -> dict:
    store_repo = store_repo_url(public_base)
    packages_dir = out_dir / "packages"
    icons_dir = out_dir / "icons"
    state_path = out_dir / "state" / "upstream.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}

    # keep-last-good 需要上一轮的索引与状态：抓取失败时原样沿用上一轮条目。
    prev_index_path = out_dir / "index.json"
    prev_entries: dict[str, dict] = {}
    if prev_index_path.is_file():
        try:
            for e in json.loads(prev_index_path.read_text(encoding="utf-8")).get("plugins") or []:
                if e.get("id"):
                    prev_entries[e["id"]] = e
        except (json.JSONDecodeError, OSError):
            prev_entries = {}
    prev_state = dict(state)
    # 上游 id -> 上一轮最终 id（补丁重打包的插件两者不同）
    prev_final_by_upstream = {
        (v.get("upstream_id") or k): k for k, v in prev_state.items() if isinstance(v, dict)
    }
    known_incompatible: dict = cfg.get("known_incompatible") or {}

    report: list[dict] = []
    best: dict[str, dict] = {}
    release_cache: dict = {}
    # 本轮未拿到合格新版（抓取 FAIL/RETRY + 曾上架插件校验 REJECT），
    # 按上游 id 记，用于 keep-last-good 判定
    keep_failures: dict[str, list[tuple[str, str]]] = {}

    for src in cfg["sources"]:
        name = src["name"]
        try:
            upstream = get_json(localize(src["url"], repo_root))
        except Exception as e:
            report.append({"source": name, "fatal": f"索引拉取失败: {e}"})
            continue
        if upstream.get("schema_version") != 1:
            report.append({"source": name, "fatal": f"schema_version={upstream.get('schema_version')}"})
            continue

        for item in upstream.get("plugins") or []:
            pid = item.get("id")
            if not pid:
                continue
            override = (cfg.get("overrides") or {}).get(pid) or {}
            if override.get("skip"):
                report.append({"source": name, "id": pid, "status": "SKIP", "why": "配置排除"})
                continue
            patch = patches.get(pid)
            base_errs = check_index_entry(item)
            if patch and patch.get("new_id"):
                # 改 id 的补丁条目，id/author 由重打包修好，不再按上游索引值判死；
                # 只修包内文件（如超限字体）的补丁不改 id，索引仍按原规则校验。
                base_errs = [e for e in base_errs if not e.startswith(("index author", "index id"))]
            if base_errs:
                report.append({"source": name, "id": pid, "status": "SKIP", "why": base_errs})
                continue

            try:
                resolved = resolve_nox(item, repo_root) if src["package"] == "package_url" else resolve_release(item, release_cache)
            except ApiUnavailable as e:
                report.append({"source": name, "id": pid, "status": "RETRY", "why": f"GitHub API 暂时不可用: {e}"})
                keep_failures.setdefault(pid, []).append(("RETRY", str(e)))
                continue
            if not resolved:
                report.append({"source": name, "id": pid, "status": "FAIL", "why": "找不到可下载的插件包"})
                keep_failures.setdefault(pid, []).append(("FAIL", "找不到可下载的插件包"))
                continue
            url, version = resolved

            try:
                blob = get_bytes(url)
            except Exception as e:
                status = "RETRY" if is_transient(e) else "FAIL"
                report.append({"source": name, "id": pid, "status": status, "why": f"下载失败: {e}"})
                keep_failures.setdefault(pid, []).append((status, f"下载失败: {e}"))
                continue
            upstream_sha = hashlib.sha256(blob).hexdigest()

            with zipfile.ZipFile(io.BytesIO(blob)) as zf:
                arch_errs = check_archive(zf)
                if "plugin.json" not in zf.namelist():
                    report.append({"source": name, "id": pid, "status": "FAIL", "why": "包根缺 plugin.json"})
                    keep_failures.setdefault(pid, []).append(("FAIL", "包根缺 plugin.json"))
                    continue
                manifest = json.loads(zf.read("plugin.json").decode("utf-8"))

            # 补丁层：上游 publisher 不合 AiVerse 规则时，重打包并全量替换旧 id。
            # 补丁每次同步都对「刚下载的上游包」重新执行，所以上游发新版会自动跟着重打包。
            patched = False
            if patch:
                mid = manifest.get("id", "")
                mpub = manifest.get("publisher", "")
                # 退役必须同时满足：id 两段 ASCII、publisher 合法、且 publisher 等于 id 首段。
                # 少了最后一条，像 plan.planfirst 这种 id 全 ASCII 但 publisher 与首段不符的包
                # 会被误判成「上游已合规」，补丁被跳过，包又掉回去。
                if patch.get("retire_if_upstream_ok") and ascii_id_ok(mid) \
                        and PUBLISHER.match(mpub) and mid.split(".")[0] == mpub:
                    report.append({"source": name, "id": pid, "status": "INFO",
                                   "why": "上游已合规，补丁自动退役"})
                elif patch.get("retire_if_no_oversized_match") \
                        and not oversized_match(blob, patch):
                    # 超限文件补丁：上游包里已无命中的超限文件（修好了字体），
                    # 补丁自动退役、回到薄镜像，不再改 repository/description。
                    report.append({"source": name, "id": pid, "status": "INFO",
                                   "why": "上游已无超限文件，补丁自动退役"})
                else:
                    blob = repack(blob, patch, pid, store_repo)
                    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
                        manifest = json.loads(zf.read("plugin.json").decode("utf-8"))
                        # 校验对象是重打包后的包：arch_errs 必须按新包重算，
                        # 否则上游的「单文件过大」会继续把已修好的包判死。
                        arch_errs = check_archive(zf)
                    patched = True

            sha = hashlib.sha256(blob).hexdigest()
            final_id = manifest.get("id", pid)
            errs, warns = check_manifest(manifest)
            errs += arch_errs

            # 包是唯一事实来源：index 一律跟着包内 plugin.json 的四项走。
            if final_id != pid and not patched:
                errs.append(f"包内 id 与索引 id 不一致，疑似错包:{final_id}")
            mrepo = manifest.get("repository", "")
            if not str(mrepo).startswith("https://github.com/"):
                errs.append(f"包内 repository 不是 github.com 地址，需重打包:{mrepo}")
            mversion = manifest.get("version", "")
            if mversion != version:
                warns.append(f"索引版本 {version} 与包内 {mversion} 不一致，以包内为准")

            if not errs:
                problems, suspicious = audit_archive(blob)
                if problems:
                    errs += [f"审计: {p}" for p in problems]
                elif suspicious:
                    tag = "审计(strict)" if audit_mode == "strict" else "审计(警告)"
                    if audit_mode == "strict":
                        errs += [f"{tag}: {s}" for s in suspicious]
                    else:
                        warns += [f"{tag}: {s}" for s in suspicious]

            if errs:
                # 已知不兼容：拒绝原因全部命中预期清单时降级为提示，不进告警计数；
                # 只要出现一个预期外的新错误，立刻恢复 REJECT，避免把新问题一起吞掉。
                expected = known_incompatible.get(pid) or []
                if expected and all(any(x in e for x in expected) for e in errs):
                    report.append({"source": name, "id": pid, "status": "KNOWN", "why": errs, "warns": warns})
                elif final_id in prev_entries or (prev_final_by_upstream.get(pid) or pid) in prev_entries:
                    # 曾上架插件本轮校验被拒：不立刻下架，先走 keep-last-good 沿用
                    # 上一版（STALE），连续超轮数仍被拒才下架告警。报告行由
                    # keep-last-good 段统一出（STALE 或过期 FAIL），这里不重复报 REJECT。
                    keep_failures.setdefault(pid, []).append(("REJECT", "；".join(errs)))
                else:
                    report.append({"source": name, "id": pid, "status": "REJECT", "why": errs, "warns": warns})
                continue

            # 同一 id 可能同时出现在多个上游；不做「先到先得」，取版本最高的那份。
            prev = best.get(final_id)
            if prev and semver_key(mversion) <= semver_key(prev["version"]):
                report.append({"source": name, "id": pid, "status": "SKIP",
                               "why": f"已有更高版本 {prev['version']}（{prev['source']}）"})
                continue
            if prev:
                report.append({"source": name, "id": pid, "status": "SKIP",
                               "why": f"被更高版本 {mversion} 覆盖"})
            best[final_id] = {
                "source": name, "version": mversion, "blob": blob, "sha": sha,
                "item": item, "override": override, "manifest": manifest,
                "repo": mrepo, "warns": warns, "patched": patched,
                "upstream_sha": upstream_sha, "upstream_id": pid,
            }

    # keep-last-good：本轮未拿到合格新版（抓取 FAIL/RETRY 或曾上架插件校验
    # REJECT）、但上一轮上架过的插件，沿用上一轮条目与包。KNOWN 是已知不兼容
    # 的校验层结论，不沿用旧包。插件从所有上游索引消失时不会进 keep_failures，
    # 照常下架。
    ok_upstream_ids = {c["upstream_id"] for c in best.values()}
    stale_entries: list[dict] = []
    for pid, fails in sorted(keep_failures.items()):
        if pid in ok_upstream_ids or pid in best:
            continue  # 另一个源已经成功拿到，不需要沿用
        final_id = prev_final_by_upstream.get(pid) or pid
        prev_entry = prev_entries.get(final_id)
        prev_st = prev_state.get(final_id) or {}
        if not prev_entry or final_id in best:
            continue
        prev_pkg = packages_dir / f"{final_id}_{prev_entry.get('version')}.zip"
        rounds = int(prev_st.get("stale_rounds") or 0)
        why = "；".join(f"{s}: {w}" for s, w in fails)
        if rounds >= MAX_STALE_ROUNDS:
            report.append({"source": prev_st.get("source", "-"), "id": final_id, "status": "FAIL",
                           "why": f"连续 {rounds} 轮未恢复，下架（{why}）"})
            continue
        entry = dict(prev_entry)
        if not prev_pkg.is_file():
            # 上一轮的包已被 prune：按上一轮条目的 package_url 回源恢复，
            # 并用 state 里记的 sha256 验真，验不过不沿用。
            restored = False
            url = str(prev_entry.get("package_url") or "")
            if url.startswith(("http://", "https://")):
                try:
                    blob = get_bytes(url)
                    want = prev_st.get("sha256")
                    if not want or hashlib.sha256(blob).hexdigest() == want:
                        if not dry_run:
                            packages_dir.mkdir(parents=True, exist_ok=True)
                            prev_pkg.write_bytes(blob)
                        restored = True
                except Exception:
                    restored = False
            if not restored:
                report.append({"source": prev_st.get("source", "-"), "id": final_id, "status": "FAIL",
                               "why": f"上一轮的包不在仓库里且回源恢复失败，无法沿用（{why}）"})
                continue
            entry["package_url"] = f"{public_base}/packages/{prev_pkg.name}"
            # 图标同样可能已被 prune：logo 指向历史地址时回源恢复并归一化。
            logo = str(entry.get("logo") or "")
            if logo.startswith(("http://", "https://")):
                ext = os.path.splitext(urllib.parse.urlparse(logo).path)[1] or ".png"
                icon_path = icons_dir / f"{final_id}{ext}"
                if not icon_path.is_file():
                    try:
                        data = get_bytes(logo, limit=512 * 1024)
                        if not dry_run:
                            icons_dir.mkdir(parents=True, exist_ok=True)
                            icon_path.write_bytes(data)
                        entry["logo"] = f"{public_base}/icons/{final_id}{ext}"
                    except Exception:
                        pass
        stale_entries.append(entry)
        state[final_id] = {**prev_st, "stale_rounds": rounds + 1, "last_failure": why}
        report.append({"source": prev_st.get("source", "-"), "id": final_id, "status": "STALE",
                       "version": prev_entry.get("version", ""),
                       "why": f"本轮未拿到合格新版，沿用上一版（第 {rounds + 1}/{MAX_STALE_ROUNDS} 轮）：{why}"})

    # 落地：包 + 图标 + 索引条目
    entries = []
    for pid, c in sorted(best.items()):
        fname = f"{pid}_{c['version']}.zip"
        logo = c["override"].get("logo") or c["item"].get("logo")
        if not dry_run:
            packages_dir.mkdir(parents=True, exist_ok=True)
            target = packages_dir / fname
            if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != c["sha"]:
                target.write_bytes(c["blob"])
            if logo:
                try:
                    ext = os.path.splitext(urllib.parse.urlparse(logo).path)[1] or ".png"
                    icons_dir.mkdir(parents=True, exist_ok=True)
                    (icons_dir / f"{pid}{ext}").write_bytes(get_bytes(logo, limit=512 * 1024))
                    logo = f"{public_base}/icons/{pid}{ext}"
                except Exception:
                    pass

        item = c["item"]
        entry = {
            "id": pid,
            "name": item["name"],
            "description": item["description"],
            "author": c["manifest"]["publisher"],
            "repository": c["repo"],   # 以包内清单为准，保证安装时的四项一致性
            "version": c["version"],
            "license": item.get("license") or c["manifest"].get("license") or "MIT",
            "tags": item.get("tags") or [],
            "package_url": f"{public_base}/packages/{fname}",
        }
        if logo:
            entry["logo"] = logo
        if item.get("icon"):
            entry["icon"] = item["icon"]
        if item.get("homepage"):
            entry["homepage"] = item["homepage"]
        if item.get("min_app_version"):
            entry["min_app_version"] = item["min_app_version"]
        entry.update(c["override"].get("index") or {})
        entries.append(entry)

        state[pid] = {
            "source": c["source"], "version": c["version"], "sha256": c["sha"],
            "upstream_id": c["upstream_id"], "upstream_sha256": c["upstream_sha"],
            "patched": c["patched"],
            "upstream_package_url": c["item"].get("package_url"),
            "stale_rounds": 0,
        }
        report.append({"source": c["source"], "id": pid, "status": "OK",
                       "version": c["version"], "warns": c["warns"]})

    entries.extend(stale_entries)
    index = {"schema_version": 1, "plugins": sorted(entries, key=lambda e: e["id"])}
    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "index.json").write_text(
            json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "state").mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                              encoding="utf-8")

    ok = sum(1 for r in report if r.get("status") == "OK")
    stale = sum(1 for r in report if r.get("status") == "STALE")
    print(f"\n可上架 {ok + stale} 个，跳过/拒绝 {len(report) - ok - stale} 个")
    for r in report:
        if r.get("status") == "OK":
            print(f"  OK      {r['id']} {r['version']}")
        elif r.get("status") == "STALE":
            print(f"  STALE   {r['id']} {r['version']}  {r.get('why')}")
        elif r.get("fatal"):
            print(f"  FAIL    {r.get('source', '-')}  {r['fatal']}")
        else:
            print(f"  {r.get('status', '-'):<7} {r.get('id', '-')}  {r.get('why')}")
    return index


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--public-base", default="", help="例如 https://raw.githubusercontent.com/<你>/<仓库>/main")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    base = args.public_base or cfg.get("public_base", "")
    if not base:
        print("缺少 public_base（写进 package_url 的仓库 raw 前缀）", file=sys.stderr)
        return 2

    patches_path = args.config.parent / (cfg.get("patches") or "patches.json")
    patches = {}
    if patches_path.is_file():
        patches = json.loads(patches_path.read_text(encoding="utf-8")).get("patches") or {}

    build_index(args.out, cfg, base.rstrip("/"), patches,
                cfg.get("audit_mode", "warn"), args.dry_run, args.config.parent.resolve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
