"""Exit codes shared by every verb (runtime--core §2.1) and the errors that carry them."""

OK = 0
FAILED = 1  # the operation failed for at least one member
USAGE = 2
REFUSED = 3  # a tainted daemon, a provider mismatch, or a policy denial
ENVIRONMENT = 4  # not a team root, a config error, claude missing or too old, the plugin not found
TIMEOUT = 5


class TeamError(Exception):
    code = FAILED

    def __init__(self, message, code=None):
        super().__init__(message)
        if code is not None:
            self.code = code


class EnvironmentProblem(TeamError):
    code = ENVIRONMENT


class Refused(TeamError):
    code = REFUSED


class TimedOut(TeamError):
    code = TIMEOUT


class Busy(TeamError):
    """Another team command holds the member's lock."""
    code = FAILED
