"""
实验默认配置

尾项不要加逗号
16进制用双引号的字符串框起来
"""
import json

from public.config_class.lighting_config import use_new_rgb_protocol
from public.function.Modbus.Modbus_Type import Modbus_Slave_Ids
from public.util.json_util import json_util


def get_default_config():
    ufc_config = f"""

        "{Modbus_Slave_Ids.UFC.value['name']}":{{
            "desc":"{Modbus_Slave_Ids.UFC.value['description']}",
            "address":{Modbus_Slave_Ids.UFC.value['address']},
            "config":[
                {{
                    "function_code":5,
                    "desc":"写单个开关量输出",
                    "value":[
                        {{
                            "desc":"气路电磁阀",
                            "refer_value":{{
                                "0":"闭合",
                                "1":"断开"
                            }}


                        }}
                    ]
                }}
            ]
        }},
    """
    ugc_config = f""
    zos_config = f""
    enm_config = f"""
        "{Modbus_Slave_Ids.ENM.value['name']}":{{
            "desc":"{Modbus_Slave_Ids.ENM.value['description']}",
            "address":{Modbus_Slave_Ids.ENM.value['address']},
            "config":[
                {{
                    "function_code":5,
                    "desc":"写单个开关量输出",
                    "value":[
                        {{
                            "desc":"跑轮刹车",
                            "refer_value":{{
                                "0":{{
                                    "desc":"启用",
                                    "value":["0x00","0x00","0xff","0x00"]
                                    }},
                                "1":{{
                                    "desc":"解除",
                                    "value":["0x00","0x00","0x00","0x00"]
                                    }}
                            }}
                        }}
                    ]
                }}
            ]
        }},
    """
    dwm_config = f"""

    """
    em_config = f"""

        "{Modbus_Slave_Ids.EM.value['name']}":{{
            "desc":"{Modbus_Slave_Ids.EM.value['description']}",
            "address":{Modbus_Slave_Ids.DWM.value['address']},
            "config":[
                {{
                    "function_code":5,
                    "desc":"写单个开关量输出",
                    "value":[
                        {{
                            "desc":"食槽",
                            "refer_value":{{
                                "0":{{
                                    "desc":"开",
                                    "value":["0x00","0x70","0x00","0x00"]
                                    }},
                                "1":{{
                                    "desc":"关",
                                    "value":["0x00","0x70","0xff","0x00"]
                                    }}
                            }}

                        }}
                    ]
                }}
            ]
        }}
    """
    wm_config = f""
    config = json.loads(f"{{ {ufc_config}{ugc_config}{zos_config}{enm_config}{dwm_config}{em_config}{wm_config} }}")
    if not use_new_rgb_protocol():
        enm_commands = config[Modbus_Slave_Ids.ENM.value["name"]]["config"]
        enm_commands[0]["value"].append({
            "desc": "光照",
            "refer_value": {
                "0": {"desc": "开", "value": ["0x00", "0x01", "0xff", "0x00"]},
                "1": {"desc": "关", "value": ["0x00", "0x01", "0x00", "0x00"]},
            },
        })
        enm_commands.append({
            "function_code": 6,
            "desc": "写单个保持寄存器",
            "value": [
                {
                    "desc": label,
                    "refer_value": {
                        str(level): {"desc": str(level), "value": ["0x00", register, "0x00", f"0x{level:02x}"]}
                        for level in range(1, 10)
                    },
                }
                for label, register in (("光照色温", "0x01"), ("光照亮度", "0x02"))
            ],
        })
    return config


if __name__ == "__main__":
    config = get_default_config()
    print(config)
    # 将 JSON 字符串解析为 Python 对象
    json_util.store_json_from_dict_list(filename="./test_experiment.json", data=config)

