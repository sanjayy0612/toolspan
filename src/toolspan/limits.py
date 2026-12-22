"""Size, time and call limits shared by direct calls and workflows."""

import math
from dataclasses import dataclass, fields

KIB = 1024
MIB = 1024 * KIB


@dataclass(frozen=True)
class Limits:
    # What the model sees, from a direct call or as final workflow output.
    result_bytes: int = 64 * KIB
    # What workflow code sees before it reduces the data.
    guest_result_bytes: int = 2 * MIB
    guest_batch_bytes: int = 4 * MIB
    guest_heap_bytes: int = 64 * MIB
    workflow_timeout_seconds: float = 45
    queue_timeout_seconds: float = 15
    approval_timeout_seconds: float = 120
    max_calls: int = 16

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            allowed = (int, float) if field.type is float else (int,)
            if isinstance(value, bool) or not isinstance(value, allowed):
                raise TypeError(f"Limit {field.name} must be a {field.type.__name__}.")
            if not (math.isfinite(value) and value > 0):
                raise ValueError(f"Limit {field.name} must be positive and finite.")
        if self.guest_heap_bytes > 2032 * MIB:
            raise ValueError("Limit guest_heap_bytes cannot exceed 2032 MiB.")

    @classmethod
    def from_config(cls, table: object) -> "Limits":
        if not isinstance(table, dict):
            raise TypeError("[limits] must be a table.")
        known = [field.name for field in fields(cls)]
        if unknown := sorted(table.keys() - set(known)):
            raise ValueError(
                f"Unknown [limits] keys: {', '.join(unknown)}. Use {', '.join(known)}."
            )
        return cls(**table)


def format_bytes(size: int) -> str:
    return f"{size // KIB} KiB" if size % KIB == 0 else f"{size} bytes"
