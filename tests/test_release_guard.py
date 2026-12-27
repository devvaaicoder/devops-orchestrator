import os
import sys
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import ops
import self_heal


class ReleaseGuardTests(unittest.TestCase):
    def test_stale_legacy_hook_cannot_trigger_release(self):
        cfg = {"render_hook_env": "RENDER_DEPLOY_HOOK_CLUBSNIGHT_9MOI"}
        with patch.dict(os.environ, {"RENDER_DEPLOY_HOOK_CLUBSNIGHT": "old-hook"}, clear=True), \
             patch.object(ops, "run_shell") as shell, \
             patch.object(ops, "op_migrate") as migrate, \
             patch.object(ops, "op_deploy") as deploy:
            ok, msg = ops.op_release("clubsnight-fullstack", cfg, "linux")
            self.assertFalse(ok)
            self.assertIn("RENDER_DEPLOY_HOOK_CLUBSNIGHT_9MOI", msg)
            shell.assert_not_called()
            migrate.assert_not_called()
            deploy.assert_not_called()

    def test_current_explicit_opt_in_and_request_are_both_required(self):
        for cfg in ({}, {"self_heal": {}}, {"self_heal": {"auto_deploy": False}}, {"self_heal": {"auto_deploy": "true"}}):
            self.assertFalse(self_heal.self_heal_auto_deploy_allowed(cfg, True))
        self.assertFalse(self_heal.self_heal_auto_deploy_allowed({"self_heal": {"auto_deploy": True}}))
        self.assertTrue(self_heal.self_heal_auto_deploy_allowed({"self_heal": {"auto_deploy": True}}, True))

    def test_stale_approved_self_heal_cannot_push_main_or_deploy(self):
        calls = []
        def shell(command, *args, **kwargs):
            calls.append(command)
            return 0, ""
        with TemporaryDirectory() as td, \
             patch.object(self_heal, "resolve_repo_path", return_value=Path(td)), \
             patch.object(self_heal, "resolve_wrangler_path", return_value=Path(td)), \
             patch.object(self_heal, "run_shell", side_effect=shell), \
             patch.object(self_heal, "emit_desk"), \
             patch.object(self_heal, "_run_hermes_specialist", return_value=(True, "synthetic")), \
             patch.object(self_heal, "get_changed_files", return_value=["backend/worker.js"]), \
             patch.object(self_heal, "check_protected_and_limits", return_value=(True, "ok")), \
             patch.object(self_heal, "run_quality_gates", return_value=(True, "ok")), \
             patch.object(self_heal, "op_dewa_qc", return_value=(True, "ok")):
            ok, status = self_heal.heal_error_group(
                "clubsnight-fullstack", {"self_heal": {"auto_deploy": False}}, {}, "linux",
                "fixture", "backend", "saka", [{"error_code": "fixture"}], True, lambda text: None,
            )
        self.assertTrue(ok)
        self.assertEqual(status, "pushed_branch")
        self.assertTrue(any(x.startswith("git push -u origin agent/heal-") for x in calls))
        self.assertFalse(any("git merge" in x or "git push origin main" in x or "wrangler deploy" in x for x in calls))


if __name__ == "__main__":
    unittest.main()
