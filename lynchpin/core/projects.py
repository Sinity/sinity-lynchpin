"""Project registry — single source of truth for all project metadata."""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

ProjectClassifier = Callable[[str], Optional[str]]
PROJECT_ROOT = Path("/realm/project")
ARCHIVED_PROJECT_ROOT = Path("/realm/archive/code-history/repos/mine")
# Raw paths recorded before a move still identify their original project.
PROJECT_DIRECTORY_MARKERS = ("/development/project/", "/realm/project/", "/realm/projects/")


@dataclass(frozen=True)
class ProjectEntry:
    name: str
    # ``None`` means the AgentCTL project registry owns the checkout location.
    path: str | None
    era: str  # "pre-ai" | "mixed" | "ai"
    active: bool
    extensions: tuple[str, ...]
    classify: Optional[ProjectClassifier]


# ── File classifiers ──────────────────────────────────────────────────────────

def _skip_common(path: str) -> bool:
    parts = Path(path).parts
    if not parts:
        return True
    lowered = {p.lower() for p in parts}
    return bool(lowered & {
        ".git", ".direnv", ".claude", "node_modules", "target",
        "dist", "build", "coverage", "artefacts", "__pycache__",
    })


def classify_sinex(path: str) -> str | None:
    if _skip_common(path):
        return None
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    if ".sqlx/" in path:
        return None
    if "tests/" in path or path.endswith("_test.rs"):
        return "tests"
    if "docs/" in path or path.endswith(".md"):
        return "docs"
    if ext in {"nix", "toml", "yaml", "yml", "json"}:
        return "config"
    if Path(path).name.lower() in {"justfile", ".gitignore", ".envrc", "cargo.lock"}:
        return "config"
    return "src"


def classify_sinnix(filename: str) -> str | None:
    if _skip_common(filename):
        return None
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if "/docs/" in filename or filename.startswith("docs/"):
        return "docs"
    if ext in {"md", "mdx", "rst", "txt"}:
        return "docs"
    if filename.startswith("host/") or "/host/" in filename:
        return "host"
    if filename.startswith("flake/") or filename in {"flake.nix", "flake.lock"}:
        return "flake"
    if filename.startswith("modules/") or "/modules/" in filename:
        return "module"
    return "other"


def classify_sinity_analysis(filename: str) -> str | None:
    if _skip_common(filename):
        return None
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if "/docs/" in filename or filename.startswith("docs/"):
        return "docs"
    if ext in {"md", "mdx", "rst", "txt"}:
        return "docs"
    if filename.startswith("tests/") or "/tests/" in filename:
        return "tests"
    if filename.startswith("lynchpin/"):
        return "analysis"
    if ext in {"nix", "toml", "yaml", "yml", "json"}:
        return "config"
    if Path(filename).name.lower() in {"justfile", ".gitignore", ".envrc", "pyproject.toml"}:
        return "config"
    return "other"


def classify_knowledgebase(filename: str) -> str | None:
    if _skip_common(filename):
        return None
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in {"nix", "toml", "yaml", "yml", "json"}:
        return "config"
    if Path(filename).name.lower() in {"justfile", ".gitignore", ".envrc"}:
        return "config"
    return "docs"


def classify_rust_simple(filename: str) -> str | None:
    if _skip_common(filename):
        return None
    basename = Path(filename).name.lower()
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if "/tests/" in filename or "/test/" in filename or filename.startswith(("tests/", "test/")):
        return "tests"
    if basename.endswith(("_test.rs", "_tests.rs")) or re.match(r"(test_.*|.*_test|.*_tests)\.", basename):
        return "tests"
    if "/docs/" in filename or filename.startswith("docs/") or ext in {"md", "mdx", "rst", "txt"}:
        return "docs"
    if ext in {"nix", "toml", "yaml", "yml"}:
        return "config"
    if basename in {"justfile", ".gitignore", ".envrc"}:
        return "config"
    return "src"


# ── Project registry ──────────────────────────────────────────────────────────

