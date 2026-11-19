""" Configurable connection to any OpenAI-compatible LLM provider.

The same code talks to Google (Gemini/Gemma), a local llama.cpp server or any other
provider that offers an OpenAI-compatible API. Switching models means changing 
configuration, not code. This is the main entry point for all LLM calls."""

import os
from dataclasses import dataclass
from dotenv import load_dotenv
import openai

# Known providers: name -> (base URL, environment variable holding the API key).
# The key itself is never stored in code; it is read from the environment
# (locally from a .env file, in CI from GitHub Secrets).
PROVIDERS: dict[str, tuple[str, str | None]] = {
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI_API_KEY"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "ollama": ("http://localhost:11434/v1", None),  # local Ollama, no key needed
    "llamacpp": ("http://localhost:8080/v1", None),  # local llama.cpp server, no key needed
}


@dataclass(frozen=True)
class LLMBackend:
    """Everything needed to call one model at one provider."""

    name: str
    base_url: str
    model_name: str
    api_key: str | None = None
    timeout_s: float = 60.0
    max_retries: int = 3

    def get_client(self) -> openai.OpenAI:
        """Create an OpenAI client pointing at this backend.

        The client retries rate-limit (429) and server errors itself,
        waiting a little longer after each attempt (exponential backoff).
        """
        return openai.OpenAI(
            base_url=self.base_url,
            # The library requires some key; local servers simply ignore it.
            api_key=self.api_key or "not-needed",
            timeout=self.timeout_s,
            max_retries=self.max_retries,
        )

    def __repr__(self) -> str:
        """Hide the API key so it never ends up in logs or traces."""
        key = "***" if self.api_key else None
        return f"LLMBackend(name={self.name!r}, model={self.model_name!r}, api_key={key})"


def backend_from_env() -> LLMBackend:
    """Build the backend from environment variables.

    LLM_PROVIDER  one of PROVIDERS (default: gemini)
    LLM_MODEL     model name at that provider (required)
    LLM_BASE_URL  optional, overrides the provider's default URL
    """
    provider = os.environ.get("LLM_PROVIDER", "gemini")
    if provider not in PROVIDERS:
        raise ValueError(f"Unknown LLM_PROVIDER {provider!r}, expected one of {list(PROVIDERS)}")

    model = os.environ.get("LLM_MODEL")
    if not model:
        raise ValueError("LLM_MODEL is not set")

    default_url, key_var = PROVIDERS[provider]
    api_key = os.environ.get(key_var) if key_var else None
    if key_var and not api_key:
        raise ValueError(f"{key_var} is not set (needed for provider {provider!r})")

    return LLMBackend(
        name=provider,
        base_url=os.environ.get("LLM_BASE_URL", default_url),
        model_name=model,
        api_key=api_key,
    )


if __name__ == "__main__":
    # Quick connection check: python -m pr_reviewer.backend.llm_backend
    from dotenv import load_dotenv

    load_dotenv()  # reads .env from the current directory (the repo root)
    backend = backend_from_env()
    print(f"Calling {backend} ...")
    response = backend.get_client().chat.completions.create(
        model=backend.model_name,
        messages=[{"role": "user", "content": "Reply with exactly: connection ok"}],
    )
    print(response.choices[0].message.content)