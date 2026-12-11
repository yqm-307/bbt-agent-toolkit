"""Public CLI contract, exercised against small, real Git repositories."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


TOOL = Path(__file__).resolve().parents[1] / "change_impact.py"
ROOT_CMAKE = """\
cmake_minimum_required(VERSION 3.16)
project(impact_fixture LANGUAGES C)
enable_testing()
add_library(core_lib STATIC src/core.c)
add_library(adapter_lib STATIC src/adapter.c)
target_link_libraries(adapter_lib PUBLIC core_lib)
add_subdirectory(tests)
"""
TEST_CMAKE = """\
add_executable(core_check core_test.c)
target_link_libraries(core_check PRIVATE core_lib)
add_test(NAME core_check COMMAND core_check)
add_executable(adapter_check adapter_test.c)
target_link_libraries(adapter_check PRIVATE adapter_lib)
add_test(NAME adapter_check COMMAND adapter_check)
"""
RULES = """\
[targets]
test_globs = ["*_check"]
exclude_globs = []

[owners]
"src/core.*" = "core_lib"
"src/adapter.*" = "adapter_lib"
"""


class ChangeImpactCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="change-impact-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "repo"
        self.root.mkdir()
        self.rules = self.root.parent / "preset.toml"
        self.rules.write_text(RULES, encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.git("init", "--quiet", "--template=")
        self.write("CMakeLists.txt", ROOT_CMAKE)
        self.write("tests/CMakeLists.txt", TEST_CMAKE)
        for lib in ("core", "adapter"):
            self.write(f"src/{lib}.c", f"int {lib}(void) {{ return 0; }}\n")
            self.write(f"tests/{lib}_test.c", f"int {lib}(void);\nint main(void) {{ return {lib}(); }}\n")
        self.commit("fixture base")
        self.git("tag", "fixture-base")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(self, *args):
        result = subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, message):
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", message)
        return self.git("rev-parse", "HEAD")

    def run_cli(self, head, *, base="fixture-base", mode="test", fmt="json"):
        self.assertTrue(TOOL.is_file(), f"Missing public CLI: {TOOL}")
        return subprocess.run(
            [sys.executable, str(TOOL), "--root", str(self.root), "--base", base,
             "--head", head, "--rules", str(self.rules), "--mode", mode, "--format", fmt],
            cwd=self.root.parent, env=self.env, capture_output=True, text=True, timeout=10,
        )

    def report(self, head, *, base="fixture-base", mode="test"):
        result = self.run_cli(head, base=base, mode=mode)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["base"], self.git("rev-parse", base))
        self.assertEqual(report["head"], self.git("rev-parse", head))
        for field in ("changed_files", "modules", "gaps"):
            self.assertIsInstance(report[field], list, field)
        modules = {}
        for module in report["modules"]:
            target = module["target"]
            self.assertIsInstance(target, str)
            self.assertNotIn(target, modules, "duplicate module row")
            for field in ("direct_consumers", "direct_tests", "downstream_tests", "changed_files"):
                self.assertIsInstance(module[field], list, field)
                for item in module[field]:
                    self.assertIsInstance(item, str, field)
            modules[target] = module
        return report, modules

    def test_core_reaches_adapter_tests_without_counting_tests_as_consumers(self):
        self.write("src/core.c", "int core(void) { return 1; }\n")
        self.commit("change core")
        self.git("tag", "candidate")

        report, modules = self.report("candidate")
        self.assertCountEqual(report["changed_files"], ["src/core.c"])
        core = modules["core_lib"]
        self.assertCountEqual(core["changed_files"], ["src/core.c"])
        self.assertCountEqual(core["direct_consumers"], ["adapter_lib"])
        self.assertCountEqual(core["direct_tests"], ["core_check"])
        self.assertIn("adapter_check", core["downstream_tests"])

    def test_leaf_change_does_not_expand_to_upstream(self):
        self.write("src/adapter.c", "int adapter(void) { return 1; }\n")
        head = self.commit("change adapter only")

        report, modules = self.report(head, mode="review")
        self.assertCountEqual(report["changed_files"], ["src/adapter.c"])
        self.assertNotIn("core_lib", modules)
        leaf = modules["adapter_lib"]
        self.assertEqual(leaf["direct_consumers"], [])
        self.assertCountEqual(leaf["direct_tests"], ["adapter_check"])
        self.assertNotIn("core_check", leaf["downstream_tests"])

    def test_configured_include_and_project_relative_subdirectory_keep_reachability(self):
        self.write("CMakeLists.txt", """\
