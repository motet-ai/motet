"""
Motet - Model Endpoints

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    What a configured model endpoint is: a server that answers OpenAI's
    protocols (a model on this machine or a private network, or a gateway),
    its sign-in and its models. An endpoint's name is the provider name its
    models are picked by, and each model becomes a ``ModelSpec`` like any
    catalog model. This module holds the types and their rules; where an
    endpoint is stored and who may use it is ``endpoint_store``.

Dependencies:
    - pydantic: the endpoint documents
    - motet.core.models.specs: ``ModelSpec`` and the capability names
    - motet.core.models.provider_keys: ``ModelPrice``

Usage:
    endpoint = ModelEndpoint.model_validate(document)
    spec = endpoint.spec_for("qwen3:8b")
    credentials = endpoint.adapter_credentials()

Notes:
    - A call signs in only with what its endpoint holds. The key sent is
      always set, a placeholder when the endpoint has none, so no client
      falls back to a key in the process's environment.
    - A name that is a built-in provider's is refused.
"""

from __future__ import annotations

import base64
import re
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from motet.core.models.provider_keys import KNOWN_PROVIDERS, ModelPrice
from motet.core.models.specs import (
    CAP_REASONING,
    CAP_STREAM,
    CAP_STRUCTURED_OUTPUT,
    CAP_SYSTEM_PROMPT,
    CAP_TOOL_USE,
    CAP_VISION,
    MODEL_REGISTRY,
    ModelPricing,
    ModelSpec,
)

#: The key a client sends an endpoint that asks for none.
NO_KEY_PLACEHOLDER = "no-key"

ENDPOINT_NAME = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
# Headers the HTTP client owns: an endpoint that set one would break the request's framing or its routing.
_CLIENT_HEADERS = frozenset({"host", "content-length", "content-type", "transfer-encoding", "connection"})


def built_in_provider_names() -> frozenset[str]:
    """The names no endpoint may take: the catalog's providers and those that take a key."""
    return frozenset(MODEL_REGISTRY) | frozenset(KNOWN_PROVIDERS)


class EndpointProtocol(str, Enum):
    """The protocol an endpoint answers; the value is the adapter's name."""

    CHAT_COMPLETIONS = "chat_completions"
    RESPONSES = "responses"


class EndpointSignIn(BaseModel):
    """What a call signs in with: an API key, a username and password, and any secret headers."""

    model_config = ConfigDict(extra="forbid")

    api_key: Optional[str] = Field(default=None, description="Sent as a bearer token", json_schema_extra={"example": "sk-..."})
    username: Optional[str] = Field(default=None, description="For a gateway that asks for a username and password",
                                    json_schema_extra={"example": "motet"})
    password: Optional[str] = Field(default=None, description="The password for the username",
                                    json_schema_extra={"example": "..."})
    headers: Dict[str, str] = Field(default_factory=dict, description="Secret headers sent with every request",
                                    json_schema_extra={"example": {"x-gateway-key": "..."}})

    @field_validator("headers")
    @classmethod
    def _header_rules(cls, value: Dict[str, str]) -> Dict[str, str]:
        for name, content in value.items():
            if not _HEADER_NAME.match(name):
                raise ValueError(f"{name!r} is not a header name")
            if name.lower() in _CLIENT_HEADERS:
                raise ValueError(f"the header {name!r} is set by the client and cannot be given")
            if "\r" in content or "\n" in content:
                raise ValueError(f"the header {name!r} holds a line break")
        return value

    @model_validator(mode="after")
    def _one_way_to_sign_in(self) -> "EndpointSignIn":
        if (self.username is None) != (self.password is None):
            raise ValueError("a username needs a password, and a password a username")
        ways = [label for label, given in (
            ("api_key", bool(self.api_key)),
            ("username and password", self.username is not None),
            ("an Authorization header", any(n.lower() == "authorization" for n in self.headers)),
        ) if given]
        if len(ways) > 1:
            raise ValueError(f"give one of {' or '.join(ways)}: each sends the Authorization header")
        return self

    def request_headers(self) -> Dict[str, str]:
        """The headers to add to a request; a username and password become ``Authorization: Basic``."""
        headers = dict(self.headers)
        if self.username is not None:
            token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        return headers

    def __repr__(self) -> str:  # never print a secret
        set_ = [name for name in ("api_key", "username", "password") if getattr(self, name)]
        return f"EndpointSignIn(set={set_}, headers={sorted(self.headers)})"

    __str__ = __repr__


