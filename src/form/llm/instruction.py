from dataclasses import dataclass
from importlib.resources import files
from typing import Self


@dataclass(frozen=True)
class Instruction:
    code: str
    text: str

    @classmethod
    def from_resource(cls, code: str) -> Self:
        """Read ``<root package>/prompts/<code>.md`` as UTF-8 verbatim.

        The first segment of the dotted code identifies its root Python package;
        the remaining segments namespace the instruction without importing modules.
        Missing packages or files propagate their standard exceptions. This method
        performs synchronous I/O and must run outside the async event loop.
        """
        return cls(
            code=code,
            text=files(code.partition(".")[0])
            .joinpath("prompts", f"{code}.md")
            .read_text(encoding="utf-8"),
        )
