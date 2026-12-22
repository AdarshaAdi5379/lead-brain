from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.net.url_guard import validate_public_http_url

TaskType = Literal["lead_finder", "crawl", "extract", "research", "monitor", "transform"]
Output = Literal["leads", "csv", "json", "jsonl", "markdown", "report", "raw"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class BusinessSource(Contract):
    type: Literal["business"]
    category: str = Field(min_length=1, max_length=120)
    location: str = Field(min_length=1, max_length=160)
    country: str | None = Field(default=None, min_length=2, max_length=80)
    provider: Literal["auto", "overture", "osm"] = "auto"
    mode: Literal["new_website", "mixed", "redesign", "technical_fix", "general"] = "new_website"
    new_percent: int | None = Field(default=None, ge=0, le=100)

    @field_validator("category", "location", "country")
    @classmethod
    def check_text(cls, value):
        if value is not None and not value.isprintable():
            raise ValueError("Expected printable text")
        return value

    @model_validator(mode="after")
    def check_ratio(self):
        if self.new_percent is not None and self.mode != "mixed":
            raise ValueError("Only mixed discovery supports a ratio")
        return self


class UrlSource(Contract):
    type: Literal["url", "document", "rss", "sitemap"]
    url: str = Field(min_length=1, max_length=2048)

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        # Offline syntax check only. Retrieval must repeat destination checks.
        return validate_public_http_url(value, resolve_dns=False)


class SearchSource(Contract):
    type: Literal["search"]
    query: str = Field(min_length=1, max_length=512, pattern=r"^[^\x00-\x1f]+$")


class MapsSource(Contract):
    @field_validator("category", "location", "country")
    @classmethod
    def check_text(cls, value):
        return BusinessSource.check_text(value)

    type: Literal["maps"]
    category: str = Field(min_length=1, max_length=120)
    location: str = Field(min_length=1, max_length=160)
    country: str = Field(min_length=2, max_length=80)
    provider: Literal["auto", "osm", "overture"] = "auto"


Identifier = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]
SafeText = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\x00]+$")]


class StoredSource(Contract):
    type: Literal["stored"]
    job_id: Identifier


Source = Annotated[StoredSource | BusinessSource | MapsSource | UrlSource | SearchSource, Field(discriminator="type")]


class Scope(Contract):
    allowed_domains: list[Annotated[str, Field(max_length=253, pattern=r"^[a-zA-Z0-9.-]+$")]] = Field(
        default_factory=list, max_length=50)
    @field_validator("allowed_domains")
    @classmethod
    def domains(cls, values):
        import re
        if any(not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
               for domain in values for label in domain.split(".")):
            raise ValueError("Expected exact hostnames")
        return sorted(set(value.lower() for value in values))

    max_depth: int = Field(default=0, ge=0, le=10)
    follow_external_links: bool = False


class Rule(Contract):
    type: Literal["json", "jsonld", "metadata", "css", "xpath", "text", "column", "source_url"]
    path: SafeText | None = None
    selector: SafeText | None = None
    attribute: SafeText | None = None

    @model_validator(mode="after")
    def valid_expression(self):
        if self.type in {"css", "xpath"}:
            if not self.selector or self.path:
                raise ValueError("Selector required")
            if self.type == "css":
                import soupsieve
                try:
                    soupsieve.compile(self.selector)
                except Exception as exc:
                    raise ValueError("Invalid CSS") from exc
            else:
                from lxml import etree
                try:
                    etree.XPath(self.selector, regexp=False)
                except etree.XPathError as exc:
                    raise ValueError("Invalid XPath") from exc
        elif self.selector or (self.type in {"metadata", "column"} and not self.path):
            raise ValueError("Invalid path")
        if self.type == "source_url" and self.path:
            raise ValueError("Source URL requires no path")
        if self.attribute and self.type != "css":
            raise ValueError("Attributes require CSS")
        return self