ALL_PROJECTS: dict[str, ProjectEntry] = {
    # Active; registry-owned checkouts resolve through ``agentctl project list``.
    "sinex": ProjectEntry("sinex", None, "ai", True, (".rs",), classify_sinex),
    "sinnix": ProjectEntry("sinnix", None, "mixed", True, (".nix",), classify_sinnix),
    "sinity-lynchpin": ProjectEntry("sinity-lynchpin", None, "ai", True, (".py",), classify_sinity_analysis),
    "polylogue": ProjectEntry("polylogue", None, "ai", True, (".rs",), classify_rust_simple),
    "polylogue-sinex-common": ProjectEntry("polylogue-sinex-common", None, "ai", True, (".rs",), classify_rust_simple),
    "intercept-bounce": ProjectEntry("intercept-bounce", "/realm/project/intercept-bounce/repo", "ai", True, (".rs",), classify_rust_simple),
    "scribe-tap": ProjectEntry("scribe-tap", "/realm/project/scribe-tap/repo", "ai", True, (".c", ".h", ".py"), classify_rust_simple),
    "knowledgebase": ProjectEntry("knowledgebase", "/realm/project/knowledge-system/history/vault-repository", "ai", False, (), classify_knowledgebase),
    # Archived histories; "@owner/..." resolves beside the owner's checkout.
    "sinex-target-vision": ProjectEntry("sinex-target-vision", "@sinex/history/sinex-target-vision/repo", "ai", True, (".rs", ".py", ".md"), classify_rust_simple),
    "knowledge-extract": ProjectEntry("knowledge-extract", "knowledge-extract", "ai", False, (".py",), classify_rust_simple),
    "pwrank": ProjectEntry("pwrank", "pwrank", "pre-ai", False, (".py", ".vue", ".js"), classify_rust_simple),
    "WSoC13-SpaceCombat-Game": ProjectEntry("WSoC13-SpaceCombat-Game", "WSoC13-SpaceCombat-Game", "pre-ai", False, (".cpp", ".h"), None),
    "UselessOS": ProjectEntry("UselessOS", "UselessOS", "pre-ai", False, (".cpp", ".h", ".s"), None),
    "Entity-Component-System": ProjectEntry("Entity-Component-System", "Entity-Component-System", "pre-ai", False, (".cpp", ".hpp"), None),
    "TabHistory-ChromeExtension": ProjectEntry("TabHistory-ChromeExtension", "TabHistory-ChromeExtension", "pre-ai", False, (".js", ".html"), None),
    "BakeryRecipeManager": ProjectEntry("BakeryRecipeManager", "BakeryRecipeManager", "pre-ai", False, (".cpp", ".h"), None),
    "Studia-Picture-Binner-CSharp-Desktop-App": ProjectEntry("Studia-Picture-Binner-CSharp-Desktop-App", "Studia-Picture-Binner-CSharp-Desktop-App", "pre-ai", False, (".cs",), None),
    "Technikum-Praktyki-Przebiegi-Django": ProjectEntry("Technikum-Praktyki-Przebiegi-Django", "Technikum-Praktyki-Przebiegi-Django", "pre-ai", False, (".py", ".html"), None),
}

# AgentCTL project ids that differ from Lynchpin project names.
_REGISTRY_IDS = {
    "lynchpin": "sinity-lynchpin",
    "polylogue_sinex_common": "polylogue-sinex-common",
    "target-vision": "sinex-target-vision",
    "target vision": "sinex-target-vision",
}


_PROJECT_ALIASES = {
    "polylogue_cl": "polylogue",
    "polylogue-cl": "polylogue",
    "__lynchpin_exported": "sinity-lynchpin",
    "lynchpin": "sinity-lynchpin",
    "sinity_lynchpin": "sinity-lynchpin",
    "polylogue_sinex_common": "polylogue-sinex-common",
    "target-vision": "sinex-target-vision",
    "target vision": "sinex-target-vision",
}

def _prefix_aliases() -> tuple[tuple[str, str], ...]:
    """Worktree and branch-named fragments such as ``sinnix-feature``.

    Longest stem first, so ``polylogue-sinex-common-x`` names its own project
    instead of folding into ``polylogue``.
    """
    stems = {name.lower(): name for name, entry in ALL_PROJECTS.items() if entry.active}
    stems.update(
        (alias, project) for alias, project in _PROJECT_ALIASES.items()
        if " " not in alias and not alias.startswith("_")
    )
    return tuple(
        (stem + "-", project)
        for stem, project in sorted(stems.items(), key=lambda item: len(item[0]), reverse=True)
    )


