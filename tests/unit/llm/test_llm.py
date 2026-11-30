import json
from base64 import b64decode
from datetime import date

import litellm
import pytest
from pydantic import BaseModel
from pytest_mock import MockerFixture

from form.exceptions import FatalError
from form.llm.instruction import Instruction
from form.llm.llm import LLM
from form.llm.model import BoundingBox, Coord, FormTransformation, HealthCheckResult
from form.model.form import Form
from form.settings import Settings


@pytest.mark.anyio
async def test_query_sends_original_jpeg_and_its_dimensions(
    mocker: MockerFixture,
    blank_form_response: litellm.ModelResponse,
    scan_jpeg: bytes,
    llm: LLM,
):
    """Send JPEG bytes with their dimensions and validate the provider response."""
    completion = mocker.patch(
        "form.llm.llm.litellm.acompletion", return_value=blank_form_response
    )

    result = await llm.query("form.service.scan.scan", scan_jpeg, Form)

    assert isinstance(result, Form)
    assert result.static_fields.activity_name.value is None
    assert result.static_fields.activity_name.confidence == 100
    assert result.table_fields == []
    completion.assert_awaited_once()
    assert completion.call_args.kwargs["response_format"] is Form
    messages = completion.call_args.kwargs["messages"]
    assert messages[0] == {
        "role": "system",
        "content": Instruction.from_resource("form.service.scan.scan").text,
    }
    content = messages[1]["content"]
    assert "31 × 17 pixels" in content[0]["text"]
    header, encoded_image = content[1]["image_url"]["url"].split(",", 1)
    assert header == "data:image/jpeg;base64"
    assert b64decode(encoded_image) == scan_jpeg


@pytest.mark.anyio
async def test_query_sends_text_with_configured_options(
    mocker: MockerFixture,
    llm: LLM,
    settings: Settings,
):
    """Send plain text with the instruction, schema, and configured provider options."""
    response = litellm.ModelResponse(
        choices=[{"message": {"role": "assistant", "content": '{"message":"OK"}'}}]
    )
    completion = mocker.patch("form.llm.llm.litellm.acompletion", return_value=response)
    llm.config["reasoning_effort"] = "low"

    result = await llm.query("form.llm.health_check", "Reply OK.", HealthCheckResult)

    assert result == HealthCheckResult(message="OK")
    completion.assert_awaited_once_with(
        model=settings.llm_model,
        api_key=settings.llm_api_key.get_secret_value(),
        messages=[
            {
                "role": "system",
                "content": Instruction.from_resource("form.llm.health_check").text,
            },
            {"role": "user", "content": [{"type": "text", "text": "Reply OK."}]},
        ],
        response_format=HealthCheckResult,
        reasoning_effort="low",
        timeout=settings.llm_timeout,
        stream=False,
        num_retries=0,
        drop_params=False,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("content,refusal", [("", None), ("OK", "Refused")])
async def test_query_rejects_missing_or_refused_answers(
    mocker: MockerFixture, content: str, refusal: str | None, llm: LLM
):
    """Reject responses that do not establish successful text generation."""
    response = litellm.ModelResponse(
        choices=[
            {"message": {"role": "assistant", "content": content, "refusal": refusal}}
        ]
    )
    mocker.patch("form.llm.llm.litellm.acompletion", return_value=response)

    with pytest.raises(
        FatalError, match="Provider did not return a complete structured answer"
    ):
        await llm.query("form.llm.health_check", "Reply OK.", HealthCheckResult)


@pytest.mark.anyio
async def test_query_redacts_api_key_in_provider_errors(
    mocker: MockerFixture, llm: LLM
):
    """Translate provider errors without exposing the configured API key."""
    error = litellm.APIError(
        status_code=500,
        message=f"Failure with {llm.api_key.get_secret_value()}",
        llm_provider="test-provider",
        model=llm.model,
    )
    mocker.patch("form.llm.llm.litellm.acompletion", side_effect=error)

    with pytest.raises(FatalError, match="Failure with \\*\\*\\*") as caught:
        await llm.query("form.llm.health_check", "Reply OK.", HealthCheckResult)

    assert caught.value.__context__ is None


class QueryInput(BaseModel):
    activity: str
    date: date


@pytest.mark.anyio
async def test_query_serializes_structured_input(
    mocker: MockerFixture,
    llm: LLM,
    blank_form_response: litellm.ModelResponse,
):
    """Serialize a Pydantic input as a JSON object and return the validated output model."""
    completion = mocker.patch(
        "form.llm.llm.litellm.acompletion", return_value=blank_form_response
    )
    input_data = QueryInput(activity="Synthetic činnost", date=date(2026, 1, 2))

    result = await llm.query("form.service.scan.scan", input_data, Form)

    assert isinstance(result, Form)
    assert result.table_fields == []
    completion.assert_awaited_once()
    messages = completion.call_args.kwargs["messages"]
    assert messages[0] == {
        "role": "system",
        "content": Instruction.from_resource("form.service.scan.scan").text,
    }
    assert messages[1]["role"] == "user"
    assert messages[1]["content"][0]["type"] == "text"
    assert json.loads(messages[1]["content"][0]["text"]) == {
        "activity": "Synthetic činnost",
        "date": "2026-01-02",
    }
    assert completion.call_args.kwargs["response_format"] is Form


@pytest.mark.anyio
async def test_query_accepts_a_different_instruction_and_output_model(
    mocker: MockerFixture,
    llm: LLM,
    scan_jpeg: bytes,
):
    """The generic query supports localization without assuming the Form schema."""
    transformation = FormTransformation(
        rotate=90,
        crop=BoundingBox(top_left=Coord(x=1, y=2), bottom_right=Coord(x=30, y=16)),
    )
    response = litellm.ModelResponse(
        choices=[
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": transformation.model_dump_json(),
                },
            }
        ]
    )
    completion = mocker.patch("form.llm.llm.litellm.acompletion", return_value=response)

    result = await llm.query(
        "form.service.scan.rotate_crop", scan_jpeg, FormTransformation
    )

    assert result == transformation
    assert isinstance(result, FormTransformation)
    assert completion.call_args.kwargs["response_format"] is FormTransformation
    assert completion.call_args.kwargs["messages"][0] == {
        "role": "system",
        "content": Instruction.from_resource("form.service.scan.rotate_crop").text,
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    "content", ['{"message":"invalid"}', '{"message":"OK","extra":1}']
)
async def test_query_rejects_invalid_structured_output(
    mocker: MockerFixture, llm: LLM, content: str
):
    """Reject schema violations and additional fields without retaining unsafe context."""
    response = litellm.ModelResponse(
        choices=[{"message": {"role": "assistant", "content": content}}]
    )
    mocker.patch("form.llm.llm.litellm.acompletion", return_value=response)

    with pytest.raises(FatalError) as caught:
        await llm.query("form.llm.health_check", "Reply OK.", HealthCheckResult)

    assert caught.value.__context__ is None
    assert "invalid" not in str(caught.value)
