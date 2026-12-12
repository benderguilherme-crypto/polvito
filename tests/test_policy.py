import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import unittest

from policy import CapabilityNotValidatedError, PrivilegeEscalationError, authorize


class PolicyTests(unittest.TestCase):
    def test_unvalidated_capability_refuses_launch(self):
        profile = {
            "id": "writer",
            "adapter": "fake",
            "model": "fake",
            "family": "test",
            "auth_ref": "test",
            "options": {},
            "capabilities": {
                "read_workspace": "validated",
                "write_isolated_workspace": "untested",
            },
        }

        with self.assertRaises(CapabilityNotValidatedError):
            authorize(profile, {"read_workspace", "write_isolated_workspace"})

    def test_request_cannot_exceed_workflow_capabilities(self):
        profile = {
            "id": "writer",
            "adapter": "fake",
            "model": "fake",
            "family": "test",
            "auth_ref": "test",
            "options": {},
            "capabilities": {
                "read_workspace": "validated",
                "write_code": "validated",
            },
        }

        with self.assertRaises(PrivilegeEscalationError):
            authorize(
                profile,
                {"read_workspace"},
                requested_capabilities={"read_workspace", "write_code"},
            )


if __name__ == "__main__":
    unittest.main()
