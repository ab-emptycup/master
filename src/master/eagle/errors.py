from __future__ import annotations


class EagleError(Exception):
    """Base Eagle error carrying an HTTP-mappable code."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class PageUnregistered(EagleError):
    def __init__(self, message: str) -> None:
        super().__init__("page_unregistered", message)


class MappingProjectMissing(EagleError):
    def __init__(self, message: str) -> None:
        super().__init__("mapping_project_missing", message)


class TaskNotFeedbackable(EagleError):
    def __init__(self, message: str) -> None:
        super().__init__("task_not_feedbackable", message)


class TaskProjectMismatch(EagleError):
    def __init__(self, message: str) -> None:
        super().__init__("task_project_mismatch", message)


class IdempotencyConflict(EagleError):
    def __init__(self, message: str) -> None:
        super().__init__("idempotency_conflict", message)


class WrongInstance(EagleError):
    def __init__(self, message: str) -> None:
        super().__init__("wrong_instance", message, retryable=True)


class MappingNotFound(EagleError):
    def __init__(self, message: str) -> None:
        super().__init__("mapping_not_found", message)


class DuplicateMapping(EagleError):
    def __init__(self, message: str) -> None:
        super().__init__("duplicate_mapping", message)


class InvalidCapture(EagleError):
    def __init__(self, message: str) -> None:
        super().__init__("invalid_capture", message)


class UnsupportedURL(EagleError):
    """URL rejected during normalization. `reason` is the specific check that failed."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__("unsupported_url", message or reason)
        self.reason = reason
