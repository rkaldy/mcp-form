from pydantic import BaseModel, Field

from form.llm.model import LLMBase, Name


class MatchNameRequest(BaseModel):
    new_names: list[Name] = Field(description="List of input names to match")
    existing_names: list[str] = Field(description="List names in the spreadsheet")


class Match(LLMBase):
    new_name: Name
    existing_name: str
    confidence: int = Field(
        ge=0,
        le=100,
    )


class MatchNameResponse(LLMBase):
    matches: list[Match]
