"""A missing model key is named in the server log, never in the chat."""

import types
import unittest

from api.answer_trust import describe_answer_failure, describe_model_switch

ModelConfigurationError = type("ModelConfigurationError", (RuntimeError,), {})
SECRET = "nvapi-test-value"


class ConfigurationFailureMessageTests(unittest.TestCase):
    def check(self, described, logs):
        self.assertEqual(described["reason"], "not_configured")
        self.assertIn("not available on this server right now", described["message"])
        for detail in ("API key", "NVIDIA", "configured", SECRET):
            self.assertNotIn(detail, described["message"])
        logged = "\n".join(logs.output)
        self.assertIn("no NVIDIA API key is configured", logged)
        self.assertNotIn(SECRET, logged)

    def test_answer_failure_is_neutral_and_logged(self):
        with self.assertLogs("api.answer_trust", "ERROR") as logs:
            described = describe_answer_failure(ModelConfigurationError(SECRET), "fast")
        self.check(described, logs)

    def test_model_switch_is_neutral_and_logged(self):
        marker = types.SimpleNamespace(profile="detailed", error=ModelConfigurationError(SECRET))
        with self.assertLogs("api.answer_trust", "ERROR") as logs:
            described = describe_model_switch(marker, "fast")
        self.check(described, logs)


if __name__ == "__main__":
    unittest.main()
