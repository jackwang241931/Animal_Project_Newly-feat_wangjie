from public.config_class.global_setting import global_setting


def use_new_rgb_protocol():
    config = global_setting.get_setting("configer", {}) or {}
    value = config.get("lighting", {}).get("use_new_rgb_protocol", "true")
    return str(value).strip().lower() not in {"false", "0", "no", "off"}
