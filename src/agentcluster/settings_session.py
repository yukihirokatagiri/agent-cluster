"""Open a restricted dashboard settings session from a trusted operator account."""

import argparse
import hashlib
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from threading import Lock

import httpx

from agentcluster.client import ClientConfig

TICKET_SECONDS = 60
SESSION_SECONDS = 1800
COOKIE_NAME = "__Secure-agentcluster-settings"


class SettingsSessions:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.lock = Lock()
        self.tickets: dict[str, float] = {}
        self.sessions: dict[str, float] = {}

    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    def _issue(self, records: dict[str, float], lifetime: int) -> str:
        now = self.clock()
        for key in tuple(records):
            if records[key] <= now:
                del records[key]
        if len(records) >= 64:
            del records[next(iter(records))]
        value = secrets.token_urlsafe(32)
        records[self._digest(value)] = now + lifetime
        return value

    def issue_ticket(self) -> str:
        with self.lock:
            return self._issue(self.tickets, TICKET_SECONDS)

    def exchange(self, ticket: str) -> str | None:
        with self.lock:
            if self.tickets.pop(self._digest(ticket), 0) <= self.clock():
                return None
            return self._issue(self.sessions, SESSION_SECONDS)

    def valid(self, session: str) -> bool:
        with self.lock:
            return self.sessions.get(self._digest(session), 0) > self.clock()

    def revoke(self, session: str) -> None:
        with self.lock:
            self.sessions.pop(self._digest(session), None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    try:
        config = ClientConfig.model_validate_json(args.config.read_bytes())
        with config.connect() as client:
            ticket = (
                client.post("/v1/integrations/session-ticket")
                .raise_for_status()
                .json()["ticket"]
            )
        print(f"{config.url}#settings={ticket}")
    except (OSError, ValueError, KeyError, httpx.HTTPError) as exc:
        parser.exit(1, f"Could not open dashboard settings ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