cmake_minimum_required(VERSION 3.16)
project(impact_fixture LANGUAGES C)
option(BUILD_COMPONENT "Build the fixture component" ON)
if(BUILD_COMPONENT)
    enable_testing()
    include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/Component.cmake")
    add_subdirectory(tests)
endif()
""")
        self.write("cmake/Component.cmake", 'add_subdirectory("${PROJECT_SOURCE_DIR}/src")\n')
        self.write("src/CMakeLists.txt", """\
add_library(core_lib STATIC core.c)
add_library(adapter_lib STATIC adapter.c)
target_link_libraries(adapter_lib PUBLIC core_lib)
""")
        base = self.commit("declare the component through its CMake module")
        self.write("src/core.c", "int core(void) { return 1; }\n")
        head = self.commit("change core under the configured component")

        report, modules = self.report(head, base=base)
        self.assertEqual(report["changed_files"], ["src/core.c"])
        core = modules["core_lib"]
        self.assertEqual(core["changed_files"], ["src/core.c"])
        self.assertEqual(
            (core["direct_consumers"], core["direct_tests"], core["downstream_tests"]),
            (["adapter_lib"], ["core_check"], ["adapter_check"]),
        )

    def test_review_markdown_identifies_the_changed_module(self):
        self.write("src/adapter.c", "int adapter(void) { return 1; }\n")
        head = self.commit("change adapter only")

        result = self.run_cli(head, mode="review", fmt="markdown")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("adapter_lib", result.stdout)
        self.assertFalse(result.stdout.lstrip().startswith("{"), "returned JSON for Markdown")

    def test_unmapped_change_is_reported_as_a_gap(self):
        self.write("src/unmapped.c", "int unmapped(void) { return 1; }\n")
        head = self.commit("add unmapped source")

        report, _ = self.report(head)
        self.assertIn("src/unmapped.c", report["changed_files"])
        self.assertIn("src/unmapped.c", [gap["location"] for gap in report["gaps"]])

    def test_unresolved_link_is_not_reported_as_known_zero(self):
        self.write("CMakeLists.txt", ROOT_CMAKE.replace("PUBLIC core_lib", "PUBLIC ${SELECTED_CORE}"))
        self.commit("make link depend on a CMake configure-time option")
        self.git("tag", "dynamic-base")
        self.write("src/core.c", "int core(void) { return 1; }\n")
        head = self.commit("change core under the unresolved graph")

        report, modules = self.report(head, base="dynamic-base")
        self.assertCountEqual(report["changed_files"], ["src/core.c"])
        self.assertIn("core_lib", modules)
        self.assertTrue(
            any(gap["location"].startswith("CMakeLists.txt") for gap in report["gaps"]),
            f"unresolved link lacked a localized gap: {report['gaps']}",
        )

    def test_requested_head_supplies_both_diff_and_graph_not_dirty_checkout(self):
        disconnected = ROOT_CMAKE.replace("target_link_libraries(adapter_lib PUBLIC core_lib)\n", "")
        self.write("CMakeLists.txt", disconnected)
        self.commit("base without the adapter link")
        self.git("tag", "disconnected-base")
        self.write("CMakeLists.txt", ROOT_CMAKE)
        self.write("src/core.c", "int core(void) { return 1; }\n")
        head = self.commit("selected candidate")
        self.write("src/adapter.c", "int adapter(void) { return 2; }\n")
        self.write("CMakeLists.txt", disconnected)
        self.commit("different checked-out HEAD")
        self.write("CMakeLists.txt", disconnected + "# dirty checkout\n")
        self.write("src/local_only.c", "int local_only(void) { return 0; }\n")

        report, modules = self.report(head, base="disconnected-base")
        self.assertCountEqual(report["changed_files"], ["CMakeLists.txt", "src/core.c"])
        self.assertCountEqual(modules["core_lib"]["direct_consumers"], ["adapter_lib"])
        self.assertIn("adapter_check", modules["core_lib"]["downstream_tests"])

    def test_invalid_revision_cannot_succeed(self):
        for base, head in (("missing-base", "HEAD"), ("fixture-base", "missing-head")):
            with self.subTest(base=base, head=head):
                result = self.run_cli(head, base=base)
                self.assertGreater(result.returncode, 0, result.stdout or result.stderr)
                self.assertTrue(result.stderr.strip(), "missing revision diagnostic")
                self.assertFalse(result.stdout.strip(), "emitted a report for an invalid revision")
