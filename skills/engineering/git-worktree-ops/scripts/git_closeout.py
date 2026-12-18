#!/usr/bin/env python3
"""git-closeout：盘点仓库收尾状态（census），安全快进本地基线（sync），把一个分支走完 PR 收口（ship），批量清理已合并对象（clean）。

census 只读（--fetch 时只更新远端跟踪引用）。sync 快进本地基线：干净则 ff，未提交改动经覆盖证明
才 stash 快进，其余情况停下。ship 依次推送、开或复用 PR、等 CI、合并、快进本地基线、清理 worktree
与分支；每一步回读真实状态，条件不满足就停下并说明原因。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

SHA_RE = re.compile(r"[0-9a-f]{40}")
MERGEABLE_STATES = {"CLEAN", "HAS_HOOKS", "UNSTABLE"}


class Stop(Exception):
    """收口条件不满足：带原因停下，不执行后续步骤。"""


def run(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(args, cwd=cwd, text=True, capture_output=True)
    except FileNotFoundError:
        raise Stop(f"找不到命令 {args[0]}") from None
    if check and proc.returncode != 0:
        raise Stop(f"`{' '.join(args)}` 失败：{(proc.stderr or proc.stdout).strip()}")
    return proc


def git(cwd: Path, *args: str, check: bool = True) -> str:
    return run(["git", *args], cwd, check).stdout.strip()


def sha_of(cwd: Path, rev: str) -> str:
    out = git(cwd, "rev-parse", "--verify", f"{rev}^{{commit}}")
    if not SHA_RE.fullmatch(out):
        raise Stop(f"`{rev}` 解析出的不是提交 SHA：{out!r}")
    return out


def gh_cmd(cwd: Path, *args: str) -> list[str]:
    """origin 在 GitHub 上时用 -R 钉住它，不让 gh 按其他 remote 或 set-default 推断目标仓。"""
    url = git(cwd, "remote", "get-url", "origin", check=False)
    m = re.match(r"(?:https://(?:[^@/]+@)?|ssh://git@|git@)github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return ["gh", *args, *(["-R", m.group(1)] if m else [])]


def gh_json(cwd: Path, *args: str) -> Any:
    """读失败（鉴权、网络、命令不存在）和输出损坏都 Stop，不当成「没有记录」。"""
    proc = run(gh_cmd(cwd, *args), cwd)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise Stop(f"`gh {' '.join(args)}` 输出不是 JSON：{proc.stdout[:200]!r}") from None


def list_prs(cwd: Path, branch: str, base: str, state: str, fields: str) -> list[dict]:
    """同仓、从 branch 指向 base 的 PR（新的在前）；fork 同名分支和指向其他基线的 PR 不算。"""
    prs = gh_json(cwd, "pr", "list", "--head", branch, "--base", base, "--state", state,
                  "--json", f"{fields},baseRefName,isCrossRepository")
    return [pr for pr in prs if pr["baseRefName"] == base and not pr["isCrossRepository"]]


def default_base(repo: Path) -> str:
    ref = git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", check=False)
    return ref.removeprefix("refs/remotes/origin/") if ref.startswith("refs/remotes/origin/") else "main"


def fetch_base(repo: Path, base: str) -> str:
    ref = f"refs/remotes/origin/{base}"
    git(repo, "check-ref-format", f"refs/heads/{base}")
    git(repo, "fetch", "-q", "origin", f"refs/heads/{base}:{ref}")
    return git(repo, "show-ref", "--verify", "--hash", ref)


def remote_default(repo: Path) -> str | None:
    """远端 HEAD 当前指向的分支（本地 origin/HEAD 可能缺失或过期）；读不到返回 None。"""
    out = git(repo, "ls-remote", "--symref", "origin", "HEAD", check=False)
    m = re.match(r"ref: refs/heads/(\S+)\tHEAD", out)
    return m.group(1) if m else None


def long_lived(repo: Path, base: str, remote: bool = False) -> set[str]:
    """不能当功能分支推送、也不能被清理的分支；remote=True 时另问远端当前的默认分支。"""
    names = {base, default_base(repo), "main", "master"}
    if remote and (name := remote_default(repo)):
        names.add(name)
    return names


def worktrees(repo: Path) -> list[dict]:
    """`git worktree list --porcelain` 的条目；第一条是主工作区。"""
    items, cur = [], {}
    for line in git(repo, "worktree", "list", "--porcelain").splitlines() + [""]:
        if not line:
            if cur:
                items.append(cur)
            cur = {}
            continue
        key, _, value = line.partition(" ")
        cur[key] = value or True
    for item in items:
        item["path"] = Path(item["worktree"])
        ref = item.get("branch")
        item["branch"] = ref.removeprefix("refs/heads/") if isinstance(ref, str) else None
    return items


def dirty_count(path: Path) -> int:
    return len(git(path, "status", "--porcelain", "--ignore-submodules=none", "-unormal").splitlines())


def merged_into(repo: Path, rev: str, base: str, branch: str | None, use_gh: bool, tip: str) -> bool:
    """rev 是否已进入基线：祖先关系直接判定；squash 合并只能靠指向同一基线的 PR 记录（需要 gh）。
    先按本地分支名查；查不到再按 head SHA 在近期已合并 PR 里兜底匹配，覆盖改名推送
    （本地 feat/x 推成 bot/x）时按名字永远查不到 PR 的情况。"""
    if run(["git", "merge-base", "--is-ancestor", rev, tip], repo, check=False).returncode == 0:
        return True
    if not use_gh:
        return False
    try:
        if branch and any(pr["headRefOid"] == rev
                          for pr in list_prs(repo, branch, base, "merged", "headRefOid")):
            return True
        # ponytail: 兜底只扫最近 200 条已合并 PR，更早的改名推送 squash 合并仍会漏判；
        # 需要全覆盖时改用 gh api 分页拉取。
        prs = gh_json(repo, "pr", "list", "--base", base, "--state", "merged", "--limit", "200",
                      "--json", "headRefOid,baseRefName,isCrossRepository")
    except Stop:
        return False  # gh 读不到时按未合并报，宁可漏报可清理
    return any(pr["headRefOid"] == rev and pr["baseRefName"] == base and not pr["isCrossRepository"]
               for pr in prs)


# ---------- census ----------

def repos_under(root: Path) -> list[Path]:
    """根目录下（含根目录自身）的主仓：`.git` 是目录才算，是文件的是 linked worktree，由其主仓的
    census 覆盖，不单列；找到主仓不再往其内部下探，目录不可读跳过，符号链接不跟随（防环）。

    深度上限：根目录自身算第 0 层，向下探到第 4 层为止——主仓通常在代码根下一两层，4 层封顶避免整盘扫描。
    """
    found: list[Path] = []

    def walk(dir_: Path, depth: int) -> None:
        try:
            with os.scandir(dir_) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        if (dir_ / ".git").is_dir():
            found.append(dir_)
            return
        if depth >= 4:
            return
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                walk(Path(entry.path), depth + 1)

    walk(root, 0)
    return found


def census_repo(repo: Path, fetch: bool, use_gh: bool) -> dict:
    repo = Path(git(repo, "rev-parse", "--show-toplevel"))
    fetch_error = None
    if fetch:
        proc = run(["git", "fetch", "--prune", "-q", "origin"], repo, check=False)
        fetch_error = proc.stderr.strip() or "fetch 失败" if proc.returncode else None
    base = default_base(repo)
    base_ref = f"refs/remotes/origin/{base}"
    # 普通 fetch 可能受 remote.origin.fetch 限制，不能用其成功证明基线刚刚刷新。
    tip = git(repo, "show-ref", "--verify", "--hash", base_ref, check=False)
    if fetch and not fetch_error:
        try:
            tip = fetch_base(repo, base)
        except Stop as exc:
            fetch_error = str(exc)
            tip = ""
    has_base = bool(SHA_RE.fullmatch(tip))
    rows, seen, keep = [], set(), long_lived(repo, base, remote=fetch)
    for i, wt in enumerate(worktrees(repo)):
        branch, path = wt["branch"], wt["path"]
        seen.add(branch)
        row = {"kind": "main" if i == 0 else "worktree", "path": str(path), "branch": branch}
        if "prunable" in wt or not path.is_dir():
            row["state"] = "登记失效（prunable），确认目录后再 git worktree prune"
            rows.append(row)
            continue
        row["head"] = wt.get("HEAD", "")
        row["dirty"] = dirty_count(path)
        if not has_base:
            row["state"] = f"找不到 {base_ref}，无法比较"
        elif branch == base:
            ahead = int(git(path, "rev-list", "--count", f"{tip}..{row['head']}"))
            behind = int(git(path, "rev-list", "--count", f"{row['head']}..{tip}"))
            row.update(ahead=ahead, behind=behind)
            if ahead:
                row["state"] = f"基线有 {ahead} 个未推送提交"
            elif behind:
                row["state"] = f"落后 {behind}，" + ("可快进" if not row["dirty"] else "有未提交改动，先处理再快进")
            else:
                row["state"] = "与远端一致"
        else:
            head = wt.get("HEAD", "")
            ahead = int(git(path, "rev-list", "--count", f"{tip}..{head}"))
            row["ahead"] = ahead
            if row["dirty"]:
                row["state"] = "有未提交改动，进行中"
            elif branch in keep:
                row["state"] = f"长期分支，{ahead} 个提交不在 {base_ref}，不清理"
            elif ahead == 0:
                row["state"] = "没有独有提交且干净，删除不丢内容"
            elif merged_into(repo, head, base, branch, use_gh, tip):
                row["state"] = "已合并且干净，可清理"
            else:
                row["state"] = f"{ahead} 个提交未合并，进行中"
        if row["dirty"] and "未提交" not in row["state"]:
            row["state"] += f"；另有 {row['dirty']} 个未提交改动"
        rows.append(row)
    if has_base:
        for branch in git(repo, "for-each-ref", "--format=%(refname:strip=2)", "refs/heads").splitlines():
            if branch in seen or branch in keep:
                continue
            head = git(repo, "show-ref", "--verify", "--hash", f"refs/heads/{branch}")
            merged = merged_into(repo, head, base, branch, use_gh, tip)
            rows.append({"kind": "branch", "path": "", "branch": branch, "head": head,
                         "state": "已合并，可删除" if merged else "未合并"})
    return {"repo": str(repo), "base": base, "base_tip": tip, "fetch_error": fetch_error, "items": rows}


def print_census(reports: list[dict]) -> None:
    for rep in reports:
        print(f"## {rep['repo']}（基线 {rep['base']}）")
        if rep["fetch_error"]:
            print(f"- fetch 失败，以下按本地已有的远端引用判读：{rep['fetch_error']}")
        for row in rep["items"]:
            where = f"  {row['path']}" if row["kind"] == "worktree" else ""
            print(f"- [{row['kind']}] {row['branch'] or '(detached)'}：{row['state']}{where}")


# ---------- sync ----------

def stash_overlay_proof(main_wt: Path, remote: str) -> bool:
    """基线工作区未提交改动正好等于 origin/<base> 相对 HEAD 的内容时返回真。

    两项都成立才允许 stash 快进：HEAD 是 origin/<base> 的祖先；`git diff --binary HEAD`
    导出的补丁能在 read-tree origin/<base> 的临时索引上反向应用。
    """
    if run(["git", "merge-base", "--is-ancestor", "HEAD", remote], main_wt,
           check=False).returncode:
        return False
    # 补丁不能用 git() 的 strip：末尾换行是补丁语法的一部分
    patch = run(["git", "diff", "--binary", "HEAD", "--"], main_wt).stdout
    if not patch.strip():
        return False
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if subprocess.run(["git", "read-tree", remote], cwd=main_wt, env=env,
                          capture_output=True, text=True).returncode:
            return False
        proc = subprocess.run(["git", "apply", "--cached", "--reverse", "--check"],
                              cwd=main_wt, env=env, input=patch, capture_output=True, text=True)
        return proc.returncode == 0



def sync_base(repo: Path, base: str | None, *, allow_overlay: bool = True, tip: str | None = None) -> dict:
    top = Path(git(repo, "rev-parse", "--show-toplevel"))
    base = base or remote_default(top) or default_base(top)
    remote = tip or fetch_base(top, base)
    holder = next((wt for wt in worktrees(top) if wt["branch"] == base), None)
    result = {"repo": str(top), "base": base, "remote": remote}
    if holder is None:
        proc = run(["git", "fetch", "-q", "--no-tags", ".", f"{remote}:refs/heads/{base}"], top, check=False)
        if proc.returncode:
            raise Stop(f"本地 {base} 未更新：{proc.stderr.strip()}")
        result["action"] = f"本地 {base} 已更新到 {remote[:12]}（无 checkout）"
        return result
    path = holder["path"]
    head = sha_of(path, "HEAD")
    behind = int(git(path, "rev-list", "--count", f"{head}..{remote}"))
    ahead = int(git(path, "rev-list", "--count", f"{remote}..{head}"))
    if ahead:
        raise Stop(f"{path} 的 {base} 有 {ahead} 个未推送提交，先处理，不快进")
    if not behind:
        result["action"] = f"{base} 已与远端一致（{head[:12]}）"
        return result
    if not dirty_count(path):
        proc = run(["git", "merge", "--ff-only", "--no-overwrite-ignore", "-q", remote], path, check=False)
        if proc.returncode:
            raise Stop(f"{base} 无法快进：{proc.stderr.strip()}")
        result["action"] = f"{path} 的 {base} 已快进 {behind} 个提交到 {remote[:12]}"
        return result
    if not allow_overlay:
        raise Stop(f"{path} 有未提交改动，自动收尾不执行 stash；落后 {behind} 个提交")
    if not stash_overlay_proof(path, remote):
        raise Stop(f"{path} 有未提交改动且不是刚合入远端内容的覆盖，先保全再同步；落后 {behind} 个提交")
    git(path, "stash", "push", "-q", "-m", "git-closeout sync overlay")
    proc = run(["git", "merge", "--ff-only", "--no-overwrite-ignore", "-q", remote], path, check=False)
    if proc.returncode:
        pop = run(["git", "stash", "pop", "-q"], path, check=False)
        restored = "未提交改动已还原" if pop.returncode == 0 else "改动仍在 stash 中，需手动 stash pop"
        raise Stop(f"{base} 无法快进：{proc.stderr.strip()}（{restored}）")
    git(path, "stash", "drop", "-q")
    result["action"] = (f"{path} 的 {base} 已快进 {behind} 个提交到 {remote[:12]}；"
                        "未提交改动经覆盖证明后随快进消除")
    return result


# ---------- ship ----------

def wait_checks(repo: Path, number: int, timeout: int, no_ci_grace: int, interval: int) -> str:
    """轮询 `gh pr checks` 直到全部结束。返回 "pass"，或 "none"（从开始到宽限期满一直明确报告没有检查）；
    失败、输出读不懂、退出码与状态矛盾或超时则 Stop。见过的检查（按名字）又不见了，按未结束继续等。"""
    started, seen = time.monotonic(), set()
    while True:
        proc = run(gh_cmd(repo, "pr", "checks", str(number)), repo, check=False)
        text = (proc.stdout + proc.stderr).strip()
        rows = [line.split("\t") for line in proc.stdout.splitlines() if line.strip()]
        if any(len(row) < 3 for row in rows):
            raise Stop(f"读不懂 PR #{number} 的检查输出：\n{text}")
        statuses, names = [row[1] for row in rows], {row[0] for row in rows}
        vanished, seen = seen - names, seen | names
        elapsed = time.monotonic() - started
        if not statuses:
            if "no checks reported" not in text:
                raise Stop(f"读取 PR #{number} 的检查失败：{text}")
            if not seen and elapsed >= no_ci_grace:
                return "none"
        elif any(s in ("fail", "cancel") for s in statuses):
            raise Stop(f"PR #{number} 的 CI 失败：\n{proc.stdout.strip()}")
        elif all(s in ("pass", "skipping") for s in statuses) and not vanished:
            if proc.returncode != 0:
                raise Stop(f"PR #{number} 的检查全部通过但 gh 退出码是 {proc.returncode}：\n{text}")
            return "pass"
        if elapsed >= timeout:
            raise Stop(f"PR #{number} 的 CI 等待超过 {timeout}s 仍未结束：\n{text}")
        time.sleep(interval)


def wait_mergeable(repo: Path, number: int, base: str, head: str, tries: int = 10, interval: int = 3) -> dict:
    # ponytail: `gh pr merge` 只能用 --match-head-commit 锁 head、锁不住 base；这里回读到发出合并之间
    # 若被改投，靠合并后的 baseRefName 回读兜底（发现即停，不更新基线不清理）。gh 支持锁 base 时改用它。
    info: dict = {}
    for _ in range(tries):
        info = gh_json(repo, "pr", "view", str(number), "--json",
                       "state,isDraft,mergeStateStatus,baseRefName,headRefOid")
        if (info["state"], info["baseRefName"], info["headRefOid"]) != ("OPEN", base, head):
            raise Stop(f"PR #{number} 在等待期间变了（{info['state']}，基线 {info['baseRefName']}，"
                       f"head {str(info['headRefOid'])[:12]}），不合并")
        if info["isDraft"]:
            raise Stop(f"PR #{number} 是草稿，不合并")
        if info["mergeStateStatus"] != "UNKNOWN":
            break
        time.sleep(interval)
    state = info["mergeStateStatus"]
    if state not in MERGEABLE_STATES:
        hint = {"BLOCKED": "分支保护要求未满足（如需要审批）", "BEHIND": "基线有新提交，先更新分支再收口",
                "DIRTY": "与基线冲突"}.get(state, "GitHub 不允许合并")
        raise Stop(f"PR #{number} 当前不可合并：{state}，{hint}")
    return info


def workspace_current(main_wt: Path, base: str) -> bool:
    """核对实际使用的主目录，而非只看本地分支引用。"""
    return (git(main_wt, "branch", "--show-current") == base
            and sha_of(main_wt, "HEAD") == git(main_wt, "show-ref", "--verify", "--hash", f"refs/remotes/origin/{base}", check=False)
            and not git(main_wt, "status", "--porcelain", "--ignore-submodules=none", "-uall"))


def finish_base(main_wt: Path, base: str, task: str | None, head: str | None, tip: str) -> tuple[str, bool]:
    if fetch_base(main_wt, base) != tip:
        raise Stop("基线在盘点后已变化，保留任务对象，请重新盘点")
    try:
        note = sync_base(main_wt, base, allow_overlay=False, tip=tip)["action"]
        if task and git(main_wt, "branch", "--show-current") == task:
            if not head or sha_of(main_wt, "HEAD") != head or dirty_count(main_wt):
                return note + "；主目录任务已变化，未切换", False
            if any(w["branch"] == base for w in worktrees(main_wt)):
                return note + f"；{base} 在其他目录检出，未切换", False
            git(main_wt, "checkout", "--no-overwrite-ignore", "--no-recurse-submodules", "-q", base)
            note += f"；主目录已从 {task} 切回 {base}"
        current = workspace_current(main_wt, base)
        if not current:
            note += "；主目录未就绪（其他分支、未同步或有改动）"
        return note, current
    except Stop as exc:
        return f"主目录未就绪：{exc}", False


def delete_branch(main_wt: Path, branch: str, head: str) -> list[str]:
    """按 OID 条件删本地分支、按 force-with-lease 删远端分支；任何一处已推进或仍被检出就保留并说明。"""
    notes = []
    if any(w["branch"] == branch for w in worktrees(main_wt)):
        notes.append(f"本地分支 {branch} 仍被其他工作区检出，未删除")
    elif run(["git", "update-ref", "-d", f"refs/heads/{branch}", head], main_wt, check=False).returncode == 0:
        run(["git", "config", "--remove-section", f"branch.{branch}"], main_wt, check=False)
        notes.append(f"已删除本地分支 {branch}")
    else:
        notes.append(f"本地分支 {branch} 已不在 {head[:12]}，未删除")
    query = run(["git", "ls-remote", "origin", f"refs/heads/{branch}"], main_wt, check=False)
    if query.returncode:
        return [*notes, f"远端分支 {branch} 无法核验，未删除"]
    remote = query.stdout.strip().split("\t")[0]
    if remote and remote != head:
        notes.append(f"远端分支 {branch} 已推进到 {remote[:12]}，未删除")
    elif remote:
        proc = run(["git", "push", "-q", f"--force-with-lease=refs/heads/{branch}:{head}",
                    "origin", f":refs/heads/{branch}"], main_wt, check=False)
        notes.append(f"已删除远端分支 {branch}" if proc.returncode == 0 else f"远端分支未删除：{proc.stderr.strip()}")
    return notes


def check_clean_tree(path: Path) -> None:
    if any(line[:1] == "S" or line[:1].islower() for line in git(path, "ls-files", "-v", "-z").split("\0")):
        raise Stop(f"{path} 存在跳过检查的文件")
    if git(path, "status", "--porcelain", "-uall", "--ignored=matching", "--ignore-submodules=none"):
        raise Stop(f"{path} 有改动、未跟踪或忽略文件")


def check_origin(sub: Path, removal_roots: tuple[Path, Path]) -> None:
    """随工作树一起被删除的本地 origin 不能作为备份。"""
    url = git(sub, "remote", "get-url", "origin")
    if url.startswith("file://"):
        try:
            parsed = urlsplit(url)
            url = unquote(parsed.path, errors="strict")
        except ValueError as exc:
            raise Stop("子模块 file 远端格式错误") from exc
        if parsed.netloc not in ("", "localhost") or parsed.query or parsed.fragment or not url.startswith("/") or "\0" in url:
            raise Stop("无法核对子模块 file 远端")
    elif url.startswith(("https://", "http://", "ssh://", "git://")) or re.match(r"^[\w.-]+@[\w.-]+:[^:]", url):
        return
    origin = (sub / url).resolve(strict=True)
    store = Path(git(origin, "rev-parse", "--absolute-git-dir")).resolve(strict=True)
    objects = Path(git(origin, "rev-parse", "--path-format=absolute", "--git-path", "objects")).resolve(strict=True)
    if (objects / "info/alternates").exists() or any(
            p.is_relative_to(root) for p in (origin, store, objects) for root in removal_roots):
        raise Stop("子模块本地 origin 不是独立备份")
    pending = [objects]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise Stop("子模块本地 origin 对象库包含符号链接，不能证明独立")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))


def check_modules(path: Path, allowed: bool, removal_roots: tuple[Path, Path]) -> bool:
    """只接受标准布局的已检出子仓。不能从父仓干净推断子仓没有独有历史。"""
    modules = Path(git(path, "rev-parse", "--absolute-git-dir")) / "modules"
    checked = set()
    for entry in git(path, "ls-files", "--stage", "-z").split("\0"):
        if not entry.startswith("160000 "):
            continue
        meta, name = entry.split("\t", 1)
        sub = path / name
        if not (sub / ".git").exists():
            if sub.exists() and (not sub.is_dir() or any(sub.iterdir())):
                raise Stop(f"子模块 {sub} 不是空目录且缺少仓库")
            continue
        if not allowed:
            raise Stop("已检出子模块；专项授权后使用 --allow-submodules")
        store = Path(git(sub, "rev-parse", "--absolute-git-dir"))
        if (sub.resolve() != sub or store not in (modules / name, sub / ".git") or store.resolve() != store
                or git(sub, "rev-parse", "--show-toplevel") != str(sub)
                or sha_of(sub, "HEAD") != meta.split()[1]):
            raise Stop(f"子模块 {sub} 布局或版本不符")
        if (store / "worktrees").exists() or (store / "index.lock").exists():
            raise Stop(f"子模块 {sub} 有关联工作树或锁")
        check_clean_tree(sub)
        # 仅刷新并修剪 origin 分支跟踪引用，禁用递归与 tag 修剪，避免预览期删除本地标签或提前触碰嵌套子模块；
        # 再以实时 ls-remote 与本地 refs/remotes/origin 交集为已推送证据，用 --all --reflog 兜住全部本地引用与 reflog。
        check_origin(sub, removal_roots)
        try:
            git(
                sub,
                "-c", "fetch.recurseSubmodules=false",
                "-c", "fetch.pruneTags=false",
                "-c", "remote.origin.pruneTags=false",
                "fetch", "--prune", "--no-tags", "--no-recurse-submodules", "--refmap=", "-q",
                "origin", "+refs/heads/*:refs/remotes/origin/*",
            )
        except Stop as exc:
            raise Stop(f"子模块 {sub} 刷新远端失败：{exc}") from exc
        try:
            remote = git(sub, "ls-remote", "--heads", "origin")
        except Stop as exc:
            raise Stop(f"子模块 {sub} 查询远端失败：{exc}") from exc
        tips = {line.split("\t")[0] for line in remote.splitlines()}
        local = set(git(sub, "for-each-ref", "--format=%(objectname)", "refs/remotes/origin").split())
        published = tips & local
        if not published or git(sub, "rev-list", "-1", "HEAD", "--all", "--reflog", "--not", *published):
            raise Stop(f"子模块 {sub} 有未保全提交或无法证明已推送")
        check_modules(sub, allowed, removal_roots)
        checked.add(store)
    if modules.exists():
        stores = {p.parent for p in modules.rglob("HEAD") if (p.parent / "objects").is_dir()}
        if not checked or any(not any(p == root or p.is_relative_to(root / "modules") for root in checked)
                              for p in stores):
            raise Stop(f"{path} 存在未核对的子模块存储")
    return bool(checked)


def verify_worktree(main_wt: Path, top: Path, branch: str | None, head: str) -> None:
    if top == main_wt or top.resolve() != top:
        raise Stop("主工作区或路径发生变化")
    wt = next((w for w in worktrees(main_wt) if w["path"] == top), None)
    if wt is None or wt["branch"] != branch or wt.get("HEAD") != head:
        raise Stop(f"已不在 {branch or 'detached'}@{head[:12]}")
    if "locked" in wt or "prunable" in wt:
        raise Stop("已锁定或登记失效")
    pids = occupying_pids(top)
    if pids is None or set(pids) - {os.getpid()}:
        raise Stop(f"进程占用或无法检查：{pids}")
    if Path(git(top, "rev-parse", "--show-toplevel")) != top:
        raise Stop("工作区登记与实际目录不一致")


def removal_options(main_wt: Path, top: Path, branch: str | None, head: str,
                    allow_submodules: bool) -> list[str]:
    verify_worktree(main_wt, top, branch, head)
    admin = Path(git(top, "rev-parse", "--absolute-git-dir")).resolve()
    modules = check_modules(top, allow_submodules, (top, admin))
    if modules:
        # 远端取证可能耗时，不能拿取证前的工作区身份与占用快照强制移除。
        verify_worktree(main_wt, top, branch, head)
    check_clean_tree(top)
    # 仅在事先明确授权且逐个证明子仓安全时选择 Git 的单次专用移除；失败绝不升级重试。
    return ["--force"] if modules else []


def cleanup(main_wt: Path, top: Path, branch: str | None, head: str,
            allow_submodules: bool, *, apply: bool = True) -> list[str]:
    options = removal_options(main_wt, top, branch, head, allow_submodules)
    if not apply:
        notes = [f"将删除 worktree {top}" + ("（含子模块）" if options else "")]
        if branch:
            notes.append(f"将删除本地与远端分支 {branch}（仍停在已合并 head 时）")
        return notes
    git(main_wt, "worktree", "remove", *options, str(top))
    if top.exists() or any(w["path"] == top for w in worktrees(main_wt)):
        raise Stop("删除后目录或登记仍存在")
    notes = [f"已删除 worktree {top}"]
    if branch:
        notes.extend(delete_branch(main_wt, branch, head))
    return notes


def read_pr(repo: Path, branch: str, base: str, head: str, tries: int = 10, interval: int = 2) -> dict | None:
    """回读本分支指向 base 的同仓 PR：优先打开的，其次以这个 head 合并的；打开的 PR 刚推送时可能还没
    同步到新 head，短暂重试。关闭的、合并了别的提交的旧 PR 不复用。"""
    pr = None
    for _ in range(tries):
        prs = list_prs(repo, branch, base, "all", "number,url,state,headRefOid")
        pr = (next((p for p in prs if p["state"] == "OPEN"), None)
              or next((p for p in prs if p["state"] == "MERGED" and p["headRefOid"] == head), None))
        if pr is None or pr["state"] != "OPEN" or pr["headRefOid"] == head:
            return pr
        time.sleep(interval)
    return pr


def ship(args: argparse.Namespace) -> dict:
    top = Path(git(Path(args.repo), "rev-parse", "--show-toplevel"))
    main_wt = worktrees(top)[0]["path"]
    base = args.base or remote_default(top) or default_base(top)
    branch = git(top, "branch", "--show-current")
    if not branch or branch in long_lived(top, base, remote=True):
        raise Stop(f"当前不在功能分支上（当前：{branch or 'detached HEAD'}，基线：{base}）；"
                   "基线、默认分支与 main/master 不走收口")
    if dirty_count(top):
        raise Stop("工作区有未提交改动，先提交或保全再收口")
    tip = fetch_base(top, base)
    commits = git(top, "log", "--reverse", "--format=%s", f"{tip}..HEAD").splitlines()
    if not commits:
        raise Stop(f"{branch} 相对 origin/{base} 没有新提交")
    head = sha_of(top, "HEAD")
    result = {"repo": str(top), "branch": branch, "base": base, "head": head}

    git(top, "push", "-q", "-u", "origin", branch)
    remote = git(top, "ls-remote", "origin", f"refs/heads/{branch}").split("\t")[0]
    if remote != head:
        raise Stop(f"推送后远端 {branch} 是 {remote[:12]}，不是本地 {head[:12]}")

    pr = read_pr(top, branch, base, head)
    if pr is None:
        title = args.title or (commits[0] if len(commits) == 1 else None)
        if not title:
            raise Stop(f"{branch} 有 {len(commits)} 个提交，用 --title 指定 PR 标题")
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
            fh.write(Path(args.body_file).read_text() if args.body_file else
                     "## 提交\n\n" + "\n".join(f"- {c}" for c in commits) + "\n")
        run(gh_cmd(top, "pr", "create", "--base", base, "--head", branch, "--title", title, "--body-file", fh.name), top)
        Path(fh.name).unlink()
        pr = read_pr(top, branch, base, head)
    if pr is None or pr["headRefOid"] != head:
        raise Stop(f"PR 回读失败或 head 不是 {head[:12]}：{pr}")
    result.update(pr=pr["number"], url=pr["url"])

    if pr["state"] != "MERGED":
        result["ci"] = wait_checks(top, pr["number"], args.timeout, args.no_ci_grace, args.interval)
        if args.no_merge:
            result["stopped"] = "CI 已结束，按 --no-merge 停在合并前"
            return result
        wait_mergeable(top, pr["number"], base, head)
        run(gh_cmd(top, "pr", "merge", str(pr["number"]), f"--{args.method}", "--match-head-commit", head), top)
    merged = gh_json(top, "pr", "view", str(pr["number"]), "--json", "state,mergeCommit,baseRefName")
    if merged["state"] != "MERGED" or merged["baseRefName"] != base:
        raise Stop(f"PR #{pr['number']} 回读不是合入 {base} 的 MERGED：{merged}")
    merge_commit = (merged.get("mergeCommit") or {}).get("oid") or ""
    tip = fetch_base(top, base)
    if not SHA_RE.fullmatch(merge_commit) or run(
            ["git", "merge-base", "--is-ancestor", merge_commit, tip], top, check=False).returncode:
        raise Stop(f"合并提交 {merge_commit or '(空)'} 不在 origin/{base} 上，未更新基线也未清理")
    result["merge_commit"] = merge_commit

    restore = top == main_wt and not args.keep_worktree
    result["base_update"], current = finish_base(main_wt, base, branch if restore else None, head, tip)
    result["workspace_current"] = current
    if args.keep_worktree:
        result["cleanup"] = []
    elif restore:
        result["cleanup"] = delete_branch(main_wt, branch, head) if current else ["主目录未就绪，保留任务分支"]
    else:
        try:
            result["cleanup"] = cleanup(main_wt, top, branch, head, args.allow_submodules)
        except (Stop, OSError) as exc:
            result["cleanup"] = [f"worktree {top} 未清理：{exc}"]
    return result


# ---------- clean ----------

CLEANABLE_WT_STATES = {"已合并且干净，可清理", "没有独有提交且干净，删除不丢内容"}


def occupying_pids(path: Path) -> list[int] | None:
    """cwd 落在 path 内（含自身）的进程 pid；无 /proc 时返回 None 表示检查不可用。

    ponytail: 只查 cwd，不查打开的 fd——cwd 在别处但开着 worktree 内文件的进程查不到；
    需要更严时升级为扫 /proc/*/fd。同机多 agent 场景下 cwd 检查足以挡住正在里面干活的进程。
    """
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return None
    target = str(path.resolve())
    pids = []
    for entry in proc_dir.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            continue  # 进程刚退出或无权限读，跳过
        if cwd == target or cwd.startswith(target + os.sep):
            pids.append(int(entry.name))
    return pids


def collect_repos(repos: list[str], roots: list[str] | None) -> list[Path]:
    """位置参数与 --roots 合并，按 realpath 去重（同一仓经不同路径传入只处理一次）；都未给时默认当前目录。"""
    out = [Path(r) for r in repos or ()]
    if not out and not roots:
        out = [Path(".")]
    for root in roots or ():
        out.extend(repos_under(Path(root)))
    seen, uniq = set(), []
    for repo in out:
        key = str(repo.resolve())
        if key not in seen:
            seen.add(key)
            uniq.append(repo)
    return uniq


def clean_repo(repo: Path, apply: bool, use_gh: bool, task: str | None, allow_submodules: bool) -> dict:
    """指定任务时只收该分支；无任务时批量清理，但不切换主目录的分支。"""
    rep = census_repo(repo, fetch=True, use_gh=use_gh)
    if rep["fetch_error"]:
        raise Stop(f"fetch 失败，不依据过期引用清理：{rep['fetch_error']}")
    base = rep["base"]
    primary = rep["items"][0]
    main_wt = Path(primary["path"])
    actions, held = [], []
    restore = bool(task and primary["branch"] == task and primary["state"] in CLEANABLE_WT_STATES)
    if apply:
        main_note, current = finish_base(main_wt, base, task if restore else None, primary.get("head"), rep["base_tip"])
    else:
        current = workspace_current(main_wt, base)
        main_note = f"主目录现状：{primary['state']}（预览不切换、不快进）"
    stale = False
    for row in rep["items"]:
        branch, state = row["branch"], row["state"]
        if task and branch != task:
            continue
        if row["kind"] == "main":
            if not task:
                continue
            if not restore or (apply and not current):
                held.append(f"主目录任务分支 {branch}：{state}；{main_note}")
                continue
            if not apply:
                actions.append(f"主目录安全切回 {base} 后才清理任务分支 {branch}")
                continue
        elif row["kind"] == "worktree":
            top = Path(row["path"])
            label = f"worktree {top}（{branch or 'detached'}）"
            if state.startswith("登记失效") and not task:
                stale = True
                continue
            if state not in CLEANABLE_WT_STATES:
                held.append(f"{label}：{state}")
                continue
            try:
                actions.extend(cleanup(main_wt, top, branch, row["head"], allow_submodules, apply=apply))
            except (Stop, OSError) as exc:
                held.append(f"{label}：{exc}")
            continue
        elif state != "已合并，可删除":
            held.append(f"分支 {branch}：{state}")
            continue
        if apply:
            actions.extend(delete_branch(main_wt, branch, row["head"]))
        else:
            actions.append(f"将删除本地与远端分支 {branch}：{state}")
    if task and not any(row["branch"] == task for row in rep["items"]):
        query = run(["git", "ls-remote", "origin", f"refs/heads/{task}"], main_wt, check=False)
        if query.returncode:
            held.append(f"远端分支 {task} 无法核验，未删除")
        elif query.stdout.strip():
            held.append(f"仅远端仍有分支 {task}，没有本地 head 对照，未删除")
    if stale:
        if apply:
            git(main_wt, "worktree", "prune")
        actions.append("已运行 worktree prune" if apply else "将运行 worktree prune")
    return {"repo": rep["repo"], "base": base, "apply": apply, "fetch_error": None,
            "actions": actions, "held": held, "main": main_note, "workspace_current": current}


def print_clean(reports: list[dict]) -> None:
    for rep in reports:
        mode = "apply" if rep["apply"] else "dry-run"
        print(f"## {rep['repo']}（基线 {rep['base']}，{mode}）")
        if rep["fetch_error"]:
            print(f"- fetch 失败，以下按本地已有的远端引用判读：{rep['fetch_error']}")
        for line in rep["actions"]:
            print(f"- {line}")
        for line in rep["held"]:
            print(f"- 保留 {line}")
        print(f"- {rep['main']}")
        if not rep["actions"] and not rep["held"]:
            print("- 无可清理对象")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("census", help="只读盘点仓库的 worktree、分支与基线状态")
    c.add_argument("repos", nargs="*", help="仓库路径；与 --roots 均未给时默认当前目录")
    c.add_argument("--roots", nargs="+", metavar="DIR", help="在根目录下（深度 ≤ 4）发现主仓，与 repos 合并去重")
    c.add_argument("--fetch", action="store_true", help="先 git fetch --prune 再比较")
    c.add_argument("--no-gh", action="store_true", help="不用 gh 识别 squash 合并")
    c.add_argument("--json", action="store_true", help="输出 JSON")

    y = sub.add_parser("sync", help="把本地基线安全快进到 origin/<base>")
    y.add_argument("--repo", default=".", help="仓库内任意路径，默认当前目录")
    y.add_argument("--base", help="基线分支，默认 origin/HEAD 指向的分支")

    cl = sub.add_parser("clean", help="批量清理已合并的 worktree 与分支并快进基线；默认 dry-run 只出清单")
    cl.add_argument("repos", nargs="*", help="仓库路径；与 --roots 均未给时默认当前目录")
    cl.add_argument("--roots", nargs="+", metavar="DIR", help="在根目录下（深度 ≤ 4）发现主仓，与 repos 合并去重")
    cl.add_argument("--apply", action="store_true", help="真正执行删除；不给则只出清单")
    cl.add_argument("--no-gh", action="store_true", help="不用 gh 识别 squash 合并")
    cl.add_argument("--json", action="store_true", help="输出 JSON")

    s = sub.add_parser("ship", help="推送当前分支并走完 PR → CI → 合并 → 更新基线 → 清理")
    s.add_argument("--repo", default=".", help="分支所在的工作区，默认当前目录")
    s.add_argument("--base", help="基线分支，默认 origin/HEAD 指向的分支")
    s.add_argument("--title", help="PR 标题；只有一个提交时默认用提交标题")
    s.add_argument("--body-file", help="PR 正文文件；默认列出提交")
    s.add_argument("--method", choices=["squash", "merge", "rebase"], default="squash")
    s.add_argument("--no-merge", action="store_true", help="CI 结束后停在合并前")
    s.add_argument("--keep-worktree", action="store_true", help="合并后不清理 worktree 与分支")
    s.add_argument("--timeout", type=int, default=3600, help="等待 CI 的上限秒数")
    s.add_argument("--no-ci-grace", type=int, default=90, help="一直没有 CI 时，等多少秒后按无 CI 处理")
    s.add_argument("--interval", type=int, default=15, help="轮询 CI 的间隔秒数")

    cl.add_argument("--task", help="仅回收指定任务分支及其工作树；若主目录正是该已合并任务，安全切回基线")
    for command in (cl, s):
        command.add_argument("--allow-submodules", action="store_true",
                             help="已明确授权含子模块的专用移除；子仓未保全仍保留")
    args = parser.parse_args(argv)
    if args.cmd == "clean" and args.task is not None and (not args.task.strip() or args.roots or len(args.repos) > 1):
        parser.error("--task 需要非空分支名且只允许单仓")
    try:
        if args.cmd == "census":
            reports = [census_repo(repo, args.fetch, not args.no_gh)
                       for repo in collect_repos(args.repos, args.roots)]
            if args.json:
                print(json.dumps(reports, ensure_ascii=False, indent=2))
            else:
                print_census(reports)
        elif args.cmd == "sync":
            print(json.dumps(sync_base(Path(args.repo), args.base), ensure_ascii=False, indent=2))
        elif args.cmd == "clean":
            reports = [clean_repo(repo, args.apply, not args.no_gh, args.task, args.allow_submodules)
                       for repo in collect_repos(args.repos, args.roots)]
            if args.json:
                print(json.dumps(reports, ensure_ascii=False, indent=2))
            else:
                print_clean(reports)
        else:
            print(json.dumps(ship(args), ensure_ascii=False, indent=2))
    except Stop as exc:
        print(f"停止：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())