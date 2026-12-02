"""Load and select the cases in the E2E suite manifest."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Literal, get_args

import yaml

E2E_DIR = Path(__file__).resolve().parents[2]
Policy = Literal["runtime-check", "explore", "expect-graceful-fail"]
ChaosMode = Literal["none", "retry-seeded", "sse-drop-seeded"]


@dataclass(frozen=True, slots=True)
class CaseSpec:
    id: str
    dataset: str
    task: str
    category: str
    suites: tuple[str, ...]
    policy: Policy
    chaos: ChaosMode = "none"
    serial: bool = False
    notes: str = ""
    agent_timeout_sec: int = 300
    verifier_timeout_sec: int = 180
    setup_timeout_sec: int = 240
    case_timeout_sec: int | None = None
    override_cpus: float | None = None
    override_memory_mb: int | None = None

    def __post_init__(self) -> None:
        if (
            not self.id
            or self.id in {".", "..", "bundle"}
            or not all(char.isascii() and (char.isalnum() or char in "-_.") for char in self.id)
        ):
            raise ValueError(f"Invalid case ID: {self.id!r}")
        if isinstance(self.suites, str) or not self.suites or not all(isinstance(s, str) and s for s in self.suites):
            raise ValueError(f"{self.id}: suites must be a nonempty list of names")
        object.__setattr__(self, "suites", tuple(self.suites))
        if self.policy not in get_args(Policy):
            raise ValueError(f"{self.id}: unknown policy {self.policy!r}")
        if self.chaos not in get_args(ChaosMode):
            raise ValueError(f"{self.id}: unknown chaos mode {self.chaos!r}")
        for field in ("agent_timeout_sec", "verifier_timeout_sec", "setup_timeout_sec", "case_timeout_sec"):
            value = getattr(self, field)
            if field == "case_timeout_sec" and value is None:
                continue
            if type(value) is not int or value < 1:
                raise ValueError(f"{self.id}: {field} must be a positive integer")

        cpus = self.override_cpus
        if cpus is not None and (type(cpus) not in (int, float) or not 0 < cpus < float("inf")):
            raise ValueError(f"{self.id}: override_cpus must be a positive finite number")
        memory = self.override_memory_mb
        if memory is not None and (type(memory) is not int or memory < 1):
            raise ValueError(f"{self.id}: override_memory_mb must be a positive integer")

    @property
    def wall_timeout_sec(self) -> int:
        if self.case_timeout_sec is not None:
            return self.case_timeout_sec
        # The host watchdog also covers cold image pulls and builds.
        return self.agent_timeout_sec + self.verifier_timeout_sec + self.setup_timeout_sec + 600


@dataclass(frozen=True, slots=True)
class SuiteConfig:
    default_model: str
    bub_acp_server_repo: str
    bub_acp_server_rev: str
    bub_acp_server_subdir: str
    cases: tuple[CaseSpec, ...]

    @classmethod
    def load(cls, path: Path = E2E_DIR / "suites.yaml") -> "SuiteConfig":
        with path.open(encoding="utf-8") as stream:
            data = yaml.safe_load(stream)
        if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
            raise TypeError(f"{path}: expected a suite mapping with a list of cases")
        try:
            cases = tuple(CaseSpec(**case) for case in data["cases"])
            config = cls(**(data | {"cases": cases}))
        except TypeError as exc:
            raise ValueError(f"{path}: invalid suite fields: {exc}") from exc
        if len({case.id for case in cases}) != len(cases):
            raise ValueError(f"{path}: duplicate case IDs")
        subdir = PurePosixPath(config.bub_acp_server_subdir)
        if subdir.is_absolute() or ".." in subdir.parts:
            raise ValueError(f"{path}: bub_acp_server_subdir must be relative to the checkout")
        return config


def select_cases(config: SuiteConfig, suite: str = "weekly", case_ids: Sequence[str] | None = None) -> list[CaseSpec]:
    """Select explicit cases regardless of suite membership, in manifest order."""
    if case_ids:
        requested = set(case_ids)
        if unknown := requested - {case.id for case in config.cases}:
            raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
        return [case for case in config.cases if case.id in requested]
    if selected := [case for case in config.cases if suite in case.suites]:
        return selected
    raise ValueError(f"No cases found for suite {suite!r}")


def default_chaos_seed() -> int:
    week = datetime.now(UTC).isocalendar()
    return week.year * 100 + week.week
