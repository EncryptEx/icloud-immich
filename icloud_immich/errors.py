class SafeError(Exception):
    """An actionable failure whose message must contain no credentials or bodies."""


class AmbiguousWrite(SafeError):
    """A remote write may have succeeded. Never retry it automatically."""


class UnsupportedImage(SafeError):
    """This file is not a JPEG we accept. Other photos are unaffected."""


class StopRequested(SafeError):
    """The user or the container runtime asked for an orderly stop."""
