"""Unit tests for the launcher helpers that do not need the Linux toolchain.

Run from the Error Collection directory (macOS or Linux):

    python3 -m unittest discover -s tests/unit -v
"""

import os
import tempfile
import unittest

import helpers
from helpers import FIXTURE_NSR

import run_experiment  # helpers puts rlc_monitor on sys.path


class LauncherHelperTests(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rlc-monitor-launcher-")

    def tearDown(self):
        helpers.remove_tree(self.root)

    def test_example_project_is_assembled_like_a_generated_project(self):
        project = os.path.join(self.root, "project")
        run_experiment.assemble_example_project(FIXTURE_NSR, project)
        files = sorted(os.path.relpath(os.path.join(directory, name), project)
                       for directory, _, names in os.walk(project) for name in names)
        self.assertEqual(files, sorted([
            "CMakeLists.txt", "environment.yml", os.path.join("cmake", "rulebook_game.cmake"),
            "game.rl", "game_fuzz.rl", "game_main.rl", "game_test.rl",
            os.path.join("traces", "game1.trace.txt"), os.path.join("traces", "game1.expected.txt"),
        ]))
        self.assertEqual(
            helpers.read_bytes(os.path.join(project, "traces", "game1.trace.txt")),
            helpers.read_bytes(os.path.join(FIXTURE_NSR, "examples", "kuhn_poker", "traces",
                                            "game1.txt")))

    def test_experiment_ids_are_allocated_in_sequence(self):
        os.mkdir(os.path.join(self.root, "experiment_0"))
        os.mkdir(os.path.join(self.root, "unassigned"))
        self.assertEqual(run_experiment.allocate_experiment_id(self.root), "experiment_001")
        self.assertEqual(run_experiment.allocate_experiment_id(self.root), "experiment_002")
        os.mkdir(os.path.join(self.root, "experiment_041"))
        self.assertEqual(run_experiment.allocate_experiment_id(self.root), "experiment_042")
        for name in ("experiment_001", "experiment_002", "experiment_042"):
            self.assertTrue(os.path.isdir(os.path.join(self.root, name)))

    def test_call_sites_are_classified(self):
        classify = run_experiment.classify_call_site
        self.assertEqual(classify({"arguments": ["/p/game_main.rl", "--clang=c", "-g", "-o", "g"]}),
                         "game_build")
        self.assertEqual(classify({"arguments": ["/p/game_fuzz.rl", "-i", "/p", "-g", "--fuzzer",
                                                 "--compile", "--ir"]}), "fuzzer_ir")
        for tool, site in (("rlc-test", "rlc_test"), ("rlc-action", "rlc_action"),
                           ("rlc-random", "rlc_random")):
            self.assertEqual(classify({"arguments": ["game.rl", "--python"],
                                       "parent_cmdline": ["/c/bin/python3", "/c/bin/" + tool]}),
                             site)
        self.assertEqual(classify({"arguments": ["--version"], "parent_cmdline": None}), "other")


if __name__ == "__main__":
    unittest.main()
