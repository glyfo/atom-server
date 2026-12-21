"""Why a picture took longer than the last one: the temperature, the clock and the slowdowns of the GPU while the work lasted."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from atom_server import system


class TelemetryTests(unittest.TestCase):
    def test_a_bitmask_of_slowdowns_is_named_and_a_gpu_that_idles_is_not_slowed(self) -> None:
        self.assertEqual([], system.throttle_names(0x1))
        self.assertEqual(["software_power_cap"], system.throttle_names(0x4 | 0x1))
        self.assertEqual(["hardware_thermal_slowdown", "software_thermal_slowdown"], sorted(system.throttle_names(0x20 | 0x40)))

    def test_the_telemetry_of_the_driver_is_read_and_an_older_name_of_the_field_is_tried(self) -> None:
        answers = iter([(2, ""), (0, "78, 61.20, 1425, 2100, 0x0000000000000024")])
        with patch.object(system._config, "run_command", side_effect=lambda *a, **k: next(answers)):
            value = system.gpu_telemetry()
        self.assertEqual((78.0, 61.2, 1425.0, 2100.0), (value["temperature_c"], value["power_w"], value["sm_clock_mhz"], value["max_sm_clock_mhz"]))
        self.assertEqual(["software_power_cap", "software_thermal_slowdown"], value["throttle_reasons"])

    def test_a_driver_that_does_not_answer_gives_empty_fields_and_not_an_error(self) -> None:
        with patch.object(system._config, "run_command", return_value=(2, "")):
            value = system.gpu_telemetry()
        self.assertEqual({"temperature_c": None, "power_w": None, "sm_clock_mhz": None, "max_sm_clock_mhz": None, "throttle_reasons": None}, value)

    def test_the_summary_of_a_work_says_the_peak_temperature_the_clock_and_the_slowdowns_that_were_seen(self) -> None:
        samples = [{"utilization_gpu_percent": 90, "memory_used_mb": 6000, "memory_free_mb": 2000, "temperature_c": 70.0, "sm_clock_mhz": 2000.0, "max_sm_clock_mhz": 2100.0, "power_w": 80.0, "throttle_reasons": []},
                   {"utilization_gpu_percent": 99, "memory_used_mb": 6100, "memory_free_mb": 1900, "temperature_c": 86.0, "sm_clock_mhz": 1200.0, "max_sm_clock_mhz": 2100.0, "power_w": 95.0, "throttle_reasons": ["software_thermal_slowdown"]}]
        summary = system.summarize_gpu_samples(samples)
        self.assertEqual((86.0, 1200.0, 1600, 2100.0, 95.0, ["software_thermal_slowdown"]),
                         (summary["peak_temperature_c"], summary["min_sm_clock_mhz"], summary["mean_sm_clock_mhz"], summary["max_sm_clock_mhz"], summary["max_power_w"], summary["throttle_reasons_seen"]))


if __name__ == "__main__":
    unittest.main()
