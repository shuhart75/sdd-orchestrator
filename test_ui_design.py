"""Layout guidance reaches planning/execution/review without hardcoded styling."""
import unittest
from unittest.mock import patch

import browser_workflow
import test_controller as fixtures
import ui_design
from workspace import snapshot


class ProjectDesignTests(unittest.TestCase):
    setUp = fixtures.ControllerE2E.setUp
    task = fixtures.ControllerE2E.task

    def test_context_delivers_project_rules_without_mutating_saved_inputs(self):
        before = snapshot(self.runner.main)
        for role in ('execute', 'review'):
            with self.subTest(role=role):
                context = self.runner.context(role)
                self.assertIn(ui_design.CONTEXT, context)
                self.assertEqual(ui_design.REVIEW in context, role == 'review')
                self.assertNotIn('FRONTEND CORPORATE STANDARDS', context)
                self.assertNotIn('1200-1400px', context)
                self.assertNotIn('padding:48px 64px', context)
        self.assertEqual(snapshot(self.runner.main), before)

    def test_planner_gets_discovery_and_verification_without_new_gates(self):
        with patch.object(self.runner, 'require_preflight'), \
                patch('planning_cycle.run_plan', return_value='captured') as plan:
            self.assertEqual(self.runner.plan(), 'captured')
        prompt = plan.call_args.args[1]
        self.assertIn('For UI tasks, assign discovery', prompt)
        self.assertIn('do not invent corporate dimensions or new approval gates', prompt)

    def test_guidance_preserves_scope_uncertainty_and_evidence_boundaries(self):
        for phrase in ('only when the assigned work affects UI', 'semantic spacing tokens',
                       'explicitly label its choices as assumptions', 'within declared ownership',
                       'Reuse this basis on continuation', 'Missing guidance alone is not a reason to block',
                       'do not browse other runs'):
            self.assertIn(phrase, ui_design.CONTEXT)
        for phrase in ('Personal aesthetic preferences', 'do not demand implemented screens',
                       'do not claim visual acceptance', 'downstream proof',
                       'Do not launch a browser or modify files'):
            self.assertIn(phrase, ui_design.REVIEW)
        self.assertIn('recorded project\nlayout basis', browser_workflow.INSTRUCTIONS)


if __name__ == '__main__':
    unittest.main()
