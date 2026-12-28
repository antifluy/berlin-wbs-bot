"""Workflow files parse as YAML and have valid job/step structure."""
import unittest

import yaml

from support import ROOT

WF = ROOT / ".github" / "workflows"


class WorkflowYamlTests(unittest.TestCase):
    def files(self):
        return sorted(WF.glob("*.yml"))

    def test_expected_workflows_exist(self):
        self.assertEqual({p.name for p in self.files()},
                         {"flatbot.yml", "tests.yml", "watchdog.yml",
                          "probe.yml"})

    def test_every_workflow_parses_and_has_jobs(self):
        for path in self.files():
            with self.subTest(workflow=path.name):
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertIsInstance(data, dict)
                jobs = data.get("jobs")
                self.assertIsInstance(jobs, dict)
                self.assertTrue(jobs)
                for job_name, job in jobs.items():
                    self.assertIsInstance(job, dict, job_name)
                    self.assertIn("runs-on", job, job_name)
                    steps = job.get("steps")
                    self.assertIsInstance(steps, list, job_name)
                    self.assertTrue(steps, job_name)
                    for step in steps:
                        self.assertIsInstance(step, dict)
                        self.assertTrue(step.get("uses") or step.get("run"), step)

    def test_every_workflow_has_manual_trigger(self):
        for path in self.files():
            with self.subTest(workflow=path.name):
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                # PyYAML reads the bare key `on:` as boolean True (YAML 1.1).
                triggers = data.get("on", data.get(True))
                self.assertIsInstance(triggers, dict)
                self.assertIn("workflow_dispatch", triggers)

    def test_no_hardcoded_secrets(self):
        for path in self.files():
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("ghp_", text)
            if path.name in ("flatbot.yml", "watchdog.yml"):
                self.assertIn("${{ secrets.", text)


if __name__ == "__main__":
    unittest.main()
