"""Minimal environment-backed custom pi provider settings for child containers."""
import json
import os
import re
from urllib.parse import urlsplit


class DockerProviderConfig:
    def __init__(self, provider, model, *, base_url=None, credential_name=None,
                 context_window=20480, max_tokens=4096):
        self.provider, self.model = provider, model
        self.base_url = base_url if base_url is not None else os.getenv("SMELT_MODEL_BASE_URL")
        self.credential_name = credential_name if credential_name is not None else os.getenv("SMELT_MODEL_CREDENTIAL_NAME")
        for value in (provider, model):
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", value):
                raise ValueError("Explicit provider and model identifiers are required")
        if not isinstance(self.base_url, str):
            raise ValueError("A model base URL is required")
        url = urlsplit(self.base_url)
        if url.scheme not in ("http", "https") or not url.netloc or url.username or url.password or url.query or url.fragment:
            raise ValueError("Model URLs cannot contain credentials, queries or fragments")
        if not isinstance(self.credential_name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.credential_name):
            raise ValueError("An environment credential name is required")
        if any(type(value) is not int or value <= 0 for value in (context_window, max_tokens)) or max_tokens > context_window:
            raise ValueError("Positive model token limits are required")
        self.context_window, self.max_tokens = context_window, max_tokens

    def credential(self):
        value = os.getenv(self.credential_name)
        if value is None:
            raise ValueError("Model credential environment variable is missing")
        return value

    def definition(self):
        # Pi's documented $NAME interpolation preserves credentials in the
        # environment; neither host auth files nor literal tokens are copied.
        return {"providers": {self.provider: {"baseUrl": self.base_url,
            "api": "openai-completions", "apiKey": "$" + self.credential_name,
            "models": [{"id": self.model, "input": ["text"], "reasoning": False,
                        "contextWindow": self.context_window, "maxTokens": self.max_tokens}]}}}

    def encoded(self):
        return json.dumps(self.definition(), allow_nan=False).encode()
