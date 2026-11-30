"""Built-in instructions loaded once when the module is imported."""

from form.llm.instruction import Instruction

HEALTH_CHECK = Instruction.from_resource(
    "HEALTH_CHECK", "form.llm", "prompts/health_check.md"
)
ROTATE_CROP = Instruction.from_resource(
    "ROTATE_CROP", "form.llm", "prompts/rotate_crop.md"
)
SCAN = Instruction.from_resource("SCAN", "form.llm", "prompts/scan.md")
