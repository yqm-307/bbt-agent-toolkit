"""git_closeout.py 的回归：真实 git 仓库 + 本地裸远端 + gh 替身，走真实 CLI 观察结果。

覆盖：ship 全链路（推送、开 PR、等 CI、合并、快进基线、清理）、无 CI、CI 失败、
分支保护拦截、脏工作区拦截，以及 census 的判读；另覆盖审查指出的阻塞路径：
其他基线的旧 PR 不复用、清理只删仍停在已合并 head 的对象、CI 异常输出都停下、
基线/主分支不走收口、gh -R 只钉 github.com。

运行（在本 skill 目录）：
    python3 -B -m unittest discover -s tests -v
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = HERE.parent / "scripts" / "git_closeout.py"
GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_ALLOW_PROTOCOL": "file", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True,
                          capture_output=True, text=True).stdout.strip()


class CloseoutCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        (bindir / "gh").write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'gh_stub.py'} \"$@\"\n")
        (bindir / "gh").chmod(0o755)
        self.state = self.tmp / "gh-state.json"
        self.state.write_text(json.dumps({"prs": []}))
        self.env = {**GIT_ENV, "PATH": f"{bindir}:{os.environ['PATH']}", "GH_STUB_STATE": str(self.state)}
        self.remote = self.tmp / "remote.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.main = self.tmp / "repo"
        git(self.tmp, "clone", "-q", str(self.remote), str(self.main))
        (self.main / "a.txt").write_text("a\n")
        git(self.main, "add", "a.txt")
        git(self.main, "commit", "-q", "-m", "init")
        git(self.main, "push", "-q", "-u", "origin", "main")
        git(self.main, "remote", "set-head", "origin", "main")
        self.wt = self.tmp / "wt-feat"
        git(self.main, "worktree", "add", "-q", "-b", "feat/x", str(self.wt), "origin/main")
        (self.wt / "b.txt").write_text("b\n")
        git(self.wt, "add", "b.txt")
        git(self.wt, "commit", "-q", "-m", "feat: add b")
        self.head = git(self.wt, "rev-parse", "HEAD")

    def gh_state(self, **updates):
        state = json.loads(self.state.read_text())
        state.update(updates)
        self.state.write_text(json.dumps(state))
        return state

    def cli(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(TOOL), *args], cwd=cwd or self.wt, env=self.env,
                              capture_output=True, text=True)

    def ship(self, *extra, cwd=None):
        return self.cli("ship", "--no-ci-grace", "0", "--interval", "0", *extra, cwd=cwd)

    def remote_ref(self, branch):
        out = git(self.main, "ls-remote", "origin", f"refs/heads/{branch}")
        return out.split("\t")[0] if out else None

    def hook(self, *commands):
        """登记 pr merge 后执行的命令；命令必须 touch self.tmp/adv-sha，用例据此发现静默失败。"""
        marker = self.tmp / "adv-sha"
        marker.unlink(missing_ok=True)
        self.gh_state(post_merge=[c + f" && touch {marker}" for c in commands])
        return marker

    def branch_exists(self, branch):
        return subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                              cwd=self.main, env=self.env, capture_output=True).returncode == 0

    def test_ship_full_chain(self):
        proc = self.ship()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["ci"], "pass")
        self.assertEqual(result["merge_commit"], self.head)
        self.assertEqual(result["url"], "https://example.invalid/pull/1")
        self.assertEqual(self.remote_ref("main"), self.head)
        self.assertEqual(git(self.main, "rev-parse", "main"), self.head, "本地基线应快进")
        self.assertFalse(self.wt.exists(), "worktree 应被删除")
        self.assertEqual(git(self.main, "branch", "--list", "feat/x"), "")
        self.assertIsNone(self.remote_ref("feat/x"))

    def test_ship_without_ci_merges_and_says_so(self):
        self.gh_state(checks="none")
        proc = self.ship()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["ci"], "none")
        self.assertEqual(self.remote_ref("main"), self.head)

    def test_ship_from_primary_task_checkout_restores_main_and_deletes_task_branch(self):
        git(self.main, "worktree", "remove", str(self.wt))
        git(self.main, "switch", "-q", "feat/x")
        proc = self.ship(cwd=self.main)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["merge_commit"], self.head)
        self.assertEqual(self.remote_ref("main"), self.head)
        self.assertEqual(git(self.main, "branch", "--show-current"), "main", proc.stdout)
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.main, "status", "--porcelain"), "")
        self.assertFalse(self.branch_exists("feat/x"))
        self.assertIsNone(self.remote_ref("feat/x"))

    def test_ship_updates_main_ref_without_switching_unrelated_primary_checkout(self):
        git(self.main, "switch", "-qc", "feat/unrelated")
        primary_head = git(self.main, "rev-parse", "HEAD")
        self.assertNotEqual(primary_head, self.head)
        proc = self.ship()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.remote_ref("main"), self.head)
        self.assertEqual(git(self.main, "rev-parse", "main"), self.head)
        self.assertEqual(git(self.main, "branch", "--show-current"), "feat/unrelated")
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), primary_head)
        self.assertFalse((self.main / "b.txt").exists(), "不得把 main 的内容写进无关工作区")
        self.assertIs(json.loads(proc.stdout).get("workspace_current"), False, proc.stdout)

    def test_ci_failure_stops_before_merge(self):
        self.gh_state(checks="fail")
        proc = self.ship()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CI 失败", proc.stderr)
        self.assertNotEqual(self.remote_ref("main"), self.head)
        self.assertTrue(self.wt.exists())

    def test_branch_protection_stops_before_merge(self):
        self.gh_state(merge_state="BLOCKED")
        proc = self.ship()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("BLOCKED", proc.stderr)
        self.assertNotEqual(self.remote_ref("main"), self.head)
        calls = json.loads(self.state.read_text())["calls"]
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))

    def test_no_merge_stops_after_ci(self):
        proc = self.ship("--no-merge")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stopped", json.loads(proc.stdout))
        self.assertNotEqual(self.remote_ref("main"), self.head)
        self.assertEqual(self.remote_ref("feat/x"), self.head)

    def test_dirty_worktree_stops_before_push(self):
        (self.wt / "c.txt").write_text("c\n")
        proc = self.ship()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("未提交改动", proc.stderr)
        self.assertIsNone(self.remote_ref("feat/x"))

    # ---------- sync：基线安全快进 ----------

    def advance_remote_main(self):
        """在另一个克隆里向远端 main 推一个提交，本地 main 因此落后。"""
        other = self.tmp / "advancer"
        git(self.tmp, "clone", "-q", str(self.remote), str(other))
        (other / "a.txt").write_text("a\nremote addition\n")
        git(other, "add", "a.txt")
        git(other, "commit", "-q", "-m", "advance main")
        git(other, "push", "-q", "origin", "main")
        return git(other, "rev-parse", "HEAD")

    def sync(self, *extra, cwd=None):
        return self.cli("sync", *extra, cwd=cwd or self.main)

    def test_sync_fastforwards_clean_baseline(self):
        remote_head = self.advance_remote_main()
        proc = self.sync()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertIn("快进", result["action"])
        self.assertEqual(git(self.main, "rev-parse", "main"), remote_head)

    def test_sync_noop_when_up_to_date(self):
        proc = self.sync()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("一致", json.loads(proc.stdout)["action"])

    def test_sync_stops_on_dirty_baseline(self):
        self.advance_remote_main()
        (self.main / "dirty.txt").write_text("dirty\n")
        proc = self.sync()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("未提交改动", proc.stderr)
        self.assertNotEqual(git(self.main, "rev-parse", "main"), self.remote_ref("main"))

    def test_sync_stops_on_unpushed_local_commits(self):
        self.advance_remote_main()
        (self.main / "local.txt").write_text("local\n")
        git(self.main, "add", "local.txt")
        git(self.main, "commit", "-q", "-m", "local only")
        proc = self.sync()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("未推送提交", proc.stderr)

    def test_sync_overlay_dirty_fastforwards_and_drops_stash(self):
        """未提交改动正好是远端新增内容的覆盖：stash 证明后快进，改动随快进消除。"""
        remote_head = self.advance_remote_main()
        # 覆盖语义是：diff HEAD 等于远端相对 HEAD 的变化。直接复制远端那笔提交的净变化（远端改的是 a.txt）
        git(self.main, "fetch", "-q", "origin", "main")
        patch = subprocess.run(["git", "diff", "--binary", "HEAD", "origin/main"],
                               cwd=self.main, env=self.env, capture_output=True, text=True,
                               check=True).stdout
        subprocess.run(["git", "apply"], cwd=self.main, env=self.env, input=patch,
                       capture_output=True, text=True, check=True)
        proc = self.sync()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertIn("覆盖", result["action"])
        self.assertEqual(git(self.main, "rev-parse", "main"), remote_head)
        self.assertEqual(git(self.main, "stash", "list"), "")
        self.assertEqual(git(self.main, "status", "--porcelain"), "")

    def test_sync_dirty_non_overlay_stops(self):
        """未提交改动与远端无关：不证明，不快进。"""
        self.advance_remote_main()
        (self.main / "a.txt").write_text("modified locally\n")
        proc = self.sync()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("未提交改动", proc.stderr)
        self.assertEqual((self.main / "a.txt").read_text(), "modified locally\n")

    def test_census_reads_worktree_and_merged_branch(self):
        (self.wt / "c.txt").write_text("c\n")
        git(self.main, "branch", "old/merged", "main")
        proc = self.cli("census", "--json", str(self.main), cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        items = {i["branch"]: i["state"] for i in json.loads(proc.stdout)[0]["items"]}
        self.assertEqual(items["main"], "与远端一致")
        self.assertIn("进行中", items["feat/x"])
        self.assertEqual(items["old/merged"], "已合并，可删除")

    # ---------- A1：其他基线的旧 PR ----------

    def test_A1_ship_does_not_reuse_old_pr_merged_into_other_base(self):
        """A1：同 head 的旧 PR 合入的是 release，ship --base main 必须新开指向 main 的 PR。"""
        git(self.main, "push", "-q", "origin", "main:refs/heads/release")
        self.gh_state(prs=[{"number": 1, "url": "https://example.invalid/pull/1", "state": "MERGED",
                            "headRefName": "feat/x", "headRefOid": self.head, "baseRefName": "release",
                            "isDraft": False, "mergeStateStatus": "CLEAN",
                            "mergeCommit": {"oid": self.head}}])
        proc = self.ship("--base", "main")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["pr"], 2, "应新开指向 main 的 PR，而不是复用 #1")
        self.assertEqual(self.remote_ref("main"), self.head)
        self.assertEqual(self.remote_ref("release"), git(self.main, "rev-parse", "main~1"),
                         "release 基线不应被动到")

    def test_A1_census_not_mark_squash_merged_into_other_base(self):
        """A1：分支只是 squash 合入了 release，census 对 main 基线不得报「已合并，可删除」。"""
        git(self.main, "branch", "side", self.head)
        self.gh_state(prs=[{"number": 1, "url": "https://example.invalid/pull/1", "state": "MERGED",
                            "headRefName": "side", "headRefOid": self.head, "baseRefName": "release",
                            "isDraft": False, "mergeStateStatus": "CLEAN", "mergeCommit": None}])
        proc = self.cli("census", "--json", str(self.main), cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        items = {i["branch"]: i["state"] for i in json.loads(proc.stdout)[0]["items"]}
        self.assertEqual(items["side"], "未合并")

    def test_A1b_pr_rebased_to_other_base_during_wait_stops(self):
        """A1b：等 CI 期间 PR 被改投到 release → 合并前 Stop，退出码 2，不调用 pr merge。"""
        self.gh_state(steal_base="release")
        proc = self.ship()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("等待期间变了", proc.stderr)
        calls = json.loads(self.state.read_text())["calls"]
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))
        self.assertNotEqual(self.remote_ref("main"), self.head, "不应合入 main")

    # ---------- A2：清理只删仍停在已合并 head 的对象 ----------

    def test_A2_cleanup_keeps_worktree_switched_away_during_wait(self):
        """A2：等 CI 期间 worktree 已切到别的提交（detached），合并后不得删除该 worktree。"""
        marker = self.hook(f"git -C {self.wt} checkout -q --detach HEAD~1")
        proc = self.ship()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(marker.exists(), "钩子静默失败")
        notes = json.loads(proc.stdout)["cleanup"]
        self.assertTrue(self.wt.exists(), "切走的 worktree 不应被删除")
        self.assertTrue(any("已不在" in n for n in notes), notes)

    def test_A2_remote_advanced_keeps_remote_only(self):
        """A2：远端分支被推进 → 删 worktree 和本地分支，保留远端分支。"""
        other = self.tmp / "other"
        git(self.tmp, "clone", "-q", str(self.remote), str(other))
        marker = self.hook(
            f"sh -c 'cd {other} && git fetch -q origin feat/x && git checkout -q -B adv origin/feat/x"
            f" && echo z > z.txt && git add z.txt && git commit -q -m later"
            f" && git push -q origin adv:refs/heads/feat/x && git rev-parse HEAD > {self.tmp}/adv.txt'")
        proc = self.ship()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(marker.exists(), "钩子静默失败")
        advanced = (self.tmp / "adv.txt").read_text().strip()
        self.assertEqual(self.remote_ref("feat/x"), advanced, "被推进的远端分支不应删除")
        self.assertFalse(self.wt.exists(), "仍停在已合并 head 的 worktree 应删除")
        self.assertFalse(self.branch_exists("feat/x"), "未推进的本地分支应删除")

    def test_A2_local_advanced_keeps_local_branch_and_worktree(self):
        """A2：本地分支被推进到新提交 → worktree 与本地分支都保留，远端分支正常删除。"""
        # 本地造一个新提交（不动远端），把 feat/x 推进过去
        marker = self.hook(
            f"sh -c 'new=$(git -C {self.main} commit-tree"
            f" $(git -C {self.main} rev-parse HEAD^{{tree}})"
            f" -p $(git -C {self.main} rev-parse HEAD) -m later)"
            f" && git -C {self.main} update-ref refs/heads/feat/x $new"
            f" && echo $new > {self.tmp}/adv.txt'")
        proc = self.ship()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(marker.exists(), "钩子静默失败")
        advanced = (self.tmp / "adv.txt").read_text().strip()
        self.assertTrue(self.wt.exists(), "不再停在已合并 head 的 worktree 不应删除")
        self.assertEqual(git(self.main, "rev-parse", "feat/x"), advanced, "被推进的本地分支不应删除")
        # cleanup 在 worktree 已不在时提前返回，远端分支也不会被删
        self.assertEqual(self.remote_ref("feat/x"), self.head, "远端分支不应被动到")
        notes = json.loads(proc.stdout)["cleanup"]
        self.assertTrue(any("未清理" in n for n in notes), notes)

    def test_A2_cleanup_removes_branch_config(self):
        """A2：正常路径删除本地分支后不留 branch.<name>.* 配置。"""
        proc = self.ship()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        config = git(self.main, "config", "--list", "--local")
        self.assertFalse([l for l in config.splitlines() if l.startswith("branch.feat/x.")],
                         config)

    # ---------- A3：CI 读数的异常都要停下 ----------

    def test_A3_checks_pending_then_vanish_never_says_none(self):
        """A3：先见到 pending、之后变成 no checks → 不得返回 ci=none，应等到超时 Stop。"""
        self.gh_state(checks=["pending", "none"])
        proc = self.ship("--timeout", "0")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("仍未结束", proc.stderr)
        self.assertNotEqual(self.remote_ref("main"), self.head, "不应合并")

    def test_A3_malformed_checks_output_stops(self):
        """A3：检查输出里有不足 3 个 tab 分隔列的行 → Stop，不合并。"""
        self.gh_state(checks="malformed")
        proc = self.ship("--timeout", "10")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("读不懂", proc.stderr)
        self.assertNotEqual(self.remote_ref("main"), self.head)

    def test_A3_all_pass_with_nonzero_exit_code_stops(self):
        """A3：检查全部 pass 但 gh 退出码非 0 → Stop，不合并。"""
        self.gh_state(checks="pass", checks_exit=3)
        proc = self.ship()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("退出码", proc.stderr)
        self.assertNotEqual(self.remote_ref("main"), self.head)

    def test_A3_vanishing_named_check_keeps_waiting(self):
        """A3b：首轮 build=pass、test=pending，次轮只剩 build=pass 且退出 0 → 不得返回 pass，超时 Stop。"""
        self.gh_state(checks_rounds=[[["build", "pass"], ["test", "pending"]],
                                     [["build", "pass"]]])
        # timeout 给 1s、interval 0：首轮 test=pending 不停，走到第二轮只剩 build=pass 也不得判 pass
        proc = self.ship("--timeout", "1")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("仍未结束", proc.stderr)
        self.assertNotEqual(self.remote_ref("main"), self.head, "不应合并")

    # ---------- A4：基线与主分支不走收口 ----------

    def test_A4_ship_from_main_worktree_with_other_base_stops(self):
        """A4：linked worktree 里检出 main 并 ship --base release → 退出码 2 且不推送。"""
        git(self.main, "push", "-q", "origin", "main:refs/heads/release")
        git(self.main, "checkout", "-q", "--detach")
        wt_main = self.tmp / "wt-main"
        git(self.main, "worktree", "add", "-q", str(wt_main), "main")
        proc = self.cli("ship", "--base", "release", "--no-ci-grace", "0", "--interval", "0", cwd=wt_main)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("不走收口", proc.stderr)
        calls = json.loads(self.state.read_text()).get("calls", [])
        self.assertFalse(any(c[:2] == ["pr", "create"] for c in calls), "不应开 PR")
        self.assertIsNone(self.remote_ref("feat/x"), "分支不应被推送")

    def test_A4_census_never_lists_master_or_base(self):
        """A4：census 不把 master / 基线列为可清理对象。"""
        git(self.main, "branch", "master", "main")
        git(self.main, "push", "-q", "origin", "main:refs/heads/release")
        proc = self.cli("census", "--json", str(self.main), cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)[0]
        self.assertEqual(report["base"], "main")
        branches = [i["branch"] for i in report["items"]]
        self.assertNotIn("master", branches)
        self.assertNotIn("release", branches)

    def test_A4_ship_uses_remote_default_branch_not_local_origin_head(self):
        """A4b：远端 HEAD 改指 trunk、本地 origin/HEAD 仍指 main → 在 trunk 上 ship 退出码 2，不推送。"""
        git(self.main, "push", "-q", "origin", "main:refs/heads/trunk")
        trunk_sha = self.remote_ref("trunk")
        git(self.tmp, "--git-dir", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/trunk")
        wt_trunk = self.tmp / "wt-trunk"
        git(self.main, "worktree", "add", "-q", "-b", "trunk", str(wt_trunk), "origin/main")
        (wt_trunk / "t.txt").write_text("t\n")  # 本地 trunk 领先远端：ship 若误走流程会推进远端 trunk
        git(wt_trunk, "add", "t.txt")
        git(wt_trunk, "commit", "-q", "-m", "trunk work")
        proc = self.cli("ship", "--base", "main", "--no-ci-grace", "0", "--interval", "0", cwd=wt_trunk)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("不走收口", proc.stderr)
        self.assertEqual(self.remote_ref("trunk"), trunk_sha, "ship 不应推送 trunk")


    # ---------- clean：批量收尾清理（默认 dry-run，--apply 才删） ----------

    def merge_feat_to_remote_main(self):
        """把 feat/x 推到远端，并将其 head 快进合入远端 main（真实 ff，不需要 gh）。"""
        git(self.main, "push", "-q", "origin", "feat/x")
        git(self.main, "push", "-q", "origin", f"{self.head}:refs/heads/main")

    def clean(self, *extra, cwd=None):
        return self.cli("clean", "--json", *extra, str(self.main), cwd=cwd or self.tmp)

    def add_merged_submodule(self):
        """给 feat/x 加入有独立 .git/ 和本地裸 origin 的普通子仓，再合入远端 main。"""
        remote = self.tmp / "dep.git"
        seed = self.tmp / "dep-seed"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(remote))
        git(self.tmp, "clone", "-q", str(remote), str(seed))
        (seed / "dep.txt").write_text("dependency\n")
        (seed / ".gitignore").write_text("ignored.txt\n")
        git(seed, "add", "dep.txt", ".gitignore")
        git(seed, "commit", "-qm", "init dependency")
        git(seed, "push", "-q", "origin", "main")
        sub = self.wt / "dep"
        git(self.wt, "clone", "-q", str(remote), str(sub))
        git(self.wt, "submodule", "add", "-q", str(remote), "dep")
        git(self.wt, "commit", "-qm", "add dependency submodule")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.merge_feat_to_remote_main()
        self.assertTrue((sub / ".git").is_dir())
        self.assertEqual(git(sub, "rev-parse", "HEAD"), git(seed, "rev-parse", "origin/main"))
        self.assertEqual(git(sub, "status", "--porcelain", "--ignored"), "")
        return remote

    def test_clean_without_submodule_opt_in_reports_held(self):
        self.add_merged_submodule()
        for args in ((), ("--apply",)):
            with self.subTest(args=args):
                proc = self.clean(*args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                rep = json.loads(proc.stdout)[0]
                self.assertTrue((self.wt / "dep" / "dep.txt").is_file())
                self.assertTrue(self.branch_exists("feat/x"))
                self.assertEqual(self.remote_ref("feat/x"), self.head)
                self.assertTrue(any(str(self.wt) in h for h in rep["held"]), rep)
                self.assertEqual(rep["actions"], [])

    def test_clean_opt_in_removes_safe_submodule_without_changing_primary_config(self):
        remote = self.add_merged_submodule()
        git(self.main, "merge", "-q", "--ff-only", "origin/main")
        git(self.main, "submodule", "update", "-q", "--init", "--", "dep")
        before = git(self.main, "config", "--list", "--local").splitlines()
        self.assertEqual(git(self.main, "config", "--local", "--get", "submodule.dep.url"), str(remote))
        primary_submodule = git(self.main, "submodule", "status", "--", "dep")

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(any(str(self.wt) in a and "已删除 worktree" in a for a in rep["actions"]), rep)
        self.assertFalse(self.wt.exists())
        self.assertNotIn(f"worktree {self.wt}", git(self.main, "worktree", "list", "--porcelain"))
        self.assertFalse(self.branch_exists("feat/x"))
        self.assertIsNone(self.remote_ref("feat/x"))
        self.assertEqual(git(self.main, "config", "--list", "--local").splitlines(),
                         [line for line in before if not line.startswith("branch.feat/x.")])
        self.assertEqual(git(self.main, "submodule", "status", "--", "dep"), primary_submodule)
        self.assertEqual((self.main / "dep" / "dep.txt").read_text(), "dependency\n")

    def test_clean_opt_in_previews_and_removes_submodule_gitfile_layout(self):
        remote = self.add_merged_submodule()
        git(self.main, "merge", "-q", "--ff-only", "origin/main")
        git(self.main, "submodule", "update", "-q", "--init", "--", "dep")
        git(self.wt, "submodule", "absorbgitdirs", "--", "dep")
        self.assertTrue((self.wt / "dep" / ".git").is_file())
        linked_meta = Path(git(self.wt, "rev-parse", "--absolute-git-dir"))
        child_meta = Path(git(self.wt / "dep", "rev-parse", "--absolute-git-dir"))
        self.assertEqual(child_meta, linked_meta / "modules" / "dep")
        before = git(self.main, "config", "--list", "--local").splitlines()
        self.assertEqual(git(self.main, "config", "--local", "--get", "submodule.dep.url"), str(remote))
        primary_status = git(self.main, "submodule", "status", "--", "dep")

        preview = self.clean("--allow-submodules")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        rep = json.loads(preview.stdout)[0]
        self.assertFalse(rep["apply"])
        self.assertTrue(any(f"将删除 worktree {self.wt}" in a for a in rep["actions"]), rep)
        self.assertFalse(any(str(self.wt) in h for h in rep["held"]), rep)
        self.assertTrue((self.wt / "dep" / "dep.txt").is_file())
        self.assertTrue(self.branch_exists("feat/x"))
        self.assertEqual(self.remote_ref("feat/x"), self.head)
        self.assertEqual(git(self.main, "config", "--list", "--local").splitlines(), before)

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(any(f"已删除 worktree {self.wt}" in a for a in rep["actions"]), rep)
        self.assertFalse(self.wt.exists())
        self.assertFalse(child_meta.exists())
        self.assertNotIn(f"worktree {self.wt}", git(self.main, "worktree", "list", "--porcelain"))
        self.assertFalse(self.branch_exists("feat/x"))
        self.assertIsNone(self.remote_ref("feat/x"))
        self.assertEqual(git(self.main, "config", "--list", "--local").splitlines(),
                         [line for line in before if not line.startswith("branch.feat/x.")])
        self.assertEqual(git(self.main, "submodule", "status", "--", "dep"), primary_status)
        self.assertEqual((self.main / "dep" / "dep.txt").read_text(), "dependency\n")

    def test_clean_opt_in_holds_unsafe_submodules_and_continues_mixed_batch(self):
        remote = self.add_merged_submodule()
        protected = {}
        for reason in ("dirty", "untracked", "ignored", "unpushed", "occupied", "locked"):
            branch, wt = f"feat/{reason}", self.tmp / f"00-{reason}"
            git(self.main, "worktree", "add", "-q", "-b", branch, str(wt), self.head)
            git(wt, "clone", "-q", str(remote), "dep")
            git(self.main, "push", "-q", "origin", branch)
            protected[reason] = wt

        markers = [(protected["dirty"] / "dep" / "dep.txt", "modified\n"),
                   (protected["untracked"] / "dep" / "untracked.txt", "untracked\n"),
                   (protected["ignored"] / "dep" / "ignored.txt", "ignored\n")]
        for path, content in markers:
            path.write_text(content)
        self.assertIn("!! ignored.txt", git(protected["ignored"] / "dep", "status", "--porcelain", "--ignored"))

        unpublished = protected["unpushed"] / "dep"
        git(unpublished, "switch", "-qc", "local-only")
        (unpublished / "dep.txt").write_text("not pushed\n")
        git(unpublished, "commit", "-qam", "child-only work")
        local_head = git(unpublished, "rev-parse", "HEAD")
        git(unpublished, "switch", "-q", "main")  # 父仓和子仓的当前检出都干净，只有子仓旁支持有独有提交。
        self.assertEqual(git(protected["unpushed"], "status", "--porcelain", "--ignore-submodules=none"), "")
        self.assertEqual(git(unpublished, "rev-list", "local-only", "--not", "--remotes"), local_head)

        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                  cwd=protected["occupied"] / "dep")
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        git(self.main, "worktree", "lock", "--reason", "fixture lock", str(protected["locked"]))

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertFalse(self.wt.exists(), "混批中安全的 worktree 仍应删除")
        self.assertFalse(self.branch_exists("feat/x"))
        self.assertIsNone(self.remote_ref("feat/x"))
        for reason, wt in protected.items():
            with self.subTest(reason=reason):
                branch = f"feat/{reason}"
                self.assertTrue(any(str(wt) in h for h in rep["held"]), rep)
                self.assertEqual(git(wt, "rev-parse", "HEAD"), self.head)
                self.assertEqual(git(self.main, "rev-parse", f"refs/heads/{branch}"), self.head)
                self.assertEqual(self.remote_ref(branch), self.head)
        for path, content in markers:
            self.assertEqual(path.read_text(), content)
        self.assertEqual(git(unpublished, "rev-parse", "local-only"), local_head)
        self.assertIn("locked fixture lock", git(self.main, "worktree", "list", "--porcelain"))

    def test_clean_does_not_treat_origin_main_tag_as_merge_evidence(self):
        base = git(self.main, "rev-parse", "refs/remotes/origin/main")
        self.assertNotEqual(base, self.head)
        git(self.main, "push", "-q", "origin", "feat/x")
        git(self.main, "tag", "origin/main", self.head)

        proc = self.clean("--apply", "--no-gh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(self.wt.is_dir(), rep)
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.main, "rev-parse", "refs/heads/feat/x"), self.head)
        self.assertEqual(self.remote_ref("feat/x"), self.head)
        self.assertEqual(git(self.main, "rev-parse", "refs/heads/main"), base)
        self.assertTrue(any(str(self.wt) in h and "未合并" in h for h in rep["held"]), rep)

    def test_clean_opt_in_holds_submodule_with_origin_inside_its_git_dir(self):
        external = self.add_merged_submodule()
        sub = self.wt / "dep"
        internal = sub / ".git" / "only-copy.git"
        git(sub, "init", "-q", "--bare", "-b", "main", str(internal))
        git(sub, "remote", "set-url", "origin", internal.as_uri())
        (sub / "dep.txt").write_text("only pushed inside the worktree\n")
        git(sub, "commit", "-qam", "child work backed up only inside its git dir")
        child_head = git(sub, "rev-parse", "HEAD")
        git(sub, "push", "-q", "origin", "main")
        self.assertEqual(git(sub, "ls-remote", "--heads", "origin", "refs/heads/main"),
                         f"{child_head}\trefs/heads/main")
        self.assertNotIn(child_head, git(sub, "ls-remote", "--heads", str(external)))
        git(self.wt, "add", "dep")
        git(self.wt, "commit", "-qm", "record new dependency head")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.merge_feat_to_remote_main()
        self.assertEqual(git(self.wt, "status", "--porcelain", "--ignore-submodules=none"), "")
        self.assertEqual(git(sub, "status", "--porcelain", "--ignored"), "")

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(internal.is_dir(), rep)
        self.assertEqual(git(sub, "ls-remote", "--heads", "origin", "refs/heads/main"),
                         f"{child_head}\trefs/heads/main")
        self.assertEqual(git(self.main, "rev-parse", "refs/heads/feat/x"), self.head)
        self.assertEqual(self.remote_ref("feat/x"), self.head)
        self.assertTrue(any(str(self.wt) in h for h in rep["held"]), rep)

    def test_clean_task_reports_remote_only_branch_held_without_deleting_it(self):
        self.merge_feat_to_remote_main()
        git(self.main, "worktree", "remove", str(self.wt))
        git(self.main, "branch", "-D", "feat/x")
        self.assertFalse(self.branch_exists("feat/x"))
        self.assertEqual(self.remote_ref("feat/x"), self.head)

        proc = self.clean("--task", "feat/x", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertFalse(self.branch_exists("feat/x"))
        self.assertEqual(self.remote_ref("feat/x"), self.head)
        notes = [h for h in rep["held"] if "feat/x" in h and "远端" in h]
        self.assertTrue(notes, rep)
        self.assertRegex("\n".join(notes), r"不(?:会|予|自动)?删除|未删除|保留")

    def test_clean_task_holds_unmerged_branch_when_fetch_refspec_leaves_stale_main(self):
        base = self.remote_ref("main")
        self.assertNotEqual(base, self.head)
        git(self.main, "push", "-q", "origin", "feat/x")
        git(self.main, "push", "-q", "origin", "main:refs/heads/other")
        git(self.main, "config", "--replace-all", "remote.origin.fetch",
            "+refs/heads/other:refs/remotes/origin/other")
        git(self.main, "update-ref", "refs/remotes/origin/main", self.head)
        git(self.main, "fetch", "-q", "--prune", "origin")
        self.assertEqual(git(self.main, "rev-parse", "refs/remotes/origin/main"), self.head)
        self.assertEqual(self.remote_ref("main"), base)

        proc = self.clean("--task", "feat/x", "--apply", "--no-gh")
        self.assertTrue(self.wt.is_dir(), proc.stdout + proc.stderr)
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.main, "rev-parse", "refs/heads/feat/x"), self.head)
        self.assertEqual(self.remote_ref("feat/x"), self.head)
        self.assertEqual(git(self.main, "rev-parse", "refs/heads/main"), base)
        if proc.returncode == 0:
            rep = json.loads(proc.stdout)[0]
            self.assertTrue(any(str(self.wt) in h for h in rep["held"]), rep)
        else:
            # 拿不到可信的远端基线时，可以明确停下，但不可退回过期引用做清理。
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("不依据过期引用清理", proc.stderr)

    def test_clean_opt_in_holds_submodule_when_external_origin_pack_is_inside_worktree(self):
        remote = self.add_merged_submodule()
        sub = self.wt / "dep"
        child_head = git(sub, "rev-parse", "HEAD")
        git(remote, "gc", "--prune=now")
        objects = remote / "objects"
        packs = objects / "pack"
        inside = sub / ".git" / "origin-packs"
        self.assertTrue(any(packs.glob("*.pack")), "夹具前提：外部 origin 有打包对象")
        self.assertFalse((objects / child_head[:2] / child_head[2:]).exists(), "外部 origin 不应有松散提交副本")
        packs.rename(inside)
        packs.symlink_to(inside, target_is_directory=True)
        self.assertEqual(git(remote, "cat-file", "-t", child_head), "commit")
        self.assertEqual(git(sub, "ls-remote", "--heads", "origin", "refs/heads/main"),
                         f"{child_head}\trefs/heads/main")
        self.assertEqual(git(sub, "status", "--porcelain", "--ignored"), "")

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(inside.is_dir(), rep)
        self.assertEqual(packs.resolve(strict=True), inside)
        self.assertEqual(git(remote, "cat-file", "-t", child_head), "commit")
        self.assertEqual(git(self.main, "rev-parse", "refs/heads/feat/x"), self.head)
        self.assertEqual(self.remote_ref("feat/x"), self.head)
        self.assertTrue(any(str(self.wt) in h for h in rep["held"]), rep)

    def test_clean_opt_in_removes_submodule_when_origin_advanced_beyond_stale_remote_ref(self):
        self.add_merged_submodule()
        seed = self.tmp / "dep-seed"
        sub = self.wt / "dep"
        (seed / "dep.txt").write_text("dependency v2\n")
        git(seed, "commit", "-am", "advance remote main")
        git(seed, "push", "-q", "origin", "main")
        self.assertNotEqual(
            git(sub, "rev-parse", "refs/remotes/origin/main"),
            git(seed, "rev-parse", "origin/main"),
        )

        preview = self.clean("--allow-submodules")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        pre_rep = json.loads(preview.stdout)[0]
        self.assertEqual(pre_rep["held"], [], pre_rep)
        self.assertTrue(any("将删除" in a and str(self.wt) in a for a in pre_rep["actions"]), pre_rep)

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertEqual(rep["held"], [], rep)
        self.assertFalse(self.wt.exists())
        self.assertFalse(self.branch_exists("feat/x"))

    def test_clean_opt_in_removes_submodule_when_deleted_remote_branch_ref_was_squash_merged(self):
        self.add_merged_submodule()
        seed = self.tmp / "dep-seed"
        sub = self.wt / "dep"
        git(seed, "checkout", "-qb", "feat/stale")
        (seed / "stale.txt").write_text("stale branch work\n")
        git(seed, "add", "stale.txt")
        git(seed, "commit", "-qm", "stale branch commit")
        git(seed, "push", "-q", "origin", "feat/stale")
        git(sub, "fetch", "-q", "origin")
        self.assertTrue(git(sub, "show-ref", "refs/remotes/origin/feat/stale"))

        git(seed, "checkout", "-q", "main")
        (seed / "stale.txt").write_text("stale branch work\n")
        git(seed, "add", "stale.txt")
        git(seed, "commit", "-qm", "squash feat/stale")
        git(seed, "push", "-q", "origin", "main")
        git(seed, "push", "-q", "origin", "--delete", "feat/stale")

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertEqual(rep["held"], [], rep)
        self.assertFalse(self.wt.exists())
        self.assertFalse(self.branch_exists("feat/x"))

    def test_clean_opt_in_holds_submodule_with_detached_unpushed_reflog_commit(self):
        self.add_merged_submodule()
        sub = self.wt / "dep"
        orig_head = git(sub, "rev-parse", "HEAD")
        git(sub, "checkout", "-q", "--detach", orig_head)
        self.assertNotEqual(
            subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=sub, env=GIT_ENV, check=False).returncode,
            0,
        )
        (sub / "wip.txt").write_text("unpushed wip\n")
        git(sub, "add", "wip.txt")
        git(sub, "commit", "-qm", "detached unpushed wip")
        wip_sha = git(sub, "rev-parse", "HEAD")
        git(sub, "checkout", "-q", "--detach", orig_head)
        self.assertEqual(git(sub, "branch", "--contains", wip_sha), "")
        self.assertEqual(git(sub, "tag", "--contains", wip_sha), "")
        self.assertEqual(git(sub, "status", "--porcelain", "--ignored"), "")

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(
            any(str(sub) in h and "有未保全提交或无法证明已推送" in h for h in rep["held"]),
            rep,
        )
        self.assertTrue(self.wt.exists())
        self.assertTrue(self.branch_exists("feat/x"))
        self.assertEqual(self.remote_ref("feat/x"), self.head)
        self.assertEqual(git(sub, "cat-file", "-t", wip_sha), "commit")

    def test_clean_opt_in_holds_submodule_with_special_ref_without_reflog(self):
        self.add_merged_submodule()
        sub = self.wt / "dep"
        orig_head = git(sub, "rev-parse", "HEAD")
        git(sub, "checkout", "-q", "--detach", orig_head)
        (sub / "archive.txt").write_text("archived work\n")
        git(sub, "add", "archive.txt")
        git(sub, "commit", "-qm", "special ref commit")
        archived_sha = git(sub, "rev-parse", "HEAD")
        git(sub, "update-ref", "refs/archive/save", archived_sha)
        git(sub, "checkout", "-q", "main")
        git(sub, "reflog", "expire", "--expire=now", "--all")
        self.assertEqual(git(sub, "status", "--porcelain", "--ignored"), "")

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(
            any(str(sub) in h and "有未保全提交或无法证明已推送" in h for h in rep["held"]),
            rep,
        )
        self.assertTrue(self.wt.exists())
        self.assertTrue(self.branch_exists("feat/x"))
        self.assertEqual(self.remote_ref("feat/x"), self.head)

    def test_clean_opt_in_holds_submodule_with_stash_without_reflog(self):
        self.add_merged_submodule()
        sub = self.wt / "dep"
        (sub / "dep.txt").write_text("stashed dirty change\n")
        git(sub, "stash", "push", "-qm", "saved stash")
        stash_sha = git(sub, "rev-parse", "refs/stash")
        git(sub, "reflog", "expire", "--expire=now", "--all")
        self.assertEqual(git(sub, "rev-parse", "refs/stash"), stash_sha)
        self.assertEqual(git(sub, "status", "--porcelain", "--ignored"), "")

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(
            any(str(sub) in h and "有未保全提交或无法证明已推送" in h for h in rep["held"]),
            rep,
        )
        self.assertTrue(self.wt.exists())
        self.assertTrue(self.branch_exists("feat/x"))
        self.assertEqual(self.remote_ref("feat/x"), self.head)

    def test_clean_opt_in_preview_preserves_local_tag_and_holds_when_prune_tags_configured(self):
        self.add_merged_submodule()
        sub = self.wt / "dep"
        orig_head = git(sub, "rev-parse", "HEAD")
        git(sub, "checkout", "-q", "--detach", orig_head)
        (sub / "tagged.txt").write_text("tagged local work\n")
        git(sub, "add", "tagged.txt")
        git(sub, "commit", "-qm", "local tagged commit")
        tagged_sha = git(sub, "rev-parse", "HEAD")
        git(sub, "tag", "local-only", tagged_sha)
        git(sub, "tag", "main", tagged_sha)
        git(sub, "checkout", "-q", "main")
        git(sub, "reflog", "expire", "--expire=now", "--all")
        git(sub, "config", "fetch.pruneTags", "true")
        git(sub, "config", "remote.origin.pruneTags", "true")
        git(sub, "config", "--replace-all", "remote.origin.fetch", "+refs/tags/*:refs/tags/*")
        git(sub, "config", "--add", "remote.origin.fetch", "+refs/heads/*:refs/tags/*")

        for args in (("--allow-submodules",), ("--allow-submodules", "--apply")):
            with self.subTest(args=args):
                proc = self.clean(*args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                rep = json.loads(proc.stdout)[0]
                self.assertEqual(git(sub, "show-ref", "--verify", "--hash", "refs/tags/local-only"), tagged_sha)
                self.assertEqual(git(sub, "show-ref", "--verify", "--hash", "refs/tags/main"), tagged_sha)
                self.assertTrue(
                    any(str(sub) in h and "有未保全提交或无法证明已推送" in h for h in rep["held"]),
                    rep,
                )
                self.assertTrue(self.wt.exists())
                self.assertTrue(self.branch_exists("feat/x"))
                self.assertEqual(self.remote_ref("feat/x"), self.head)

    def test_clean_opt_in_holds_and_attributes_submodule_when_fetch_fails(self):
        self.add_merged_submodule()
        sub = self.wt / "dep"
        git(sub, "config", "remote.origin.uploadpack", "false")

        proc = self.clean("--allow-submodules", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(
            any(str(sub) in h and "刷新远端失败" in h for h in rep["held"]),
            rep,
        )
        self.assertTrue(self.wt.exists())
        self.assertTrue(self.branch_exists("feat/x"))
        self.assertEqual(self.remote_ref("feat/x"), self.head)

    def test_clean_opt_in_does_not_recurse_fetch_into_nested_submodule_before_origin_check(self):
        remote = self.tmp / "dep.git"
        seed = self.tmp / "dep-seed"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(remote))
        git(self.tmp, "clone", "-q", str(remote), str(seed))
        (seed / "dep.txt").write_text("dependency\n")
        git(seed, "add", "dep.txt")
        git(seed, "commit", "-qm", "init dependency")
        git(seed, "push", "-q", "origin", "main")

        sub = self.wt / "dep"
        git(self.wt, "clone", "-q", str(remote), str(sub))
        nested_origin = sub / ".git" / "nested-origin.git"
        nested_seed = self.tmp / "nested-seed"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(nested_origin))
        git(self.tmp, "clone", "-q", str(nested_origin), str(nested_seed))
        (nested_seed / "n.txt").write_text("nested\n")
        git(nested_seed, "add", "n.txt")
        git(nested_seed, "commit", "-qm", "init nested")
        git(nested_seed, "push", "-q", "origin", "main")

        nested = sub / "nested"
        git(sub, "clone", "-q", str(nested_origin), str(nested))
        git(sub, "submodule", "add", "-q", str(nested_origin), "nested")
        git(sub, "commit", "-qm", "add nested submodule")
        git(sub, "push", "-q", "origin", "main")
        git(sub, "config", "fetch.recurseSubmodules", "true")

        git(nested_seed, "checkout", "-qb", "marker")
        (nested_seed / "m.txt").write_text("marker\n")
        git(nested_seed, "add", "m.txt")
        git(nested_seed, "commit", "-qm", "marker branch")
        git(nested_seed, "push", "-q", "origin", "marker")

        git(self.wt, "submodule", "add", "-q", str(remote), "dep")
        git(self.wt, "commit", "-qm", "add dependency with nested submodule")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.merge_feat_to_remote_main()
        self.assertEqual(
            subprocess.run(
                ["git", "show-ref", "refs/remotes/origin/marker"], cwd=nested, env=GIT_ENV, check=False
            ).returncode,
            1,
        )

        proc = self.clean("--allow-submodules")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(any("子模块本地 origin 不是独立备份" in h for h in rep["held"]), rep)
        self.assertEqual(
            subprocess.run(
                ["git", "show-ref", "refs/remotes/origin/marker"], cwd=nested, env=GIT_ENV, check=False
            ).returncode,
            1,
        )

    def test_clean_task_only_removes_requested_merged_branch_and_worktree(self):
        self.merge_feat_to_remote_main()
        side_wt = self.tmp / "wt-side"
        git(self.main, "worktree", "add", "-q", "-b", "feat/side", str(side_wt), self.head)
        git(self.main, "branch", "feat/branch-only", self.head)
        git(self.main, "push", "-q", "origin", "feat/side", "feat/branch-only")

        proc = self.clean("--task", "feat/x", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertFalse(self.wt.exists())
        self.assertFalse(self.branch_exists("feat/x"))
        self.assertIsNone(self.remote_ref("feat/x"))
        self.assertEqual(git(side_wt, "branch", "--show-current"), "feat/side")
        for branch in ("feat/side", "feat/branch-only"):
            self.assertEqual(git(self.main, "rev-parse", f"refs/heads/{branch}"), self.head)
            self.assertEqual(self.remote_ref(branch), self.head)
            self.assertFalse(any(branch in note for note in rep["actions"] + rep["held"]), rep)
        self.assertFalse(any(str(side_wt) in note for note in rep["actions"] + rep["held"]), rep)

    def test_clean_dry_run_lists_but_deletes_nothing(self):
        self.merge_feat_to_remote_main()
        base_before = git(self.main, "rev-parse", "main")
        proc = self.clean()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertFalse(rep["apply"])
        self.assertTrue(any("将删除 worktree" in a for a in rep["actions"]), rep["actions"])
        self.assertTrue(self.wt.exists())
        self.assertTrue(self.branch_exists("feat/x"))
        self.assertEqual(self.remote_ref("feat/x"), self.head)
        self.assertEqual(git(self.main, "rev-parse", "main"), base_before, "dry-run 不得动基线")

    def test_clean_apply_removes_merged_and_fastforwards_base(self):
        self.merge_feat_to_remote_main()
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(rep["apply"])
        self.assertFalse(self.wt.exists(), "已合并干净 worktree 应删除")
        self.assertFalse(self.branch_exists("feat/x"))
        self.assertIsNone(self.remote_ref("feat/x"))
        self.assertEqual(git(self.main, "rev-parse", "main"), self.head, "基线应快进")
        self.assertIn("快进", rep["main"])

    def test_clean_holds_dirty_worktree(self):
        self.merge_feat_to_remote_main()
        (self.wt / "c.txt").write_text("c\n")
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(self.wt.exists())
        self.assertTrue(self.branch_exists("feat/x"))
        self.assertTrue(any(str(self.wt) in h for h in rep["held"]), rep["held"])

    def test_clean_holds_untracked_worktree(self):
        self.merge_feat_to_remote_main()
        (self.wt / "untracked.txt").write_text("u\n")
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.wt.exists(), "含未跟踪文件的 worktree 不得删除")
        self.assertTrue(any(str(self.wt) in h for h in json.loads(proc.stdout)[0]["held"]))

    def test_clean_holds_unmerged(self):
        proc = self.clean("--apply")  # setUp：feat/x 有 1 个未合并提交
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(self.wt.exists())
        self.assertTrue(self.branch_exists("feat/x"))
        self.assertTrue(any("未合并" in h for h in rep["held"]), rep["held"])
        self.assertEqual(rep["actions"], [])

    def test_clean_holds_occupied_worktree(self):
        self.merge_feat_to_remote_main()
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=self.wt)
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(self.wt.exists(), "进程占用的 worktree 不得删除")
        self.assertTrue(any("进程占用" in h for h in rep["held"]), rep["held"])

    def test_clean_branch_only_merged_deleted(self):
        git(self.main, "branch", "old/merged", "main")
        git(self.main, "push", "-q", "origin", "old/merged")
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.branch_exists("old/merged"))
        self.assertIsNone(self.remote_ref("old/merged"))
        self.assertTrue(self.wt.exists(), "未合并的 feat/x 不动")

    def test_clean_remote_advanced_keeps_remote(self):
        self.merge_feat_to_remote_main()
        other = self.tmp / "advancer-feat"
        git(self.tmp, "clone", "-q", str(self.remote), str(other))
        git(other, "checkout", "-q", "-b", "adv", "origin/feat/x")
        (other / "z.txt").write_text("z\n")
        git(other, "add", "z.txt")
        git(other, "commit", "-q", "-m", "later")
        git(other, "push", "-q", "origin", "adv:refs/heads/feat/x")
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.wt.exists())
        self.assertFalse(self.branch_exists("feat/x"), "本地仍停在已合并 head 应删")
        self.assertIsNotNone(self.remote_ref("feat/x"), "已推进的远端分支不得删除")

    def test_clean_never_touches_main_or_longlived(self):
        git(self.main, "branch", "master", "main")
        self.merge_feat_to_remote_main()
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(self.branch_exists("master"))
        self.assertTrue((self.main / "a.txt").exists())
        self.assertFalse(any("master" in a for a in rep["actions"]), rep["actions"])

    def test_clean_detached_clean_worktree_removed(self):
        wt_d = self.tmp / "wt-detached"
        git(self.main, "worktree", "add", "-q", "--detach", str(wt_d), "main")
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(wt_d.exists(), "干净且无独有提交的 detached worktree 应删除")
        self.assertTrue(self.wt.exists(), "未合并的 feat/x 不动")

    def test_clean_prunes_stale_registration(self):
        wt_gone = self.tmp / "wt-gone"
        git(self.main, "worktree", "add", "-q", "--detach", str(wt_gone), "main")
        shutil.rmtree(wt_gone)
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertNotIn(str(wt_gone), git(self.main, "worktree", "list"))
        self.assertTrue(any("prune" in a for a in rep["actions"]), rep["actions"])

    # ---------- B6：改名推送 + squash 合入，按 head OID 兜底识别 ----------

    def simulate_rename_squash_merge(self, target_base="main", cross_repo=False, head_name="bot/x"):
        """改名推送 + squash 合入的完整现场，返回远端基线上的 squash 提交 SHA。

        本地 feat/x 推成远端 bot/x（本地分支名查不到 PR）；在远端 target_base 上造一个内容相同
        但 SHA 不同的 squash 提交，使 feat/x 的 head 不再是 origin/<target_base> 的祖先（否则
        祖先判定命中，走不到 PR 查询）；注入 MERGED PR：headRefName=<head_name>、headRefOid
        仍是本地 self.head、mergeCommit 为 None。GitHub 的 squash 合并确实会写 mergeCommit，
        但识别不依赖它，None 顺带守住「不能靠 mergeCommit 取巧」。
        """
        git(self.main, "push", "-q", "origin", f"{self.head}:refs/heads/{head_name}")
        if self.remote_ref(target_base) is None:
            git(self.main, "push", "-q", "origin", f"origin/main:refs/heads/{target_base}")
        other = self.tmp / "squasher"
        git(self.tmp, "clone", "-q", str(self.remote), str(other))
        git(other, "checkout", "-q", "-B", "squash-work", f"origin/{target_base}")
        (other / "b.txt").write_text("b\n")  # 与 feat/x 相同的内容，但提交信息不同 → SHA 必不同
        git(other, "add", "b.txt")
        git(other, "commit", "-q", "-m", "feat: add b (#1)")
        squash_sha = git(other, "rev-parse", "HEAD")
        git(other, "push", "-q", "origin", f"squash-work:refs/heads/{target_base}")
        self.assertNotEqual(squash_sha, self.head, "夹具前提：squash 提交与原提交 SHA 必须不同")
        pr = {"number": 1, "url": "https://example.invalid/pull/1", "state": "MERGED",
              "headRefName": head_name, "headRefOid": self.head, "baseRefName": target_base,
              "isDraft": False, "mergeStateStatus": "CLEAN", "mergeCommit": None}
        if cross_repo:
            pr["isCrossRepository"] = True
        self.gh_state(prs=[pr])
        return squash_sha

    def census_items(self, *extra):
        proc = self.cli("census", "--json", *extra, str(self.main), cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return {i["branch"]: i["state"] for i in json.loads(proc.stdout)[0]["items"]}

    def fallback_list_calls(self):
        return [c for c in json.loads(self.state.read_text())["calls"]
                if c[:2] == ["pr", "list"] and "--head" not in c]

    def test_B6_rename_push_squash_merged_census_reports_cleanable(self):
        """B6-1：改名推送 + squash 合入 main → census 报 worktree「已合并且干净，可清理」、
        停在同一 head 的独立本地分支报「已合并，可删除」。能抓住：只按本地分支名查 PR 的实现。"""
        self.simulate_rename_squash_merge()
        git(self.main, "branch", "side", self.head)
        items = self.census_items()
        self.assertEqual(items["feat/x"], "已合并且干净，可清理")
        self.assertEqual(items["side"], "已合并，可删除")

    def test_B6_clean_apply_removes_rename_push_squash_merged(self):
        """B6-2：同场景端到端：clean --apply 真正删除 worktree 与本地分支（JSON actions + git 回读）。
        能抓住：census 判对但清理链路仍漏掉的回归。"""
        self.simulate_rename_squash_merge()
        proc = self.clean("--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)[0]
        self.assertTrue(any("已删除 worktree" in a for a in rep["actions"]), rep["actions"])
        self.assertTrue(any("已删除本地分支 feat/x" in a for a in rep["actions"]), rep["actions"])
        self.assertFalse(self.wt.exists())
        self.assertFalse(self.branch_exists("feat/x"))

    def test_B6_rename_push_squash_merged_into_other_base_stays_unmerged(self):
        """B6-3：改名推送且 OID 匹配，但 PR 合入的是 release（其他基线）→ 仍判未合并/进行中。
        能抓住：兜底只按 headRefOid 匹配、不回查 baseRefName 的实现。"""
        self.simulate_rename_squash_merge(target_base="release")
        git(self.main, "branch", "side", self.head)
        items = self.census_items()
        self.assertIn("进行中", items["feat/x"])
        self.assertEqual(items["side"], "未合并")

    def test_B6_cross_repository_pr_not_counted(self):
        """B6-4：isCrossRepository=True 的 PR 即使 headRefOid 与 base 都匹配也不得计入。
        能抓住：兜底丢掉跨仓排除的实现（他人 fork 的同名分支撞 SHA 会误判已合并）。"""
        self.simulate_rename_squash_merge(cross_repo=True)
        git(self.main, "branch", "side", self.head)
        items = self.census_items()
        self.assertIn("进行中", items["feat/x"])
        self.assertEqual(items["side"], "未合并")

    def test_B6_fallback_query_failure_reports_unmerged_without_crash(self):
        """B6-5：按名查不到后兜底查询本身失败 → 按未合并报，census 退出码 0 不崩。
        断言兜底查询确实发出且失败，防止通过没走到兜底而假绿。"""
        self.simulate_rename_squash_merge()
        self.gh_state(fail_fallback_list=True)
        items = self.census_items()
        self.assertIn("进行中", items["feat/x"])
        self.assertTrue(self.fallback_list_calls(), "兜底查询没有发出，用例前提不成立")

    def test_B6_no_gh_ignores_rename_push_pr_record(self):
        """B6-6：--no-gh 时即使有匹配的改名 PR 记录也判未合并。
        能抓住：--no-gh 只关按名查询、仍走兜底的实现。"""
        self.simulate_rename_squash_merge()
        git(self.main, "branch", "side", self.head)
        items = self.census_items("--no-gh")
        self.assertIn("进行中", items["feat/x"])
        self.assertEqual(items["side"], "未合并")


class CensusRootsCase(unittest.TestCase):
    """census --roots 的行为契约：发现规则（.git 是目录才算主仓、找到即停、符号链接不跟随、
    不可读/不存在静默跳过、同层按名排序 DFS）、深度上限（根=0 层，探到第 4 层）、
    与位置参数合并（位置在前、仅 --roots 为空不回退 .）、按 realpath 去重。全部走真实 CLI。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def make_repo(self, path):
        path.mkdir(parents=True)
        git(path, "init", "-q", "-b", "main")
        (path / "f.txt").write_text("x\n")
        git(path, "add", "f.txt")
        git(path, "commit", "-q", "-m", "init")
        return path

    def census(self, *args, cwd=None):
        """跑 census --no-gh --json，返回各报告 repo 的 resolve 后路径（顺序即报告顺序）。"""
        proc = subprocess.run([sys.executable, str(TOOL), "census", "--no-gh", "--json", *args],
                              cwd=cwd or self.tmp, env=GIT_ENV, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [Path(r["repo"]).resolve() for r in json.loads(proc.stdout)]

    def test_roots_finds_repos_sorted_dfs_and_skips_linked_worktree(self):
        """发现规则：子目录里的主仓与浅层主仓都列出（同层按名排序 DFS，深的 a-sub 先报告）；
        .git 是文件的 linked worktree 不单列。能抓住：把 .git 文件当主仓、不按名排序或按浅层优先。"""
        root = self.tmp / "root"
        repo_z = self.make_repo(root / "repo-z")
        repo_b = self.make_repo(root / "a-sub" / "inner" / "repo-b")
        wt_z = root / "wt-z"
        git(repo_z, "worktree", "add", "-q", "--detach", str(wt_z))
        self.assertTrue((wt_z / ".git").is_file(), "夹具前提：linked worktree 的 .git 必须是文件")
        self.assertEqual(self.census("--roots", str(root)),
                         [repo_b.resolve(), repo_z.resolve()])

    def test_roots_does_not_descend_into_discovered_repo(self):
        """找到主仓即停：主仓内部嵌套的真仓不被发现。能抓住：发现后继续下探的实现。"""
        root = self.tmp / "root"
        repo = self.make_repo(root / "repo-a")
        self.make_repo(repo / "sub" / "nested-repo")
        self.assertEqual(self.census("--roots", str(root)), [repo.resolve()])

    def test_depth_limit_includes_level4_excludes_level5(self):
        """深度边界：根=0 层，第 4 层的仓要发现，第 5 层的不发现。能抓住：>= 与 > 写反的 off-by-one。"""
        root = self.tmp / "root"
        at4 = self.make_repo(root / "d1" / "d2" / "d3" / "repo-at-4")
        self.make_repo(root / "e1" / "e2" / "e3" / "e4" / "repo-at-5")
        self.assertEqual(self.census("--roots", str(root)), [at4.resolve()])

    def test_root_itself_is_depth0_candidate(self):
        """根目录自身是主仓（第 0 层候选）也要被发现，且不再下探。能抓住：不检查根自身的实现。"""
        root = self.tmp / "root"
        self.make_repo(root)
        self.make_repo(root / "inner" / "nested-repo")
        self.assertEqual(self.census("--roots", str(root)), [root.resolve()])

    def test_positional_overlapping_roots_reported_once_positional_first(self):
        """合并与去重：同一仓经位置参数与 --roots 双重传入只盘一次，位置参数在前决定顺序。
        位置参数 repo-b 按名字排在 repo-a 之后，顺序断言因此能区分「roots 在前」的错误实现。"""
        root = self.tmp / "root"
        repo_a = self.make_repo(root / "repo-a")
        repo_b = self.make_repo(root / "repo-b")
        self.assertEqual(self.census(str(root / "repo-b"), "--roots", str(root)),
                         [repo_b.resolve(), repo_a.resolve()])

    def test_dedup_uses_realpath_not_literal_path(self):
        """去重按 realpath：位置参数经符号链接指向 repo-a，与 --roots 发现的 repo-a 只盘一次。
        能抓住：按输入字符串去重的实现（会出 3 份报告）。"""
        root = self.tmp / "root"
        repo_a = self.make_repo(root / "repo-a")
        repo_b = self.make_repo(root / "repo-b")
        alias = self.tmp / "alias-to-repo-a"
        alias.symlink_to(repo_a)
        self.assertEqual(self.census(str(alias), "--roots", str(root)),
                         [repo_a.resolve(), repo_b.resolve()])

    def test_empty_roots_result_does_not_fall_back_to_cwd(self):
        """仅给 --roots 且一个仓都没发现时输出空集，不回退当前目录。cwd 特意放在真仓里：
        回退实现会产生 1 份报告而被抓住。"""
        empty_root = self.tmp / "empty-root"
        empty_root.mkdir()
        cwd_repo = self.make_repo(self.tmp / "cwd-repo")
        self.assertEqual(self.census("--roots", str(empty_root), cwd=cwd_repo), [])

    def test_neither_repos_nor_roots_defaults_to_cwd(self):
        """位置参数与 --roots 都未给时才默认当前目录。"""
        cwd_repo = self.make_repo(self.tmp / "cwd-repo")
        self.assertEqual(self.census(cwd=cwd_repo), [cwd_repo.resolve()])

    def test_nonexistent_root_silently_skipped(self):
        """不存在的根目录静默跳过：退出码 0、输出空集。能抓住：不兜 OSError 直接崩溃的实现。"""
        self.assertEqual(self.census("--roots", str(self.tmp / "no-such-dir")), [])

    def test_unreadable_dir_skipped_and_discovery_continues(self):
        """不可读目录静默跳过且发现继续：blocked 按名排在 repo-a 之前先碰壁，repo-a 仍要找到。
        能抓住：遇错中止整个遍历的实现。root 用户造不出不可读目录，跳过。"""
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root 不受权限位约束，造不出不可读目录")
        root = self.tmp / "root"
        repo_a = self.make_repo(root / "repo-a")
        blocked = root / "blocked"
        blocked.mkdir()
        blocked.chmod(0)
        self.addCleanup(blocked.chmod, 0o700)  # 先于 rmtree 执行（LIFO），否则清理失败
        self.assertEqual(self.census("--roots", str(root)), [repo_a.resolve()])

    def test_symlinked_directory_not_followed(self):
        """符号链接目录不跟随：链接指向 root 之外、且目标里的仓无法经真实路径发现，
        避免 realpath 去重把「跟随了符号链接」的错误掩盖掉。能抓住：follow_symlinks=True 的实现。"""
        elsewhere = self.tmp / "elsewhere"
        self.make_repo(elsewhere / "repo-x")
        root = self.tmp / "root"
        root.mkdir()
        (root / "link").symlink_to(elsewhere, target_is_directory=True)
        self.assertEqual(self.census("--roots", str(root)), [])


class GhCmdCase(unittest.TestCase):
    """gh_cmd 只有 origin 主机恰好是 github.com 时才加 -R。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = self.tmp / "r"
        git(self.tmp, "init", "-q", str(self.repo))

    def gh_args(self, url):
        git(self.repo, "remote", "add", "origin", url)
        sys.path.insert(0, str(HERE.parent / "scripts"))
        import git_closeout
        return git_closeout.gh_cmd(self.repo)

    def test_github_urls_get_dash_r(self):
        for url in ("git@github.com:o/r", "ssh://git@github.com/o/r", "https://github.com/o/r",
                    "https://user@github.com/o/r", "https://github.com/o/r.git"):
            self.assertEqual(self.gh_args(url), ["gh", "-R", "o/r"], url)
            subprocess.run(["git", "remote", "remove", "origin"], cwd=self.repo,
                           env=GIT_ENV, check=True, capture_output=True)

    def test_non_github_host_gets_no_dash_r(self):
        self.assertEqual(self.gh_args("git@mirror-github.com:o/r"), ["gh"])


if __name__ == "__main__":
    unittest.main()
