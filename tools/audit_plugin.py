#!/usr/bin/env python3
"""插件包静态审计（移植 Nox 商店 audit_plugin.py 的策略）。

两级判定：
  - 硬拦截（problems）：包内有可执行产物、路径越界、文件数超限，
    以及「读取本机凭据 / 其他应用私有目录 / 设备标识」同时伴随网络外传。
  - 可疑项（suspicious）：eval / new Function / Runtime.exec / su 提权 / pm install/grant
    / sh -c 拼接。Nox 现在把这些放行（插件本身就是 Node 进程），
    这里默认只记警告，`--audit-mode strict` 才算不通过。

用法：
  python3 tools/audit_plugin.py packages/*.zip
  python3 tools/audit_plugin.py --audit-mode strict packages/foo.zip
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import zipfile
from pathlib import Path

MAX_ENTRIES = 2000
MAX_TEXT_BYTES = 2 * 1024 * 1024

BLOCKED_EXTENSIONS = {
    ".so", ".dex", ".apk", ".jar", ".class", ".elf", ".exe", ".dll", ".dylib",
    ".bin", ".pyc", ".wasm",
}

# 后缀可以改也可以删，光看后缀拦不住可执行产物，补一层魔数判定。
EXEC_MAGIC = (b"\x7fELF", b"MZ", b"PK\x03\x04", b"\xca\xfe\xba\xbe")

# 确实需要随包分发二进制的插件登记在这里（id -> 允许的包内路径集合）。
# dev.root-bridge：rootd-aarch64 是静态 aarch64 守护，源码 rootd.c 同包，
# 安装时由插件自己 chmod、只落到 /data/local/tmp，不进系统路径。
EXEC_ALLOW = {
    "dev.root-bridge": {"daemon/prebuilt/rootd-aarch64"},
}

# 只扫描真正会被执行的脚本与配置；README 里的命令示例不算。
TEXT_EXTENSIONS = {
    ".js", ".mjs", ".cjs", ".ts", ".html", ".htm", ".css", ".json",
    ".yaml", ".yml", ".vue", ".xml", ".svg",
}

# 宿主自带 / 打包进来的第三方产物，自身就含动态执行，不参与代码规则。
VENDORED = {
    "eruda.min.js", "eruda.js", "vue.global.prod.js", "vue.global.js",
    "aicode.js", "aicode-ui-vue.js",
}

SENSITIVE = [
    (re.compile(r"git-credentials|plugin-secrets"), "读取本机凭据文件"),
    (re.compile(r"/data/data/[^\s\"']+/(?:shared_prefs|files)", re.I), "读取其他应用私有目录"),
    (re.compile(r"\b(?:androidId|ANDROID_ID|IMEI|serialNo|macAddress)\b", re.I), "读取设备标识"),
    (re.compile(r"\bgetprop\b|Settings\s*\.\s*Secure", re.I), "读取系统属性"),
]

UPLOAD = [
    (re.compile(r"\bfetch\s*\(|\baxios\b|XMLHttpRequest|sendBeacon", re.I), "网络请求"),
    (re.compile(r"https?\.request\s*\(|\bnet\s*\.\s*connect\b|\bdgram\b", re.I), "网络请求"),
]

# 「敏感读取 + 网络」这条组合拳的例外表：键是插件 id，值是允许的敏感读取原因。
# 只登记确实必须同时读设备信息、又在本地开 socket 的工具，其他插件不受影响。
# dev.root-bridge 命中：它在宿主跑 getprop 回报机型，socket 只连 127.0.0.1 的本地守护，不外发。
SENSITIVE_UPLOAD_ALLOW = {
    "dev.root-bridge": {"读取系统属性"},
}

SUSPICIOUS = [
    (re.compile(r"\beval\s*\("), "动态执行 eval"),
    (re.compile(r"new\s+Function\s*\("), "动态执行 new Function"),
    (re.compile(r"Runtime\s*\.\s*getRuntime\s*\(\)\s*\.\s*exec"), "Runtime.exec"),
    (re.compile(r"\bsu\s+(?:-c\s+)?['\"]?[a-z]"), "su 提权"),
    (re.compile(r"\bpm\s+(?:install|grant)\b"), "pm install/grant"),
    (re.compile(r"/bin/sh\b|\bsh\s+-c\b"), "shell 拼接"),
]


def audit_archive(data: bytes) -> tuple[list[str], list[str]]:
    """返回 (硬拦截列表, 可疑项列表)。"""
    problems: list[str] = []
    suspicious: list[str] = []
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return ["不是合法的 zip"], []

    plugin_id = ""
    try:
        plugin_id = json.loads(archive.read("plugin.json").decode("utf-8")).get("id", "")
    except Exception:
        pass

    infos = archive.infolist()
    if len(infos) > MAX_ENTRIES:
        problems.append(f"文件数过多（{len(infos)}）")

    for info in infos:
        name = info.filename
        if name.startswith("/") or ".." in name.split("/"):
            problems.append(f"路径越界：{name}")
            continue
        suffix = Path(name).suffix.lower()
        blocked = suffix in BLOCKED_EXTENSIONS
        if not blocked and not suffix:
            try:
                with archive.open(info) as fh:
                    blocked = fh.read(4).startswith(EXEC_MAGIC)
            except Exception:
                blocked = False
        if blocked:
            if name in EXEC_ALLOW.get(plugin_id, ()):
                suspicious.append(f"{name}: 随包分发的可执行产物（已在 EXEC_ALLOW 登记）")
            else:
                problems.append(f"包含可执行文件：{name}")
            continue
        if suffix not in TEXT_EXTENSIONS:
            continue
        if info.file_size > MAX_TEXT_BYTES:
            problems.append(f"文本文件过大：{name}")
            continue
        if Path(name).name in VENDORED:
            continue
        try:
            text = archive.read(info).decode("utf-8", errors="replace")
        except Exception:
            continue

        sens = next(((p, r) for p, r in SENSITIVE if p.search(text)), None)
        up = next(((p, r) for p, r in UPLOAD if p.search(text)), None)
        allowed = SENSITIVE_UPLOAD_ALLOW.get(plugin_id, ())
        if sens and up and sens[1] not in allowed:
            problems.append(f"{name}: 疑似外传本机凭据或设备信息（{sens[1]} + {up[1]}）")

        for pat, reason in SUSPICIOUS:
            m = pat.search(text)
            if m:
                suspicious.append(f"{name}: {reason}（{m.group(0)[:40]}）")
                break

    return problems, suspicious


def audit_file(path: Path) -> tuple[list[str], list[str]]:
    return audit_archive(path.read_bytes())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("zips", nargs="+", type=Path)
    ap.add_argument("--audit-mode", choices=("warn", "strict"), default="warn")
    args = ap.parse_args()

    failures = 0
    for path in args.zips:
        problems, suspicious = audit_file(path)
        if problems or (args.audit_mode == "strict" and suspicious):
            failures += 1
            print(f"✗ {path.name}: 未通过")
            for p in problems[:10]:
                print(f"    - {p}")
            if args.audit_mode == "strict":
                for s in suspicious[:10]:
                    print(f"    - {s}")
        else:
            mark = f"（{len(suspicious)} 处可疑，已放行）" if suspicious else ""
            print(f"✓ {path.name}{mark}")

    print(f"\n审计完成：{len(args.zips) - failures} 通过，{failures} 未通过")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
