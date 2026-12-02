"""Visible-light preview dimensions, independent of capture resolution."""

from configparser import ConfigParser

from public.config_class.global_setting import global_setting
from public.util.project_paths import resolve_project_path


def visible_preview_dimensions() -> tuple[int, int]:
    camera_config = global_setting.get_setting("camera_config") or {}
    config = camera_config.get("DEEP_CAMERA", {})
    if not config:
        parser = ConfigParser()
        parser.read(resolve_project_path("config/camera_config.ini"), encoding="utf-8")
        config = parser["DEEP_CAMERA"] if parser.has_section("DEEP_CAMERA") else {}
    try:
        return (
            max(int(float(config.get("preview_width", 640) or 640)), 1),
            max(int(float(config.get("preview_height", 360) or 360)), 1),
        )
    except (TypeError, ValueError):
        return 640, 360
