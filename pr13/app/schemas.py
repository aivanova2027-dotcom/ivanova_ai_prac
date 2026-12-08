from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .errors import ErrorKind


class ClassifyRequest(BaseModel):
    text: str = Field(min_length=5, max_length=2000)


class ClassificationOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: Literal["Доставка", "Оплата", "Техпідтримка", "Подяка", "Скарга", "Інше"]
    sentiment: Literal["Позитивна", "Нейтральна", "Негативна"]
    draft_reply: str = Field(min_length=1, max_length=1000)
    insufficient_data: bool


class ClassifyResponse(ClassificationOutput):
    provider: str
    model: str


class ErrorResponse(BaseModel):
    kind: ErrorKind
    message: str
    retryable: bool
    request_id: str
    field_errors: list[str] = Field(default_factory=list)


class ProviderRequest(BaseModel):
    text: str = Field(min_length=5, max_length=2000)
    prompt_version: str
    request_id: str
    timeout_seconds: float | None = Field(default=None, gt=0)
    context_message: str = ""
    faq_count: int = Field(default=0, ge=0)
    estimated_context_tokens: int = Field(default=0, ge=0)
    retry_feedback: str | None = None


class ProviderResult(ClassificationOutput):
    pass


class RecordedResult(BaseModel):
    prompt_version: str
    result: ProviderResult


class StoredBudget(BaseModel):
    date: str
    requests: int = Field(ge=0)
    provider_calls: int = Field(default=0, ge=0)


class DemoExamples(BaseModel):
    categories: list[str]
    examples: dict[str, str]


class HealthResponse(BaseModel):
    status: Literal["ready"]
    version: str
    provider: str
    model: str
    mode: Literal["mock", "real", "recorded"]
    storage: str
    additional_component: str
    provider_circuit: Literal["closed", "open", "half_open"]
