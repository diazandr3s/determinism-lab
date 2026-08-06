"""Domain errors which are safe to show directly to an operator."""


class LabctlError(RuntimeError):
    """A command could not safely complete."""


class ValidationError(LabctlError):
    """User or repository input violated a safety contract."""


class HostNotFound(ValidationError):
    """A valid registry contains no entry matching the requested host identifier."""


class RemoteError(LabctlError):
    """A remote command failed."""


class ApprovalRequired(LabctlError):
    """A mutating or disruptive operation did not receive explicit approval."""
