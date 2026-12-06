# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Sensors on the board, offered to OpenHop's sensor page."""

from .drivers import SENSOR_TYPES, SensorError, SensorSpec, build_reader, parse_sensor_specs
from .i2c import LinuxI2CBus
from .manager import SensorManager, SensorReading

__all__ = [
    "SENSOR_TYPES",
    "LinuxI2CBus",
    "SensorError",
    "SensorManager",
    "SensorReading",
    "SensorSpec",
    "build_reader",
    "parse_sensor_specs",
]
