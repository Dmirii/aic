class ToolDenied(PermissionError):
    """Raised when an unconfigured tool is requested."""


class PolicyGate:
    """Fail-closed runtime policy for this implementation stage."""

    def authorize(self, tool_name: str, arguments: dict) -> None:
        del arguments  # Do not log or persist model-supplied arguments.
        name = tool_name.strip()
        if not name:
            raise ToolDenied("A tool name is required.")
        raise ToolDenied(f"Tool '{name}' is not registered or authorized in this stage.")
