#!/usr/bin/env python3
"""把 app/ 后端代码、web/admin.html 和 build/ 模板合并成单文件 ocs_ai_bank.py。

用法：python build_single.py
产物：同目录 ocs_ai_bank.py（可直接 python ocs_ai_bank.py 运行）

改了 app/ 或 web/admin.html 后重新执行一次即可，不要手改单文件。
"""

from __future__ import annotations

import re
from pathlib import Path

BASE = Path(__file__).resolve().parent
BUILD = BASE / "build"
OUTPUT = BASE / "ocs_ai_bank.py"

SOURCES = [
    "app/config.py",
    "app/text.py",
    "app/db.py",
    "app/matcher.py",
    "app/ai.py",
    "app/service.py",
    "app/ocs.py",
    "app/importer.py",
    "app/main.py",
]

_DOCSTRING_RE = re.compile(r'\A\s*"""(?:.*?)"""\s*\r?\n', re.S)


def strip_docstring(text: str) -> str:
    match = _DOCSTRING_RE.match(text)
    if match:
        return text[match.end() :]
    return text


def strip_imports(text: str) -> str:
    """删掉全部 import 语句（多行括号写法也处理），统一由文件头导入。"""
    lines = text.splitlines()
    output: list[str] = []
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped.startswith(("import ", "from ")):
            statement = lines[index]
            while statement.count("(") > statement.count(")") and index + 1 < len(lines):
                index += 1
                statement += "\n" + lines[index]
            index += 1
            continue
        output.append(lines[index])
        index += 1
    return "\n".join(output)


def load_body(relative_path: str) -> str:
    text = (BASE / relative_path).read_text(encoding="utf-8")
    text = strip_docstring(text)
    text = strip_imports(text)
    return text.strip("\n")


def embed_admin_html() -> str:
    html = (BASE / "web" / "admin.html").read_text(encoding="utf-8")
    if '"""' in html:
        raise SystemExit("admin.html 里出现了三引号，无法内嵌，请先处理")
    if html.rstrip().endswith("\\"):
        raise SystemExit("admin.html 以反斜杠结尾，无法放入 raw 字符串")
    return 'ADMIN_HTML_FALLBACK = r"""' + html + '"""'


def main() -> None:
    header = (BUILD / "header.txt").read_text(encoding="utf-8")
    cli = (BUILD / "cli.txt").read_text(encoding="utf-8")

    bodies: list[str] = []
    for relative_path in SOURCES:
        body = load_body(relative_path)
        title = "# " + "-" * 74 + "\n# " + relative_path + "\n# " + "-" * 74 + "\n\n"
        bodies.append(title + body)

    merged = header + "\n\n" + "\n\n\n".join(bodies) + "\n\n" + cli

    replacements = [
        ("ROOT = Path(__file__).resolve().parent.parent", "ROOT = BASE"),
        ('WEB_DIR = Path(__file__).resolve().parent.parent / "web"', 'WEB_DIR = BASE / "web"'),
        ('ADMIN_HTML_FALLBACK = ""', embed_admin_html()),
    ]
    for old, new in replacements:
        if old not in merged:
            raise SystemExit(f"找不到需要替换的代码片段：{old}")
        merged = merged.replace(old, new, 1)

    leftovers = [line for line in merged.splitlines() if line.strip().startswith("from .")]
    if leftovers:
        raise SystemExit("仍有相对导入未处理：\n" + "\n".join(leftovers))

    OUTPUT.write_text(merged, encoding="utf-8")
    print(f"已生成 {OUTPUT.name}（{len(merged.encode('utf-8')) / 1024:.1f} KB）")


if __name__ == "__main__":
    main()
