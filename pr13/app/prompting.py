import json
from dataclasses import dataclass
from pathlib import Path

from .schemas import ClassificationOutput


PROMPT_ROOT = Path(__file__).resolve().parent.parent / "prompts" / "classify"
PROMPT_FILES = {"v1.0": PROMPT_ROOT / "v1.md", "v1.1": PROMPT_ROOT / "v1.1.md"}


@dataclass(frozen=True)
class PromptSpec:
    version: str
    system_instruction: str
    temperature: float
    max_tokens: int
    schema_version: str


def load_prompt(version: str) -> PromptSpec:
    try:
        prompt_path = PROMPT_FILES[version]
    except KeyError as exc:
        raise ValueError(f"Unsupported prompt version: {version}") from exc
    content = prompt_path.read_text(encoding="utf-8")
    metadata, separator, instruction = content.partition("\n---\n")
    if not separator:
        raise ValueError(f"Prompt {version} has no metadata separator")
    values: dict[str, str] = {}
    for line in metadata.splitlines():
        key, delimiter, value = line.partition(":")
        if delimiter:
            values[key.strip()] = value.strip()
    return PromptSpec(
        version=version,
        system_instruction=instruction.strip(),
        temperature=float(values["temperature"]),
        max_tokens=int(values["max_tokens"]),
        schema_version=values["schema_version"],
    )


def provider_json_schema() -> dict:
    return ClassificationOutput.model_json_schema()


def render_provider_instruction(spec: PromptSpec) -> str:
    schema_json = json.dumps(provider_json_schema(), ensure_ascii=False, separators=(",", ":"))
    return f"{spec.system_instruction}\n\nJSON Schema (version {spec.schema_version}):\n{schema_json}"
