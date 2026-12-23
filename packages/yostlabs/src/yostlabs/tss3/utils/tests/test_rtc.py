import time
import datetime

from yostlabs.tss3.utils.tests.base import SensorTest, SensorVariant, TestKind, TestStatus, Busy, CONNECTION_LOST, step
from yostlabs.tss3.utils.tests.test_battery import on_charger
from yostlabs.tss3.consts import THREESPACE_FAMILY_DATA_LOGGER
from yostlabs.tss3.utils.tests.cli import main
from yostlabs.tss3.errors import SettingError

import logging
logger = logging.getLogger(__name__)


class RTCTest(SensorTest):
    """
    Tests the RTC (Real-Time Clock) functionality of the sensor.

    1. Verify the sensor reports an RTC component via readValidComponents().
    2. If rtc_source is available, set it to 3 (RTC). Fail if writing errors.
    3. Set utc_offset to 0 if available, and the sensor date/time to the current UTC time.
       Wait 1 second and verify the sensor time is ~1 second after the time it was set to. Some firmware
       versions don't show a new time until the clock's next tick, so the time read right after setting it
       isn't judged: it only gives a warning, on the passed check, if it isn't the time that was set.
    4. The sensor turns off, so only the coin cell keeps the clock running, and the operator turns it
       back on (plugging it in, holding its button, or putting it on its charger). A hard reset can't
       do this: on some boards the RTC is powered from USB, before the charger. Told to turn off once
       off its power (power_hold_state 0), a sensor on its battery turns off by itself; one on its
       power (over USB, or wirelessly while on its charger) once the operator unplugs it or takes it
       off its charger. Verify the sensor did turn off, and that its datetime increased by
       approximately the time it was off. If the first time it gives isn't a valid date, it has
       VALID_TIME_TIMEOUT_S to give one, and passing comes with a warning. While waiting, the operator
       can fail the step if the app never notices.
    """

    id = "rtc"
    name = "Clock"
    description = "Checks the real-time clock keeps time, including while the sensor has no power."
    variants = (SensorVariant(THREESPACE_FAMILY_DATA_LOGGER),)
    required_hardware = frozenset({"rtc"})
    kind = TestKind.FUNCTIONAL
    stop_on_failure = True

    TIME_CHANGE_TEST_DURATION = 1.0  # Seconds
    POWER_OFF_TIME = 1.0             # Seconds. Long enough for the board's capacitors not to keep the clock running
    POWER_LOSS_TOLERANCE_S = 2.0     # The sensor's time is in whole seconds, read twice
    VALID_TIME_TIMEOUT_S = 2.0       # After turning back on. Some firmware shows no valid time until the clock's next tick
    RTC_SOURCE = 3                   # Of the rtc_source setting

    @step("RTC present")
    def valid_components(self):
        components = self.sensor.readValidComponents()
        self.check().add_measurement("components", components)
        if any(c.strip().startswith("RTC") for c in components.split(',')):
            self.check().passed()
        else:
            self.check().failed("Sensor does not report an RTC component.")

    @step("Time source")
    def rtc_source(self):
        if not self.sensor.has_setting("rtc_source"):
            self.check().set_status(TestStatus.NA)
            return
        try:
            self.change_settings(rtc_source=self.RTC_SOURCE)
        except SettingError as e:
            self.check().failed(f"Failed to write rtc_source: {e}")
            return
        self.check().passed()

    @step("Clock running")
    def time_change(self):
        if self.sensor.has_setting("utc_offset"):
            self.change_settings(utc_offset=0)
        initial_time = self.sensor.getDateTime().data
        now = datetime.datetime.now(datetime.timezone.utc)
        set_time = _datetime_to_list(now)
        set_at = time.perf_counter()
        self.sensor.setDateTime(*set_time)
        initial_readback = self.sensor.getDateTime().data
        yield from self.wait(self.TIME_CHANGE_TEST_DURATION, "Letting the clock run.")

        end = self.sensor.getDateTime().data
        elapsed = time.perf_counter() - set_at
        delta = _seconds_between(set_time, end)

        result = self.check()
        result.add_measurement("initial_time", initial_time)
        result.add_measurement("set_time", set_time)
        result.add_measurement("initial_readback", initial_readback)
        result.add_measurement("end_time", end)
        result.add_measurement("delta_s", delta)
        result.add_criteria("expected_change_s", elapsed)
        warning = None
        # The clock may have ticked between setting and reading it
        if initial_readback not in (set_time, _datetime_to_list(now + datetime.timedelta(seconds=1))):
            warning = ("Warning: the sensor didn't show the new time right after it was set. This is a known firmware "
                       "issue: its firmware needs fixing.")
            logger.warning("%s Set %s, read back %s", warning, set_time, initial_readback)
        if delta is None:
            result.failed(f"The sensor's time isn't a valid date: {end}")
        elif self.TIME_CHANGE_TEST_DURATION <= delta <= elapsed + 1:   # Whole seconds, so allow 1 s of rounding
            result.passed(warning)
        else:
            result.failed(f"Sensor time is {delta:.2f}s after the time it was set to, expected ~{elapsed:.2f}s.")

    @step("Survives power loss")
    def power_loss(self):
        result = self.check()
        if "coin_cell" in self.not_installed:
            result.skipped("Not installed yet: coin cell")
            return
        hold = self.sensor.has_setting("power_hold_state")
        on_battery = False   # And it turns off by itself once told to
        if self.sensor.com.interface is None:
            text = "Unplug the sensor from the USB port."
        elif on_charger(self.sensor):
            text = "Take the sensor off its power: unplug it, or take it off its charger."
        elif hold:
            text, on_battery = "Turning the sensor off.", True
        else:
            text = "Turn the sensor off."
        # Before turning off, which on its battery is as soon as it's told to
        before = self.sensor.getDateTime().data
        uptime_before = self.sensor.getTimestamp().data
        start = time.perf_counter()
        # Turn off once off its power, or the battery may power the clock. On its battery that's at once, unanswered
        if hold:
            if on_battery:
                self.change_settings_unanswered(power_hold_state=0)
            else:
                self.change_settings(power_hold_state=0)

        # Each wait shows its text before checking: a check can block a while (Ex: a read timing out, a Bluetooth
        # connection attempt)
        while True:
            if (yield Busy(text, actions=("Fail",))) == "Fail":
                result.failed("Failed by the operator: the sensor turning off was not detected.")
                return
            try:
                self.sensor.getDateTime()
            except CONNECTION_LOST:
                break
        yield from self.wait(self.POWER_OFF_TIME, "Leave the sensor off.")
        while True:
            if (yield Busy("Turn the sensor back on: plug it in, hold its button, or put it on its charger.",
                           actions=("Fail",))) == "Fail":
                result.failed("Failed by the operator: the sensor turning back on was not detected.")
                self.stop_session = True   # The sensor is gone, so no later test can run
                return
            if self.sensor.attempt_reconnect(timeout=0):
                break

        # Turning off lost these, which reading the time relies on
        if self.sensor.has_setting("rtc_source"):
            self.change_settings(rtc_source=self.RTC_SOURCE)
        if self.sensor.has_setting("utc_offset"):
            self.change_settings(utc_offset=0)

        uptime_after = self.sensor.getTimestamp().data
        initial_readback = after = self.sensor.getDateTime().data
        deadline = time.perf_counter() + self.VALID_TIME_TIMEOUT_S
        while not _is_valid(after) and time.perf_counter() < deadline:
            yield Busy("Waiting for the sensor to show a valid time.")
            after = self.sensor.getDateTime().data
        elapsed = time.perf_counter() - start
        time_diff = _seconds_between(before, after)

        result.add_measurement("datetime_before", before)
        result.add_measurement("initial_readback", initial_readback)
        result.add_measurement("datetime_after", after)
        result.add_measurement("time_diff_s", time_diff)
        result.add_measurement("uptime_before", uptime_before)
        result.add_measurement("uptime_after", uptime_after)
        result.add_criteria("expected_elapsed_s", elapsed)
        result.add_criteria("time_tolerance_s", self.POWER_LOSS_TOLERANCE_S)
        if uptime_after >= uptime_before:
            result.failed("Sensor stayed on, so the coin cell wasn't tested.")
        elif time_diff is None:
            result.failed(f"The sensor's time isn't a valid date: {before} before it had no power, {after} after.")
        elif abs(time_diff - elapsed) > self.POWER_LOSS_TOLERANCE_S:
            result.failed(f"Sensor time changed by {time_diff:.2f}s while it had no power, expected ~{elapsed:.2f}s.")
        elif not _is_valid(initial_readback):
            warning = ("Warning: the sensor didn't show a valid time right after it was turned back on. This is a known "
                       "firmware issue: its firmware needs fixing.")
            logger.warning("%s Read %s", warning, initial_readback)
            result.passed(warning)
        else:
            result.passed()


def _datetime_to_list(dt: datetime.datetime) -> list[int]:
    """[year, month, day, hour, minute, second], like the sensor's datetime"""
    return [dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second]

def _seconds_between(start: list[int], end: list[int]) -> float | None:
    """From one [year, month, day, hour, minute, second] to another. None if either isn't a valid date and time"""
    if not (_is_valid(start) and _is_valid(end)):
        return None
    return (datetime.datetime(*end) - datetime.datetime(*start)).total_seconds()

def _is_valid(dt: list[int]) -> bool:
    """Whether the sensor's datetime exists. Ex: not year 65535, which it can give before it has read its clock"""
    try:
        datetime.datetime(*dt)
    except ValueError:
        return False
    return True

if __name__ == "__main__":
    main(RTCTest)
