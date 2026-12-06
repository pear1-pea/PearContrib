"""State-root resolution and layout.

Runtime state never belongs in the source checkout. The default is XDG data
storage; an explicit argument or ``PEARCONTRIB_HOME`` overrides it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .errors import ConfigError

ENV_HOME = "PEARCONTRIB_HOME"


@dataclass(frozen=True)
class StatePaths:
    root: Path
    database: Path
    artifacts: Path
    backups: Path

    @classmethod
    def for_root(cls, root: Path) -> "StatePaths":
        root = root.expanduser().resolve()
        return cls(
            root=root,
            database=root / "state.db",
            artifacts=root / "artifacts",
            backups=root / "backups",
        )

    def create(self) -> "StatePaths":
        # Keep state private to the current local user.
        for directory in (self.root, self.artifacts, self.backups):
            directory.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
        return self


def _package_repository_root() -> Path | None:
    """Best-effort detection of the checkout containing this package."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ".git").exists():
            return parent
    return None


def assert_outside_source_tree(root: Path) -> None:
    repository = _package_repository_root()
    if repository is None:
        return
    try:
        inside = root.resolve().is_relative_to(repository)
    except OSError:
        inside = False
    if inside:
        raise ConfigError(
            f"state root {root} is inside the PearContrib source tree; "
            f"set {ENV_HOME} or pass an explicit path outside the checkout"
        )


def resolve_state_root(
    explicit: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the state root using argument, env, XDG, then home defaults."""
    environ = os.environ if env is None else env
    if explicit is not None:
        candidate = Path(explicit)
    elif environ.get(ENV_HOME):
        candidate = Path(environ[ENV_HOME])
    elif environ.get("XDG_DATA_HOME"):
        candidate = Path(environ["XDG_DATA_HOME"]) / "pearcontrib"
    else:
        candidate = Path.home() / ".local" / "share" / "pearcontrib"
    root = candidate.expanduser().resolve()
    assert_outside_source_tree(root)
    return root


def paths_for(
    explicit: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> StatePaths:
    """Resolve and create the state directory layout."""
    root = resolve_state_root(explicit=explicit, env=env)
    return StatePaths.for_root(root).create()
