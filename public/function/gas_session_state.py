"""Publish the acquisition process's gas session state to the main window."""

from threading import Lock

from public.config_class.global_setting import global_setting
from public.entity.queue.ObjectQueueItem import ObjectQueueItem


GAS_SESSION_STATES = frozenset({"stopped", "starting", "ready", "experiment", "stopping", "fault"})
_state_lock = Lock()


def use_new_gas_workflow():
    config = global_setting.get_setting("configer", {}) or {}
    value = config.get("gas_workflow", {}).get("use_new_flow", False)
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def _publish_state():
    state = global_setting.get_setting("gas_session_state", "stopped")
    queue = global_setting.get_setting("queue")
    if queue is not None:
        queue.put(ObjectQueueItem(
            origin="main_monitor_data",
            to="MainWindow_index",
            title="gas_session_state_changed",
            data={
                "state": state,
                "can_close": bool(global_setting.get_setting("gas_session_can_close", False)),
            },
        ))
    return state


def publish_gas_session_state():
    with _state_lock:
        return _publish_state()


def set_gas_session_state(state):
    with _state_lock:
        global_setting.set_setting("gas_session_state", state)
        _publish_state()
