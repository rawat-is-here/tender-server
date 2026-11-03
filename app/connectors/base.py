from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from app.ingestion.dedup import IncomingTender


@dataclass(slots=True)
class RawPortalPayload:
    """Raw data fetched from a portal before normalisation."""

    source_code: str
    items: list[dict[str, Any]] = field(default_factory=list)


class BaseConnector(ABC):
    """Contract implemented by every isolated portal connector."""

    def __init__(self, source_code: str, base_url: str, timeout_seconds: int = 25) -> None:
        self.source_code = source_code
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    @abstractmethod
    def fetch_listings(self) -> RawPortalPayload:
        """Fetch raw tender records from the portal."""

    @abstractmethod
    def parse_listings(self, payload: RawPortalPayload) -> list[IncomingTender]:
        """Parse raw portal payload into normalised IncomingTender objects."""

    @abstractmethod
    def health_check(self) -> bool:
        """Verify basic reachability of the portal."""