class ExtractionField(Contract):
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    type: Literal["string", "text", "integer", "number", "boolean", "date", "datetime",
                  "url", "email", "phone", "currency", "enum", "array", "object"]
    required: bool = False
    extractors: list[Rule] = Field(default_factory=list, max_length=5)
    minimum: float | None = Field(default=None, allow_inf_nan=False)
    maximum: float | None = Field(default=None, allow_inf_nan=False)
    max_length: int = Field(default=4096, ge=1, le=16000)
    choices: list[SafeText] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def bounds(self):
        if self.minimum is not None or self.maximum is not None:
            if self.type not in {"integer", "number", "currency"}:
                raise ValueError("Bounds require a numeric field")
            if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
                raise ValueError("Invalid bounds")
        if (self.type == "enum") != bool(self.choices):
            raise ValueError("Enum choices required")
        return self


class ExtractionSchema(Contract):
    version: int = Field(default=1, ge=1, le=1)
    dataset_id: Identifier | None = None
    name: SafeText = "Extracted records"
    rows: Literal["auto", "document", "json", "jsonld", "table", "css", "xpath"] = "auto"
    row_path: SafeText | None = None
    identity: list[SafeText] = Field(default_factory=list, max_length=10)
    fields: list[ExtractionField] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def distinct_names(self):
        if len({field.name.casefold() for field in self.fields}) != len(self.fields):
            raise ValueError("Duplicate extraction field")
        if set(self.identity) - {field.name for field in self.fields}:
            raise ValueError("Unknown identity field")
        if self.rows == "table" and self.row_path:
            Rule(type="css", selector=self.row_path)
        if self.rows in {"css", "xpath"}:
            Rule(type=self.rows, selector=self.row_path)
        return self


class Budget(Contract):
    max_pages: int | None = Field(default=None, ge=1, le=10000)
    max_duration_seconds: int | None = Field(default=None, ge=1, le=604800)
    max_download_bytes: int | None = Field(default=None, ge=1, le=10_000_000_000)
    batch_size: int | None = Field(default=None, ge=1, le=200)


class Completion(Contract):
    target_records: int = Field(default=50, ge=1, le=1000)
    on_shortfall: Literal["ask_user", "finish_partial"] = "ask_user"


class AIOptions(Contract):
    destination: Literal["local", "cloud"] | None = None
    mode: Literal["disabled", "optional"] = "disabled"


class ManualTask(Contract):
    version: int = Field(ge=1, le=1)
    type: TaskType
    objective: SafeText | None = None
    sources: list[Source] = Field(min_length=1, max_length=100)
    scope: Scope = Field(default_factory=Scope)
    extraction: ExtractionSchema = Field(default_factory=ExtractionSchema)
    outputs: list[Output] = Field(min_length=1, max_length=7)
    execution: Budget = Field(default_factory=Budget)
    completion: Completion = Field(default_factory=Completion)
    ai: AIOptions = Field(default_factory=AIOptions)

    @model_validator(mode="after")
    def research_contract(self):
        if self.type != "research":
            if self.objective is not None:
                raise ValueError("Only research accepts an objective")
            return self
        from .research import terms
        if not self.objective or not self.objective.isprintable() or not terms(self.objective):
            raise ValueError("Research requires a topic")
        schema = ExtractionSchema(name="Research evidence", identity=["source"], fields=[
            ExtractionField(name="passage", type="text", max_length=16000, required=True,
                            extractors=[Rule(type="text")]),
            ExtractionField(name="source", type="url", required=True, extractors=[Rule(type="source_url")])])
        if self.extraction not in (ExtractionSchema(), schema):
            raise ValueError("Research uses a fixed evidence schema")
        self.extraction = schema
        return self

    @field_validator("outputs")
    @classmethod
    def distinct_outputs(cls, values):
        if len(values) != len(set(values)):
            raise ValueError("Duplicate outputs")
        return values