_PROJECT_PREFIX_ALIASES = _prefix_aliases()


def canonical_project_name(value: object, *, include_inactive: bool = False) -> str | None:
    """Return a known project name for a raw repo/path/title fragment.

    This is intentionally conservative: unknown fragments are not projects.
    It prevents analysis rows from treating UUIDs, temporary conversation
    directories, or arbitrary terminal CWD leaves as first-class projects.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    text = text.rstrip("/").removesuffix(".git")
    text = text.split("#", 1)[0]

    marker = next((root for root in PROJECT_DIRECTORY_MARKERS if root in text), None)
    if marker is not None:
        rel = text.split(marker, 1)[1]
        head = rel.split("/", 1)[0]
        if head == "_inactive":
            return None
        text = head
    elif "/" in text:
        text = text.rsplit("/", 1)[-1]

    cleaned = text.rstrip(";").rstrip("_").strip()
    if not cleaned or cleaned in {".", "..", "~", "_inactive"}:
        return None
    lowered = cleaned.lower()

    if lowered in ALL_PROJECTS and (include_inactive or ALL_PROJECTS[lowered].active):
        return lowered
    alias = _PROJECT_ALIASES.get(lowered)
    if alias:
        return alias
    for prefix, project in _PROJECT_PREFIX_ALIASES:
        if lowered.startswith(prefix):
            return project
    return None


class UnknownProjectError(ValueError):
    """A project selection names values that identify no known project."""

    def __init__(self, values: Sequence[str]) -> None:
        self.values = tuple(values)
        super().__init__(
            "unknown project selection: " + ", ".join(repr(value) for value in self.values)
        )


def resolve_project_selection(values: Sequence[str] | None) -> tuple[str, ...] | None:
    """Resolve a caller's project selection without widening it.

    ``None`` (omitted) selects every project. An explicitly empty sequence
    selects none. Every value must name a known project; an unresolved value
    raises :class:`UnknownProjectError` instead of being dropped, because
    dropping it would turn a narrow selection into an unrestricted one.
    """
    if values is None:
        return None
    if isinstance(values, str):
        values = (values,)
    resolved: set[str] = set()
    unknown: list[str] = []
    for value in values:
        project = canonical_project_name(value, include_inactive=True)
        if project is None:
            unknown.append(str(value))
        else:
            resolved.add(project)
    if unknown:
        raise UnknownProjectError(unknown)
    return tuple(sorted(resolved))


def project_for_checkout_name(name: str) -> str | None:
    """Return the active project whose checkout directory is exactly ``name``.

    Unlike :func:`canonical_project_name`, no prefix or substring alias
    applies: ``sinnix-unrelated`` is not ``sinnix``. Only a registered name or
    an exact alias (a former checkout name) identifies a checkout.
    """
    lowered = name.strip().lower()
    if lowered in ALL_PROJECTS and ALL_PROJECTS[lowered].active:
        return lowered
    return _PROJECT_ALIASES.get(lowered)


@functools.cache
def registry_project_roots() -> Mapping[str, Path]:
    """Return checkout roots declared by the AgentCTL project registry.

    An unavailable registry yields an empty mapping; :func:`project_path` then
    reports each registry-owned project as unavailable instead of guessing.
    """
    try:
        result = subprocess.run(
            ["agentctl", "project", "list", "--json"],
            capture_output=True, text=True, timeout=30, check=True,
        )
        payload = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    roots: dict[str, Path] = {}
    for item in payload.get("projects", ()):
        project_id, root = item.get("id"), item.get("root")
        if not project_id or not root:
            continue
        name = _REGISTRY_IDS.get(project_id, project_id)
        if name in ALL_PROJECTS:
            roots[name] = Path(root)
    return roots


def project_path(name: str) -> Path:
    """Return the local checkout path for a registered project.

    Resolution order: an explicit environment override, the AgentCTL project
    registry, then the entry's fixed path (archived histories resolve under
    :data:`ARCHIVED_PROJECT_ROOT` or beside their owner's checkout). Raises :class:`SourceUnavailableError`
    when no location is known; the returned path may still be absent.
    """
    from .errors import SourceUnavailableError

    entry = ALL_PROJECTS[name]
    configured = os.environ.get(f"{name.upper().replace('-', '_')}_ROOT")
    if name == "sinnix":
        configured = os.environ.get("LYNCHPIN_SINNIX_ROOT", configured)
    if configured:
        return Path(configured).resolve()
    registered = registry_project_roots().get(name)
    if registered is not None:
        return registered.resolve()
    if entry.path is None:
        raise SourceUnavailableError(
            name,
            reason=f"not in the AgentCTL project registry and no {name.upper().replace('-', '_')}_ROOT override",
        )
    if entry.path.startswith("@"):
        owner, _, relative = entry.path[1:].partition("/")
        return (project_path(owner).parent / relative).resolve()
    path = Path(entry.path)
    if not path.is_absolute():
        path = ARCHIVED_PROJECT_ROOT / path
    return path.resolve()


def resolvable_project_paths() -> dict[str, Path]:
    """Return every registered project whose checkout location is known."""
    from .errors import SourceUnavailableError

    paths: dict[str, Path] = {}
    for name in ALL_PROJECTS:
        try:
            paths[name] = project_path(name)
        except SourceUnavailableError:
            continue
    return paths


def project_checkout(name: str) -> Path:
    """Return an existing checkout for ``name`` or raise SourceUnavailableError."""
    from .errors import SourceUnavailableError

    path = project_path(name)
    if not path.is_dir():
        raise SourceUnavailableError(name, path=str(path), reason="project checkout is missing")
    return path


# ── ProjectProfile (used by analysis/projects/) ──────────────────────────────


@dataclass(frozen=True)
class ProjectProfile:
    name: str
    path: Path
    classify: ProjectClassifier
    categories: tuple[str, ...]
    colors: dict[str, str]
    extra_ignore: tuple[str, ...] = ()


def project_profiles() -> dict[str, ProjectProfile]:
    rust_colors = {"src": "#5470c6", "tests": "#91cc75", "docs": "#fac858", "config": "#ee6666"}
    analysis_colors = {"analysis": "#2f7fff", "tests": "#79c753", "docs": "#ffb000", "config": "#f46d43", "other": "#7a8ca5"}
    docs_colors = {"docs": "#ffb000", "config": "#f46d43", "other": "#7a8ca5"}
    return {
        "sinex": ProjectProfile("sinex", project_path("sinex"), classify_sinex, ("src", "tests", "docs", "config"), rust_colors),
        "sinex-target-vision": ProjectProfile("sinex-target-vision", project_path("sinex-target-vision"), classify_rust_simple, ("src", "tests", "docs", "config"), rust_colors),
        "polylogue": ProjectProfile("polylogue", project_path("polylogue"), classify_rust_simple, ("src", "tests", "docs", "config"), rust_colors),
        "intercept-bounce": ProjectProfile("intercept-bounce", project_path("intercept-bounce"), classify_rust_simple, ("src", "tests", "docs", "config"), rust_colors),
        "scribe-tap": ProjectProfile("scribe-tap", project_path("scribe-tap"), classify_rust_simple, ("src", "tests", "docs", "config"), rust_colors),
        "polylogue-sinex-common": ProjectProfile("polylogue-sinex-common", project_path("polylogue-sinex-common"), classify_rust_simple, ("src", "tests", "docs", "config"), rust_colors),
        "sinnix": ProjectProfile("sinnix", project_path("sinnix"), classify_sinnix, ("module", "host", "flake", "docs", "other"), {"module": "#5470c6", "host": "#91cc75", "flake": "#fac858", "docs": "#ee6666", "other": "#73c0de"}),
        "sinity-lynchpin": ProjectProfile("sinity-lynchpin", project_path("sinity-lynchpin"), classify_sinity_analysis, ("analysis", "tests", "docs", "config", "other"), analysis_colors),
        "knowledgebase": ProjectProfile("knowledgebase", project_path("knowledgebase"), classify_knowledgebase, ("docs", "config", "other"), docs_colors, extra_ignore=("archive/**",)),
    }
