class OperationalError(Exception):
    """A user-correctable filesystem or validation failure."""


class ProjectionInterrupted(KeyboardInterrupt):
    """Carry an actionable projection diagnostic while preserving exit 130."""

    def __init__(self, message):
        super().__init__()
        self.message = message
