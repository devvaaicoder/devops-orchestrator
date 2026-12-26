import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import ops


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


if __name__ == "__main__":
    unittest.main()
