"""List registered nodes over authenticated HTTPS."""

import argparse
import json
import ssl
from pathlib import Path

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    HttpUrl,
    SecretStr,
    ValidationError,
    field_validator,
)

# Agents report every five seconds, which is also how long servers commonly keep
# an idle connection. Drop ours well before, to make it unlikely that a request
# is sent on a connection the server is closing.
IDLE_CONNECTION_SECONDS = 2.0


class ClientConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: HttpUrl
    ca_file: Path
    token: SecretStr

    @field_validator("url")
    @classmethod
    def https_origin(cls, value: HttpUrl) -> HttpUrl:
        if (
            value.scheme != "https"
            or value.username
            or value.password
            or value.query
            or value.fragment
            or value.path not in (None, "/")
        ):
            raise ValueError("expected an HTTPS origin")
        return value

    def connect(self) -> httpx.Client:
        return httpx.Client(
            base_url=str(self.url),
            verify=ssl.create_default_context(cafile=str(self.ca_file)),
            headers={"Authorization": "Bearer " + self.token.get_secret_value()},
            timeout=10,
            follow_redirects=False,
            trust_env=False,
            limits=httpx.Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=IDLE_CONNECTION_SECONDS,
            ),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        config = ClientConfig.model_validate_json(args.config.read_bytes())
        with config.connect() as client:
            resp = client.get("/v1/nodes")
            resp.raise_for_status()
            nodes = resp.json()
    except (OSError, ValidationError, httpx.HTTPError) as exc:
        parser.exit(1, f"Registry unavailable ({type(exc).__name__})\n")
    if args.json:
        print(json.dumps(nodes, indent=2))
        return
    print("NODE ID                               HOST  STATE  LAST SEEN")
    for node in nodes:
        identity = node["identity"]
        print(
            identity["node_id"],
            identity["hostname"],
            "online" if node["online"] else "offline",
            node["last_seen"],
        )


if __name__ == "__main__":
    main()
