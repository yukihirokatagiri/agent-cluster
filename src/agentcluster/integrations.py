"""Non-secret defaults for operator-side issue integrations."""

import re
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

type Provider = Literal["github", "ado"]
type ScopeName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]


class IntegrationProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: Provider
    repository: ScopeName
    organization: ScopeName | None = None
    project: ScopeName | None = None
    effort: Literal["low", "medium", "high"] = "low"

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if self.provider == "github":
            if (
                self.organization is not None
                or self.project is not None
                or not re.fullmatch(
                    r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}", self.repository
                )
                or self.repository.split("/")[1] in {".", ".."}
            ):
                raise ValueError("GitHub repository must be OWNER/REPO")
        elif (
            not self.organization
            or not re.fullmatch(r"[A-Za-z0-9-]+", self.organization)
            or not self.project
            or any(
                name in {".", ".."} or re.search(r"[/\\\x00-\x1f\x7f]", name)
                for name in (self.project, self.repository)
            )
        ):
            raise ValueError(
                "ADO requires a valid organization, project, and repository name"
            )
        return self
