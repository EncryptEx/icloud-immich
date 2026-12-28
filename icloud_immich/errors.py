class SafeError(Exception):
    """An actionable failure whose message must contain no credentials or bodies."""


class AmbiguousWrite(SafeError):
    """A remote write may have succeeded. Never retry it automatically."""


class PhotoError(SafeError):
    """Only this photo cannot be imported. The reader and the run may go on."""


class UnsupportedImage(PhotoError):
    """This file is not a JPEG we accept."""


class PhotoTooLarge(PhotoError):
    """This photo exceeds the configured byte limit."""


class StopRequested(SafeError):
    """The user or the container runtime asked for an orderly stop."""
