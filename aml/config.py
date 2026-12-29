"""Read config.yaml and flatten one profile into the keys the SQL views use."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
# Written to their own tables, not to rule_config.
TABLE_KEYS = {"fx_to_base", "channels", "holidays"}


def load_config(profile: str = "US", path: Path | None = None) -> dict:
    raw = yaml.safe_load((path or ROOT / "config.yaml").read_text(encoding="utf-8"))
    if profile not in raw["profiles"]:
        raise ValueError(f"Unknown profile {profile!r}. Choose from {sorted(raw['profiles'])}")
    return {"profile": profile, "data": raw["data"], **raw["profiles"][profile]}


def rule_rows(cfg: dict) -> list[tuple[str, str]]:
    """{'r2': {'min_count': 3}} becomes [('r2.min_count', '3')]."""
    rows = [("as_of_date", str(cfg["data"]["as_of_date"]))]

    def walk(node: dict, prefix: str) -> None:
        for key, value in node.items():
            if key in TABLE_KEYS or key == "data":
                continue
            if isinstance(value, dict):
                walk(value, f"{prefix}{key}.")
            elif value is None:
                raise ValueError(f"config.yaml: {prefix}{key} has no value")
            else:
                rows.append((prefix + key, str(value)))

    walk(cfg, "")
    return rows