class EndpointModel(BaseModel):
    """One model an endpoint serves."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=200, description="The name the server knows the model by",
                      json_schema_extra={"example": "qwen3:8b"})
    display_name: Optional[str] = Field(default=None, max_length=100, description="The name the model picker shows",
                                        json_schema_extra={"example": "Qwen 3 8B"})
    context_window_tokens: int = Field(..., ge=1024, description="The longest prompt the server takes, in tokens",
                                       json_schema_extra={"example": 32768})
    max_output_tokens: int = Field(default=4096, ge=1, description="The longest reply to ask for, in tokens",
                                   json_schema_extra={"example": 4096})
    tools: bool = Field(default=True, description="The model calls tools", json_schema_extra={"example": True})
    structured_output: bool = Field(default=False, description="The server holds a reply to a JSON schema",
                                    json_schema_extra={"example": True})
    vision: bool = Field(default=False, description="The model reads images", json_schema_extra={"example": False})
    thinking: bool = Field(default=False, description="The model returns its thinking", json_schema_extra={"example": True})
    price: Optional[ModelPrice] = Field(default=None, description="What a call costs; unset records it as unpriced")

    @field_validator("name")
    @classmethod
    def _one_line(cls, value: str) -> str:
        value = value.strip()
        if not value or any(c.isspace() for c in value):
            raise ValueError("a model name has no spaces")
        return value

    @model_validator(mode="after")
    def _output_fits(self) -> "EndpointModel":
        if self.max_output_tokens > self.context_window_tokens:
            raise ValueError("max_output_tokens is larger than the context window")
        return self

    def capabilities(self) -> set[str]:
        optional = {CAP_TOOL_USE: self.tools, CAP_STRUCTURED_OUTPUT: self.structured_output,
                    CAP_VISION: self.vision, CAP_REASONING: self.thinking}
        return {CAP_STREAM, CAP_SYSTEM_PROMPT} | {name for name, has in optional.items() if has}


class ModelEndpoint(BaseModel):
    """A configured model server or gateway and the models it serves."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., description="The provider name the models are picked by", json_schema_extra={"example": "acme-gpu"})
    base_url: str = Field(..., min_length=1, description="The server's base URL", json_schema_extra={"example": "https://llm.example.com/v1"})
    protocol: EndpointProtocol = Field(default=EndpointProtocol.CHAT_COMPLETIONS, description="The protocol it answers")
    sign_in: EndpointSignIn = Field(default_factory=EndpointSignIn, description="What a call signs in with")
    models: List[EndpointModel] = Field(..., min_length=1, max_length=100, description="The models it serves")

    @field_validator("name")
    @classmethod
    def _name_rules(cls, value: str) -> str:
        if not ENDPOINT_NAME.match(value):
            raise ValueError("a name is 2 to 40 lower-case letters, digits and hyphens, starting with a letter")
        if value in built_in_provider_names():
            raise ValueError(f"{value!r} is a built-in provider's name")
        return value

    @field_validator("base_url")
    @classmethod
    def _trim(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @model_validator(mode="after")
    def _models_are_distinct(self) -> "ModelEndpoint":
        names = [model.name for model in self.models]
        if len(names) != len(set(names)):
            raise ValueError("two models have the same name")
        return self

    def model(self, name: str) -> Optional[EndpointModel]:
        return next((model for model in self.models if model.name == name), None)

    def spec_for(self, name: str) -> Optional[ModelSpec]:
        """The catalog entry for one of this endpoint's models, or None."""
        model = self.model(name)
        if model is None:
            return None
        pricing = None
        if model.price is not None:
            per_1k = Decimal(1000)
            input_rate = Decimal(str(model.price.input_per_mtok))
            cached = model.price.cache_read_per_mtok
            # The catalog states a cached rate as a discount off the input rate; none declared is no discount.
            discount = Decimal(0)
            if cached is not None and input_rate > 0:
                discount = max(Decimal(0), 100 * (1 - Decimal(str(cached)) / input_rate))
            pricing = ModelPricing(
                input_per_1k=input_rate / per_1k,
                output_per_1k=Decimal(str(model.price.output_per_mtok)) / per_1k,
                cache_read_discount_pct=discount,
            )
        return ModelSpec(
            provider=self.name,
            name=model.name,
            display_name=model.display_name or model.name,
            capabilities=model.capabilities(),
            max_output_tokens=model.max_output_tokens,
            context_window_tokens=model.context_window_tokens,
            default_adapter=self.protocol.value,
            supported_adapters=[self.protocol.value],
            supported_builtin_tools=[],
            pricing=pricing,
            base_url=self.base_url,
        )

    def adapter_credentials(self) -> Dict[str, Any]:
        """What an adapter signs in with: the endpoint's own values and nothing else."""
        key = self.sign_in.api_key or NO_KEY_PLACEHOLDER
        return {"api_key": key, f"{self.name}_api_key": key, "base_url": self.base_url,
                "default_headers": self.sign_in.request_headers()}


__all__ = [
    "ENDPOINT_NAME",
    "EndpointModel",
    "EndpointProtocol",
    "EndpointSignIn",
    "ModelEndpoint",
    "NO_KEY_PLACEHOLDER",
    "built_in_provider_names",
]
