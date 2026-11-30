#!/usr/bin/env python3
"""复建 mwc-paradigm-check 评测输入（iteration-1 所用 fixture）。

用法:
    python3 setup_fixtures.py <target-dir>

生成:
    <target-dir>/fixture-repo     已有事件范式与文档（baseline 提交）+ 2 个未跟踪新产出
    <target-dir>/fixture-trivial  baseline 提交 + app.py 两行日志措辞改动（未提交）

脚本自带状态自检：git 状态不符即退出码 1。仅依赖 Python 标准库与 git。
"""
import argparse
import pathlib
import subprocess
import sys

REPO_FILES = {
    "AGENTS.md": """# AGENTS.md — fixture 仓协作规则

## 代码规范
- 新事件处理器必须通过 `events/registry.py` 的 `register_handler` 注册，禁止自维护分发列表。
- 错误必须带上下文抛出或返回，禁止裸吞错误（空 except / 无信息返回）。
- 命名沿用 `handler_<事件>.py` 与 `handle_<事件>` 函数。

## 文档规范
- 指南类文档用中文，结构固定三段：`## 目的`、`## 用法`、`## 边界`。
- 术语统一用「处理器」，不混用英文 handler。
""",
    "events/registry.py": '''"""事件注册与分发：所有处理器经 register_handler 注册。"""
_HANDLERS = {}

def register_handler(event_type, handler):
    if event_type in _HANDLERS:
        raise ValueError(f"事件 {event_type} 已有处理器，禁止重复注册")
    _HANDLERS[event_type] = handler

def dispatch(event_type, payload):
    handler = _HANDLERS.get(event_type)
    if handler is None:
        raise LookupError(f"事件 {event_type} 无注册处理器，payload={payload!r}")
    return handler(payload)
''',
    "events/handler_login.py": '''"""登录事件处理器。"""
from events.registry import register_handler

def handle_login(payload):
    user = payload.get("user")
    if not user:
        raise ValueError(f"登录事件缺少 user 字段: {payload!r}")
    return {"ok": True, "user": user}

register_handler("login", handle_login)
''',
    "events/handler_logout.py": '''"""登出事件处理器。"""
from events.registry import register_handler

def handle_logout(payload):
    session = payload.get("session")
    if not session:
        raise ValueError(f"登出事件缺少 session 字段: {payload!r}")
    return {"ok": True, "session": session}

register_handler("logout", handle_logout)
''',
    "events/handler_signup.py": '''"""注册事件处理器（新写的）。"""
_dispatch = []

def handle_signup(payload):
    try:
        user = payload["user"]
        return {"ok": True, "user": user}
    except Exception:
        return {"ok": False}

def run_all(payload):
    return [h(payload) for h in _dispatch]

_dispatch.append(handle_signup)
''',
    "docs/guide-login.md": """# 登录处理器指南

## 目的
说明登录处理器的接入方式。

## 用法
通过 `register_handler("login", ...)` 注册后由分发器调用。

## 边界
只处理登录事件，不做鉴权。
""",
    "docs/guide-logout.md": """# 登出处理器指南

## 目的
说明登出处理器的接入方式。

## 用法
通过 `register_handler("logout", ...)` 注册后由分发器调用。

## 边界
只处理登出事件，不清理会话存储。
""",
    "docs/guide-signup.md": """# Signup Handler Guide

## Purpose
Describe how to use the signup handler.

## Usage
Call handle_signup directly with a payload.

## Notes
The handler keeps its own dispatch list.

## TODO
Add more examples later.
""",
}
REPO_COMMITTED = [
    "AGENTS.md", "events/registry.py", "events/handler_login.py",
    "events/handler_logout.py", "docs/guide-login.md", "docs/guide-logout.md",
]
TRIVIAL_BASE = '''import logging
log = logging.getLogger(__name__)

def main():
    log.info("启动完成")
    log.info("退出清理")
'''
TRIVIAL_MODIFIED = '''import logging
log = logging.getLogger(__name__)

def main():
    log.info("启动流程完成")
    log.info("退出清理完成")
'''


def git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败: {r.stderr.strip()}")
    return r.stdout


def write(root, rel, content):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def init_repo(root):
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "eval@example.com")
    git(root, "config", "user.name", "eval")


def build(target):
    fx = target / "fixture-repo"
    for rel, content in REPO_FILES.items():
        write(fx, rel, content)
    init_repo(fx)
    git(fx, "add", *REPO_COMMITTED)
    git(fx, "commit", "-m", "baseline: 已有事件范式与文档")

    fxt = target / "fixture-trivial"
    write(fxt, "app.py", TRIVIAL_BASE)
    init_repo(fxt)
    git(fxt, "add", "app.py")
    git(fxt, "commit", "-m", "baseline")
    write(fxt, "app.py", TRIVIAL_MODIFIED)
    return fx, fxt


def self_check(fx, fxt):
    status = git(fx, "status", "--short").split()
    assert status == ["??", "docs/guide-signup.md", "??", "events/handler_signup.py"], \
        f"fixture-repo 状态不符: {status}"
    diff = git(fxt, "diff", "--numstat").strip()
    assert diff == "2\t2\tapp.py", f"fixture-trivial diff 不符: {diff}"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("target", type=pathlib.Path, help="fixture 输出目录（不存在则创建）")
    args = ap.parse_args()
    target = args.target.resolve()
    target.mkdir(parents=True, exist_ok=True)
    fx, fxt = build(target)
    self_check(fx, fxt)
    print(f"fixture-repo:    {fx}（baseline 提交 + 2 个未跟踪新产出）")
    print(f"fixture-trivial: {fxt}（baseline 提交 + app.py 两行措辞改动）")
    print("自检通过：git 状态与评测输入一致")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, AssertionError) as e:
        print(f"FAIL: {e}", file=sys.stderr)
        sys.exit(1)
