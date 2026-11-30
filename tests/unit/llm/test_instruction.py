import logging

import litellm
import pytest
from pytest_mock import MockerFixture

from form.llm.instruction import Instruction
from form.llm.llm import LLM
from form.llm.model import HealthCheckResult


@pytest.fixture
def plugin_instruction() -> Instruction:
    """Load a caller-owned instruction outside the built-in LLM package."""
    return Instruction.from_resource(
        "example.match_activity", "tests.unit.llm", "fixtures/plugin.md"
    )


@pytest.mark.anyio
async def test_query_uses_instruction_from_another_package(
    plugin_instruction: Instruction,
    llm: LLM,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
):
    """Send the external Markdown verbatim and use its code for diagnostics."""
    completion = mocker.patch(
        "form.llm.llm.litellm.acompletion",
        return_value=litellm.ModelResponse(
            choices=[{"message": {"role": "assistant", "content": '{"message":"OK"}'}}]
        ),
    )

    with caplog.at_level(logging.DEBUG, logger="form.llm.llm"):
        result = await llm.query(
            plugin_instruction, "Synthetic activity", HealthCheckResult
        )

    assert result.message == "OK"
    assert completion.call_args.kwargs["messages"][0] == {
        "role": "system",
        "content": (
            "Match the activity to the supplied list.\n"
            "Preserve Czech names, including č, ř and ž.\n"
        ),
    }
    assert any(
        record.getMessage().startswith("example.match_activity: ")
        for record in caplog.records
    )


def test_missing_instruction_resource_fails_at_load():
    """Report a missing packaged prompt before attempting an LLM request."""
    with pytest.raises(FileNotFoundError):
        Instruction.from_resource(
            "example.missing", "tests.unit.llm", "fixtures/missing.md"
        )
