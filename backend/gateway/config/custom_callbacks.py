"""LiteLLM pre-callフック: 論理名をLangfuseトレース名として自動記名する。

configのlitellm_params.metadataはrouterがログへ渡さない(deployment/tags以外は落ちる)ため、
リクエストのmetadata.trace_nameに論理名(data["model"])を注入する方式を取る。
呼び出し側がbodyのmetadataで明示的に名乗った場合はそちらを優先(setdefault)。
tagsはconfigのlitellm_params.tagsをrouterが公式にマージするので、ここでは触らない。
"""
from litellm.integrations.custom_logger import CustomLogger


class RouteNamer(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        model = data.get("model")
        if model:
            md = data.setdefault("metadata", {})
            if not md.get("trace_name"):
                md["trace_name"] = model
        return data


proxy_handler_instance = RouteNamer()
