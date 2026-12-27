"""Sanitized AI failures safe for business logic and user-facing fallbacks."""


class AIError(Exception):
    code = "ai_error"

    def __init__(self, *, status_code: int | None = None):
        self.status_code = status_code
        super().__init__(self.code)


class AIConfigurationError(AIError):
    code = "ai_configuration_unavailable"


class AIAuthenticationError(AIError):
    code = "ai_authentication_failed"


class AIModelUnavailableError(AIError):
    code = "ai_model_unavailable"


class AIRateLimitError(AIError):
    code = "ai_rate_limited"


class AITimeoutError(AIError):
    code = "ai_request_timed_out"


class AINetworkError(AIError):
    code = "ai_network_unavailable"


class AITransientError(AIError):
    code = "ai_temporarily_unavailable"


class AIInvalidResponseError(AIError):
    code = "ai_invalid_response"


class AIRefusalError(AIError):
    code = "ai_model_refused"


class AIIncompleteResponseError(AIError):
    code = "ai_incomplete_response"


class AIRoutingBoundaryError(AIError):
    code = "deterministic_workflow_required"
