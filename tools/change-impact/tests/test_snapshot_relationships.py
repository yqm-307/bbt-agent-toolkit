"""Regression coverage for relationship and object handling across snapshots."""

import unittest

import test_change_impact_cli as fixture


class SnapshotRelationships(unittest.TestCase):
    def setUp(self):
        # Compose the fixture so unittest does not rediscover its tests here.
        self.repo = fixture.ChangeImpactCLI()
        self.addCleanup(self.repo.doCleanups)
        self.repo.setUp()

    def test_head_indirect_test_does_not_keep_its_base_direct_classification(self):
        self.repo.write("tests/CMakeLists.txt", fixture.TEST_CMAKE.replace(
            "target_link_libraries(core_check PRIVATE core_lib)",
            "target_link_libraries(core_check PRIVATE adapter_lib)",
        ))
        self.repo.write("src/core.c", "int core(void) { return 1; }\n")
        head = self.repo.commit("move core check behind adapter")

        report, modules = self.repo.report(head)
        core = modules["core_lib"]
        with self.subTest(field="direct_tests"):
            self.assertNotIn("core_check", core["direct_tests"])
        with self.subTest(field="downstream_tests"):
            self.assertIn("core_check", core["downstream_tests"])
        with self.subTest(field="gaps"):
            self.assertTrue(any(
                gap["code"] == "base_only_relationship"
                and gap["location"] == "core_lib"
                and "core_check" in gap["message"]
                for gap in report["gaps"]
            ), report["gaps"])

    def test_only_the_reachable_unchanged_cmake_blob_is_required(self):
        link = "target_link_libraries(adapter_lib PUBLIC core_lib)\n"
        reachable, unreachable = "cmake/links.cmake", "cmake/unused.cmake"
        self.repo.write(
            "CMakeLists.txt", fixture.ROOT_CMAKE.replace(link, f'include("{reachable}")\n'),
        )
        self.repo.write(reachable, link)
        self.repo.write(unreachable, "# Intentionally not included.\n")
        base = self.repo.commit("track both scripts but include only the links")
        self.repo.write("src/core.c", "int core(void) { return 1; }\n")
        head = self.repo.commit("change core without changing either script")

        intact, modules = self.repo.report(head, base=base)
        self.assertEqual(intact["changed_files"], ["src/core.c"])
        core = modules["core_lib"]
        self.assertEqual(core["direct_consumers"], ["adapter_lib"])
        self.assertEqual(core["direct_tests"], ["core_check"])
        self.assertEqual(core["downstream_tests"], ["adapter_check"])

        for script in (unreachable, reachable):
            with self.subTest(script=script):
                oid = self.repo.git("rev-parse", f"{base}:{script}")
                self.assertEqual(self.repo.git("rev-parse", f"{head}:{script}"), oid)
                # Move just this loose object out of the fixture's own object store.
                obj = self.repo.root / ".git" / "objects" / oid[:2] / oid[2:]
                backup = obj.rename(self.repo.root.parent / oid)
                try:
                    if script == unreachable:
                        report, _ = self.repo.report(head, base=base)
                        self.assertEqual(report, intact)
                    else:
                        result = self.repo.run_cli(head, base=base)
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertTrue(result.stderr.strip(), "missing blob diagnostic")
                        self.assertFalse(result.stdout.strip(), "emitted a successful brief")
                finally:
                    backup.rename(obj)
