"""The two ways an item can fail to produce an audit verdict."""


class InputError(Exception):
    """The recording itself is unusable: missing, corrupt, undecodable or truncated."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ProcessingError(Exception):
    """The model or a service failed. Says nothing about the recording."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
