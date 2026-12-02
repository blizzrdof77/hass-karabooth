"""Safe errors shared by the desktop bridge transports."""


class HostError(Exception):
    """A local CLI failure without credentials or provider output."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
