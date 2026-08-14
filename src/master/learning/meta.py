from __future__ import annotations

import json
from pathlib import Path

from master.core.models import now_iso


class MetaLearner:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.log_path = directory / "interventions.jsonl"
        self.preferences_path = directory / "preferences.md"
        self.behavior_path = directory / "behavior.json"

    def record(
        self,
        text: str,
        category: str = "correction",
        radical: bool = False,
        effect_id: str | None = None,
    ) -> None:
        if effect_id is not None and self.has_effect(effect_id):
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        entry = {
            "created_at": now_iso(),
            "category": category,
            "radical": radical,
            "text": text.strip(),
        }
        if effect_id is not None:
            entry["effect_id"] = effect_id
        with self.log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, sort_keys=True) + "\n")
        if not self.preferences_path.exists():
            self.preferences_path.write_text("# Master meta preferences\n\n", encoding="utf-8")
        with self.preferences_path.open("a", encoding="utf-8") as stream:
            stream.write(f"- {entry['created_at']} [{category}] {entry['text']}\n")
        self._learn_behavior(text)

    def has_effect(self, effect_id: str) -> bool:
        if not self.log_path.exists():
            return False
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict) and entry.get("effect_id") == effect_id:
                return True
        return False

    def prompt(self) -> str:
        if not self.preferences_path.exists():
            return ""
        return self.preferences_path.read_text(encoding="utf-8")

    def behavior(self) -> dict[str, float]:
        if not self.behavior_path.exists():
            return {}
        try:
            data = json.loads(self.behavior_path.read_text(encoding="utf-8"))
            return {str(key): float(value) for key, value in data.items()}
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}

    def _learn_behavior(self, text: str) -> None:
        lowered = text.casefold()
        behavior = self.behavior()
        current = behavior.get("batch_window", 0.25)
        if "notif" in lowered and any(
            phrase in lowered for phrase in ("too much", "too many", "less", "too often")
        ):
            behavior["batch_window"] = min(5.0, current + 0.5)
        elif "notif" in lowered and any(
            phrase in lowered for phrase in ("more often", "faster", "immediately")
        ):
            behavior["batch_window"] = max(0.0, current - 0.25)
        else:
            return
        self.behavior_path.write_text(
            json.dumps(behavior, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
