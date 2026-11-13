"""Observe CO2 readings after a confirmed UGC calibration write."""

import time


def observe_co2_after_command(
    channels,
    read_channel,
    record_sample,
    stop_requested,
    *,
    duration_seconds=60.0,
    interval_seconds=1.0,
    clock=time.monotonic,
    sleep=time.sleep,
):
    """Read enabled UGC channels for a full observation window.

    A failed read is recorded but does not undo an acknowledged calibration
    command. Cancellation interrupts the observation and lets the caller run
    its existing stop path.
    """
    channels = tuple(channels)
    if not channels:
        raise ValueError("CO2 observation requires at least one channel")
    duration_seconds = max(0.0, float(duration_seconds))
    interval_seconds = max(0.05, float(interval_seconds))
    started = clock()
    deadline = started + duration_seconds
    counts = {channel: 0 for channel in channels}

    while clock() < deadline:
        if stop_requested():
            raise InterruptedError("CO2 calibration observation cancelled")
        for channel in channels:
            if stop_requested():
                raise InterruptedError("CO2 calibration observation cancelled")
            if clock() >= deadline:
                break
            try:
                value = read_channel(channel)
            except Exception as exc:
                record_sample(channel, None, str(exc))
                continue
            if value is not None:
                counts[channel] += 1
            record_sample(channel, value, None if value is not None else "无有效CO2回包")

        remaining = deadline - clock()
        if remaining > 0:
            pause = min(interval_seconds, remaining)
            while pause > 0:
                if stop_requested():
                    raise InterruptedError("CO2 calibration observation cancelled")
                step = min(0.2, pause)
                sleep(step)
                pause -= step

    if stop_requested():
        raise InterruptedError("CO2 calibration observation cancelled")
    return counts
