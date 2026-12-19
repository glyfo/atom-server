"""The node asks Windows not to suspend it while the server runs."""

import unittest
from unittest.mock import Mock

from atom_server import power


class PowerTest(unittest.TestCase):
    def test_the_server_asks_for_the_system_to_be_required_and_lets_go_when_it_ends(self) -> None:
        kernel = Mock()
        kernel.SetThreadExecutionState.return_value = 0x80000000  # the previous state: a non-zero value means the call worked
        self.assertTrue(power.keep_awake(kernel))
        kernel.SetThreadExecutionState.assert_called_with(power.ES_CONTINUOUS | power.ES_SYSTEM_REQUIRED)
        self.assertTrue(power.status()["keep_awake"])
        power.release(kernel)
        kernel.SetThreadExecutionState.assert_called_with(power.ES_CONTINUOUS)  # no ES_SYSTEM_REQUIRED any more: Windows may suspend again
        self.assertFalse(power.status()["keep_awake"])

    def test_a_refusal_of_windows_is_reported_and_not_hidden(self) -> None:
        kernel = Mock()
        kernel.SetThreadExecutionState.return_value = 0
        self.assertFalse(power.keep_awake(kernel))
        self.assertEqual("Windows refused the request", power.status()["reason"])
        power.release(kernel)
        kernel.SetThreadExecutionState.assert_called_once()  # nothing was held, nothing is released

    def test_where_it_does_not_apply_it_says_so(self) -> None:
        from unittest.mock import patch
        with patch.object(power.sys, "platform", "darwin"):
            self.assertFalse(power.keep_awake())
        self.assertIn("not applicable", power.status()["reason"])


if __name__ == "__main__":
    unittest.main()
