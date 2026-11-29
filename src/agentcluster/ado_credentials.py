"""Store one ADO credential in the Controller's private credential directory."""

import json
import os
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

from agentcluster.integrations import IntegrationProfile


class AdoCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pat: SecretStr

    @field_validator("pat")
    @classmethod
    def validate_pat(cls, secret: SecretStr) -> SecretStr:
        value = secret.get_secret_value()
        if not 20 <= len(value) <= 256 or not value.isascii() or not value.isalnum():
            raise ValueError("invalid PAT format")
        return secret


class AdoCredentialStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    @staticmethod
    def scope(profile: IntegrationProfile) -> tuple[str, str, str]:
        return (
            (profile.organization or "").casefold(),
            (profile.project or "").casefold(),
            profile.repository.casefold(),
        )

    def load(self, profile: IntegrationProfile) -> SecretStr | None:
        try:
            with self.path.open("r", encoding="utf-8") as file:
                record = json.loads(file.read(4096))
        except FileNotFoundError:
            return None
        except (ValueError, TypeError):
            raise RuntimeError("invalid Azure DevOps credential file") from None
        try:
            if tuple(record["scope"]) != self.scope(profile):
                return None
            return AdoCredential.model_validate({"pat": record["pat"]}).pat
        except (ValueError, TypeError, KeyError):
            raise RuntimeError("invalid Azure DevOps credential file") from None

    def save(
        self,
        profile: IntegrationProfile,
        credential: SecretStr,
        *,
        replace: bool = True,
    ) -> None:
        file = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.path.parent, delete=False
        )
        pending = Path(file.name)
        try:
            with file:
                json.dump(
                    {
                        "scope": self.scope(profile),
                        "pat": credential.get_secret_value(),
                    },
                    file,
                )
                file.flush()
                os.fsync(file.fileno())
            if replace:
                pending.replace(self.path)
            else:
                os.link(pending, self.path)
        finally:
            pending.unlink(missing_ok=True)
