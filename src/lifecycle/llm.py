"""Model factory. The model is chosen in configuration, never in code.

Any provider LangChain supports works, written as `provider:model`: anthropic, openai,
azure_openai, google_genai, bedrock_converse, groq, ollama and others.
"""
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelFallbackMiddleware,
    ModelRetryMiddleware,
)
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel

from src.lifecycle.config import ModelConfig


def build_model(config: ModelConfig, spec: str | None = None) -> BaseChatModel:
    spec = spec or config.model
    if ":" not in spec:
        raise ValueError(f"Write the model as provider:model, got {spec!r}")
    # Options such as a base URL belong to the main model, not to a fallback from another vendor.
    return init_chat_model(spec, **(config.options if spec == config.model else {}))


def model_middleware(config: ModelConfig, call_limit: int) -> list[AgentMiddleware]:
    """Outermost first: a hard call limit, then fallback models, then retries per model."""
    middleware: list[AgentMiddleware] = [
        ModelCallLimitMiddleware(run_limit=call_limit, exit_behavior="error")
    ]
    if config.fallbacks:
        middleware.append(ModelFallbackMiddleware(*(build_model(config, s) for s in config.fallbacks)))
    middleware.append(ModelRetryMiddleware(max_retries=2, on_failure="error"))
    return middleware
