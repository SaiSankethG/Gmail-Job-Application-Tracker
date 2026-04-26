from __future__ import annotations

import json
from pathlib import Path


class ProcessedMessageStore:
    def __init__(self, path: Path):
        self.path = path
        self._message_ids = self._load()

    def contains(self, message_id: str) -> bool:
        return message_id in self._message_ids

    def add(self, message_id: str) -> None:
        self._message_ids.add(message_id)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"processed_message_ids": sorted(self._message_ids)}
        self.path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _load(self) -> set[str]:
        if not self.path.exists():
            return set()
        with self.path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return set(data.get("processed_message_ids", []))

