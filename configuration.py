"""读取非敏感运行默认值；API Key 通过页面输入，不接受配置文件保存。"""
import json


def load_defaults(defaults, root):
    result = dict(defaults)
    path = root / "config.json"
    if not path.exists():
        return result
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("config.json 必须是 JSON 对象")
    for key in value:
        if key not in defaults:
            raise ValueError(f"config.json 含不支持的字段：{key}。密钥请在网页输入。")
    result.update(value)
    return result
