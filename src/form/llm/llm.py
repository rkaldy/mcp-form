"""Stateless structured queries through LiteLLM."""

import asyncio
import json
import logging
from base64 import b64encode
from io import BytesIO
from typing import Annotated, Any

# imagesize is pure Python but does not publish typing metadata or stubs.
import imagesize  # type: ignore[import-untyped]
import litellm
from fastapi import Depends
from litellm.types.utils import Choices
from openai import APIError
from pydantic import BaseModel, JsonValue, ValidationError

from form.exceptions import FatalError
from form.llm.instruction import Instruction
from form.llm.model import HealthCheckResult, LLMBase
from form.settings import Settings, get_settings

logger = logging.getLogger(__name__)


class LLM:
    def __init__(self, settings: Settings):
        self.model = settings.llm_model
        self.api_key = settings.llm_api_key
        self.config: dict[str, Any] = {"timeout": settings.llm_timeout}
        if settings.llm_reasoning_effort is not None:
            self.config["reasoning_effort"] = settings.llm_reasoning_effort

    @staticmethod
    def _log(event: str, json_data: str):
        if not logger.isEnabledFor(logging.DEBUG):
            return

        def truncate(value: JsonValue) -> JsonValue:
            if isinstance(value, str) and len(value) > 30:
                return f"{value[:30]}... ({len(value)} chars)"
            if isinstance(value, dict):
                return {key: truncate(item) for key, item in value.items()}
            if isinstance(value, list):
                return [truncate(item) for item in value]
            return value

        logger.debug(
            "%s: %s",
            event,
            json.dumps(truncate(json.loads(json_data)), ensure_ascii=False),
        )

    async def query[OutputType: LLMBase](
        self,
        instruction: str,
        input_data: BaseModel | str | bytes,
        output_type: type[OutputType],
    ) -> OutputType:
        """Load an instruction by dotted code and query with text, a model, or JPEG."""
        prompt = await asyncio.to_thread(Instruction.from_resource, instruction)
        try:
            if isinstance(input_data, bytes):
                width, height = imagesize.get(BytesIO(input_data), exif_rotation=False)
                if width <= 0 or height <= 0:
                    raise FatalError("Could not determine JPEG image dimensions")
                image_url = (
                    f"data:image/jpeg;base64,{b64encode(input_data).decode('ascii')}"
                )
                content = [
                    {
                        "type": "text",
                        "text": f"Image dimensions: {width} × {height} pixels.",
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": image_url},
                        "detail": "original",
                    },
                ]
            else:
                content = [
                    {
                        "type": "text",
                        "text": input_data
                        if isinstance(input_data, str)
                        else json.dumps(input_data.model_dump(mode="json")),
                    }
                ]

            result = await litellm.acompletion(
                **self.config,
                model=self.model,
                api_key=self.api_key.get_secret_value(),
                messages=[
                    {"role": "system", "content": prompt.text},
                    {"role": "user", "content": content},
                ],
                response_format=output_type,
                stream=False,
                num_retries=0,
                drop_params=False,
            )
            if (
                not isinstance(result, litellm.ModelResponse)
                or len(result.choices) != 1
            ):
                raise FatalError("Provider returned an unexpected response")
            choice = result.choices[0]
            if (
                not isinstance(choice, Choices)
                or choice.finish_reason != "stop"
                or getattr(choice.message, "refusal", None)
                or not choice.message.content
            ):
                raise FatalError("Provider did not return a complete structured answer")
            LLM._log(instruction, choice.message.content)
            return output_type.model_validate_json(
                choice.message.content, strict=True, extra="forbid"
            )
        except ValidationError as error:
            message = str(
                error.errors(
                    include_input=False, include_context=False, include_url=False
                )
            )
        except APIError as error:
            message = str(error)
        # Raising outside the handler avoids retaining unsafe exception context.
        secret = self.api_key.get_secret_value()
        if secret:
            message = message.replace(secret, "***")
        raise FatalError(message)

    async def health(self) -> bool:
        """Check the LLM is ready to user"""
        await self.query("form.llm.health_check", "Reply Ok", HealthCheckResult)
        return True


def get_llm(settings: Annotated[Settings, Depends(get_settings)]):
    return LLM(settings)
