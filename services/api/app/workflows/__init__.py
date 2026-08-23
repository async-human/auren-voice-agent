"""Engine-driven workflows.

Importing this package registers every shipped definition, so the registry is
populated wherever the engine is used.
"""

from app.workflows import report_delivery  # noqa: F401  (registration side effect)

__all__ = ["report_delivery"]
