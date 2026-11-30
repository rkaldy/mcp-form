from dataclasses import dataclass
from importlib.resources import files
from typing import Self


@dataclass(frozen=True)
class Instruction:
    """An instruction owned by the LLM package or any caller, such as a plugin."""

    code: str
    text: str

    @classmethod
    def from_resource(cls, code: str, package: str, resource: str) -> Self:
        """Read a UTF-8 package resource verbatim; load before entering async code.

        ``resource`` is relative to the owning Python package. Missing packages or
        resources propagate their standard import or filesystem exceptions.
        """
        return cls(
            code=code,
            text=files(package).joinpath(resource).read_text(encoding="utf-8"),
        )
