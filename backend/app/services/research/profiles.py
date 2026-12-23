"""Server-side provider selection. Clients specify model aliases, never URLs or credentials."""

from copy import copy
import os, json
from urllib.parse import urlsplit


def for_role(settings, options, key, override=None):
    model = override or options.models.get(key)
    if not model:
        return settings
    result = copy(settings)
    if "::" in model:
        alias, model = model.split("::", 1)
        providers = json.loads(os.getenv("ANIU_RESEARCH_PROVIDERS", "{}"))
        config = providers.get(alias) or {}
        url = config.get("url", "")
        if (
            not urlsplit(url).hostname
            or urlsplit(url).scheme not in ("https", "http")
            or not config.get("key")
            or not model
        ):
            raise ValueError("研究模型服务别名未配置")
        result.llm_base_url = url
        result.llm_api_key = config["key"]
    result.llm_model = model
    return result
