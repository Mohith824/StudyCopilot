"""Provider-independent AI interfaces and academic intent classification."""

from app.ai.provider import AIProvider, GeneratedText, GeneratedStructured, TokenUsage

__all__ = ["AIProvider", "GeneratedText", "GeneratedStructured", "TokenUsage"]
