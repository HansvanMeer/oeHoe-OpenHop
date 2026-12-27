# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

NORMAL = "normal"
ATTENTION = "attention"
REDUCE = "reduce"
RF_OFF = "rf_off"
SHUTDOWN = "shutdown"
STATES = (NORMAL, ATTENTION, REDUCE, RF_OFF, SHUTDOWN)

THRESHOLDS = {
    "pi_converter": (72.0, 76.0, 80.0, 84.0),
    "usb_port": (71.0, 75.0, 79.0, None),
}
SENSORS = {"pi_converter": "Pi converter", "usb_port": "USB-C port"}
HYSTERESIS = 2.0
HYSTERESIS_RF_OFF = 5.0

CURVE = ((55.0, 30.0), (65.0, 100.0))
NTC_FULL_SPEED = 75.0
CURVE_RF_NTC = ((40.0, 30.0), (50.0, 100.0))
CURVE_RF_NTC_FALL_C_PER_S = 0.05
PWM_HZ = 25000
PWM_MIN = 20.0

STALL_RPM = 300.0
STALL_S = 30.0

OFF_HOLD_S = 60.0
PULSES_PER_REVOLUTION = 2

COLD_OFF_C = 40.0
COLD_ON_C = 45.0
COLD_OFF_PI_C = 50.0
COLD_ON_PI_C = 60.0
COLD_STOP_AFTER_S = 600.0
COLD_MAX_GAP_S = 5.0

MAX_PACKET_S = 5.0
MAX_AIRTIME_PCT = 1.0

LEDS_OFF_PI_CONVERTER = 76.0
LEDS_OFF_NTC = 78.0

PI_MAX_A = 6.0

STALE_S = 30.0

RADIO_QUIET_MIN_S = 3.0
RADIO_QUIET_MAX_S = 35.0

SHUTDOWN_READINGS = 2
SHUTDOWN_AFTER_S = 3.0

NTC_UNREADABLE_S = 60.0
