"""Bundled recipe workflows for practical freellmpool tasks."""

from __future__ import annotations

import glob
import itertools
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from string import Template
from typing import Any

from .mode import WiseQuotaExhausted, declared_quota_exhausted, wise_prompt_target
from .models import reply_usage, text_output_error
from .panel import DEFAULT_MAX_TOKENS, messages_from_prompt, render_panel_markdown, run_panel
from .roles import get_role
from .router import Pool

RECIPE_SCHEMA_VERSION = "1.0.0"

# Bounds for ``--path`` recipes. The text is pasted into a prompt for a third-party
# provider, so a broad glob must not read a whole disk or an unbounded file.
_MAX_PATH_MATCHES = 500
_MAX_PATH_FILES = 200
_MAX_PATH_FILE_BYTES = 256 * 1024
_MAX_PATH_TOTAL_BYTES = 1024 * 1024
# Credential-shaped files that are never pasted into a prompt, whatever the glob says.
_SECRET_FILE_NAMES = frozenset(
    {
        ".netrc",
        ".pgpass",
        ".git-credentials",
        ".npmrc",
        ".pypirc",
        "credentials",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)
_SECRET_DIR_NAMES = frozenset({".ssh", ".gnupg", ".aws", ".docker", ".kube"})
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


class RecipeError(ValueError):
    """Base class for actionable recipe errors."""


class UnknownRecipeError(RecipeError):
    def __init__(self, name: str):
        super().__init__(f"unknown recipe '{name}'")
        self.name = name


class MissingRecipeInputError(RecipeError):
    pass


class RecipePathError(RecipeError):
    """A ``--path`` glob reached outside the approved root or only matched secrets,
    or an explicitly named input file is a credential file."""


class MissingRecipeVariableError(RecipeError):
    def __init__(self, names: list[str]):
        super().__init__(f"missing recipe variable(s): {', '.join(names)}")
        self.names = tuple(names)


@dataclass(frozen=True)
class Recipe:
    name: str
    version: str
    description: str
    role: str
    prompt_template: str
    variables: tuple[str, ...]
    input_mode: str
    output_mode: str
    example: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Recipe:
        if data.get("schema_version") != RECIPE_SCHEMA_VERSION:
            raise RecipeError(f"unsupported recipe schema version for {data.get('name', '?')}")
        required = (
            "name",
            "version",
            "description",
            "role",
            "prompt_template",
            "variables",
            "input_mode",
            "output_mode",
            "example",
        )
        missing = [key for key in required if key not in data]
        if missing:
            raise RecipeError(f"recipe {data.get('name', '?')} missing field(s): {', '.join(missing)}")
        variables = data["variables"]
        if not isinstance(variables, list) or not all(isinstance(v, str) for v in variables):
            raise RecipeError(f"recipe {data['name']} has invalid variables")
        return cls(
            name=str(data["name"]),
            version=str(data["version"]),
            description=str(data["description"]),
            role=str(data["role"]),
            prompt_template=str(data["prompt_template"]),
            variables=tuple(variables),
            input_mode=str(data["input_mode"]),
            output_mode=str(data["output_mode"]),
            example=str(data["example"]),
        )

    def summary(self) -> dict[str, str]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "role": self.role,
            "input_mode": self.input_mode,
            "output_mode": self.output_mode,
            "example": self.example,
        }


@dataclass(frozen=True)
class RecipeRun:
    recipe: Recipe
    output: str
    provider_id: str | None = None
    model: str | None = None
    prompt: str = ""
    usage: dict[str, int] = field(default_factory=dict, hash=False)
    finish_reason: str | None = None
    panel_targets: tuple[tuple[str, str], ...] = ()


def list_recipes() -> list[Recipe]:
    recipes = [_load_recipe(path) for path in _recipe_paths()]
    return sorted(recipes, key=lambda recipe: recipe.name)


def list_recipes_json() -> dict[str, Any]:
    return {
        "schema_version": RECIPE_SCHEMA_VERSION,
        "recipes": [recipe.summary() for recipe in list_recipes()],
    }


def get_recipe(name: str) -> Recipe:
    for recipe in list_recipes():
        if recipe.name == name:
            return recipe
    raise UnknownRecipeError(name)


def render_recipe(recipe: Recipe) -> str:
    return "\n".join(
        [
            f"{recipe.name} ({recipe.version})",
            recipe.description,
            f"role: {recipe.role}",
            f"input: {recipe.input_mode}",
            f"output: {recipe.output_mode}",
            f"example: {recipe.example}",
        ]
    )


def collect_recipe_input(
    recipe: Recipe,
    *,
    prompt: str = "",
    stdin: str = "",
    input_file: str | None = None,
    path: str | None = None,
    path_root: Path | None = None,
    cwd: str | Path | None = None,
) -> tuple[str, str | None]:
    """Collect a recipe's input text.

    ``path_root`` confines a path-input glob to one directory tree (symlinks are
    resolved first). The MCP tool passes :func:`project_root`; the CLI and local
    job queue run with the user's own authority and pass ``None``. Credential
    files and the freellmpool config directory are skipped either way.
    A relative ``input_file`` or glob is read from ``cwd`` (default: the current
    directory); a queued job passes the directory it was queued from.
    """
    if recipe.input_mode == "path":
        if not path:
            raise MissingRecipeInputError(
                f"recipe '{recipe.name}' requires --path <glob>; prompt/stdin/--input are not enough"
            )
        return _path_payload(path, root=path_root, cwd=cwd), path

    if input_file:
        return read_input_file(input_file, cwd=cwd), None
    if stdin.strip():
        return stdin, None
    if prompt.strip():
        return prompt, None
    raise MissingRecipeInputError(
        f"recipe '{recipe.name}' requires prompt text, stdin, --input <file>, or --path <glob>"
    )


def render_prompt(recipe: Recipe, variables: dict[str, str]) -> str:
    missing = [name for name in recipe.variables if not (variables.get(name) or "").strip()]
    if missing:
        raise MissingRecipeVariableError(missing)
    try:
        return Template(recipe.prompt_template).substitute(variables)
    except KeyError as exc:
        raise MissingRecipeVariableError([str(exc).strip("'")]) from exc


def run_recipe(
    pool: Pool,
    recipe: Recipe,
    *,
    input_text: str,
    path: str | None = None,
    validation_output: str | None = None,
    opinions: int = 3,
    synthesize: bool = False,
    max_tokens: int | None = None,
    timeout: float = 90.0,
    quota_snapshot: Mapping[str, int] | None = None,
    before_dispatch: Callable[[int], None] | None = None,
) -> RecipeRun:
    variables = {
        "input": input_text,
        "path": path or "",
        "validation_output": validation_output or "",
    }
    prompt = render_prompt(recipe, variables)
    role = get_role(recipe.role)
    panel = recipe.output_mode == "panel"
    system = role.system_prefix if role is not None else None
    if max_tokens is None:
        max_tokens = role.max_tokens if role is not None else None
    if max_tokens is None:
        max_tokens = DEFAULT_MAX_TOKENS if panel else 1024
    task = role.task if role is not None else None
    temperature = role.temperature if role and role.temperature is not None else 0.0

    if panel:
        result = run_panel(
            pool,
            prompt=prompt,
            n=opinions,
            system=system,
            routing=role.routing if role is not None else "quality",
            max_tokens=max_tokens,
            temperature=temperature,
            task=task,
            timeout=timeout,
            synthesize=synthesize,
            quota_snapshot=quota_snapshot,
            before_dispatch=before_dispatch,
        )
        if not result.successful_answers:
            # A report headed "0 free models" is not a result; callers (MCP,
            # CLI, jobs) turn RecipeError into a failure instead of a success.
            reasons = "; ".join(
                f"{answer.provider_id}/{answer.model}: {answer.error}"
                for answer in result.answers
                if answer.error
            )
            detail = reasons[:500] if reasons else "no eligible provider"
            if not result.answers and quota_snapshot is not None:
                messages = messages_from_prompt(prompt, system)
                if declared_quota_exhausted(pool.rank_targets(messages), quota_snapshot):
                    raise WiseQuotaExhausted
                detail = "no eligible provider with local quota in wise mode"
            raise RecipeError(f"no free model answered ({detail})")
        return RecipeRun(
            recipe=recipe, output=render_panel_markdown(result), prompt=prompt, usage=result.usage,
            panel_targets=result.targets,
        )

    routing = role.routing if role is not None else None
    target = wise_prompt_target(
        pool, prompt, system=system, routing=routing, task=task, max_tokens=max_tokens,
        snapshot=quota_snapshot,
    )
    selection: dict[str, Any] = {"model": target.model, "providers": [target.provider.id]} if target else {}
    reply = pool.ask(
        prompt,
        system=system,
        max_tokens=max_tokens,
        temperature=temperature,
        task=task,
        routing=routing,
        timeout=timeout,
        **selection,
    )
    if problem := text_output_error(reply):
        raise RecipeError(problem)
    return RecipeRun(
        recipe=recipe,
        output=reply.text,
        provider_id=reply.provider_id,
        model=reply.model,
        prompt=prompt,
        usage=reply_usage(reply),
        finish_reason=getattr(reply, "finish_reason", None),
    )


def write_recipe_record(
    run: RecipeRun, *, store: Any = None, metadata: dict[str, Any] | None = None
) -> Any:
    """Append the run record; ``metadata`` adds fields such as the job id and attempt."""
    from .artifacts import RunRecordStore

    store = store or RunRecordStore()
    return store.append_new(
        kind="recipe",
        title=f"freellmpool recipe {run.recipe.name}",
        prompt=run.prompt,
        output=run.output,
        provider_id=run.provider_id,
        model=run.model,
        recipe=run.recipe.name,
        role=run.recipe.role,
        usage=run.usage,
        metadata={
            "recipe_version": run.recipe.version,
            "input_mode": run.recipe.input_mode,
            "output_mode": run.recipe.output_mode,
            **(metadata or {}),
            **({"panel_targets": [list(pair) for pair in run.panel_targets]} if run.panel_targets else {}),
            **({"finish_reason": run.finish_reason} if run.finish_reason else {}),
        },
    )


def _recipe_paths() -> list[Any]:
    return sorted(
        (
            path
            for path in resources.files("freellmpool").joinpath("recipes").iterdir()
            if path.name.endswith(".json")
        ),
        key=lambda path: path.name,
    )


def _load_recipe(path: Any) -> Recipe:
    with path.open("r", encoding="utf-8") as fh:
        return Recipe.from_dict(json.load(fh))


def project_root(env: dict[str, str] | None = None) -> Path:
    """The directory MCP recipe globs may read: ``FREELLMPOOL_PROJECT_ROOT`` or the cwd."""
    env = env if env is not None else dict(os.environ)
    configured = env.get("FREELLMPOOL_PROJECT_ROOT", "").strip()
    return Path(configured).expanduser().resolve() if configured else Path.cwd().resolve()


def _config_locations() -> tuple[Path, ...]:
    """freellmpool's config directory plus any override files: they hold keys.

    Override files are listed individually, so pointing one at a file inside a
    project does not hide the rest of that project from recipes.
    """
    locations = [Path.home() / ".config" / "freellmpool"]
    for name in ("FREELLMPOOL_CONFIG_FILE", "FREELLMPOOL_CONFIG", "FREELLMPOOL_KEYS_PATH"):
        value = os.environ.get(name, "").strip()
        if value:
            locations.append(Path(value).expanduser())
    resolved = []
    for location in locations:
        try:
            resolved.append(location.resolve())
        except OSError:
            continue
    return tuple(resolved)


def _is_secret_path(path: Path, config_dirs: tuple[Path, ...]) -> bool:
    name = path.name.lower()
    if name == ".env" or name.startswith(".env.") or name in _SECRET_FILE_NAMES:
        return True
    if name.endswith(_SECRET_SUFFIXES):
        return True
    if any(part.lower() in _SECRET_DIR_NAMES for part in path.parts):
        return True
    return any(path.is_relative_to(directory) for directory in config_dirs)


def read_input_file(name: str, *, cwd: str | Path | None = None) -> str:
    """Read an explicitly named recipe file (``--input``, ``--validation-output-file``).

    Like a CLI or job ``--path`` glob it is not confined to a project root, but
    credential files are never read and the text is capped at the glob's total
    byte limit. A missing or unreadable file raises ``OSError``.
    """
    path = Path(cwd or "", name)
    config_dirs = _config_locations()
    if _is_secret_path(path, config_dirs) or _is_secret_path(path.resolve(), config_dirs):
        raise RecipePathError(f"{name} is a credential file, which is never read")
    return _read_capped(path, _MAX_PATH_TOTAL_BYTES, explicit=True)


def _read_capped(path: Path, limit: int, *, explicit: bool = False) -> str:
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    truncated = len(data) > limit
    try:
        text = data[:limit].decode("utf-8")
    except UnicodeDecodeError as exc:
        if truncated and exc.reason == "unexpected end of data":
            # Keep the complete characters before the byte cap.
            text = data[: exc.start].decode("utf-8")
        elif explicit:
            # A placeholder can annotate a directory listing, but must not
            # stand in for an entire prompt or the required validation output.
            raise RecipePathError(f"{path} must contain UTF-8 text") from None
        else:
            return "<binary file skipped>"
    return text.removeprefix("\ufeff") + ("\n<truncated>" if truncated else "")


def _path_payload(
    pattern: str, *, root: Path | None = None, cwd: str | Path | None = None
) -> str:
    base = root if root is not None else (Path(cwd) if cwd else None)
    matches = sorted(
        itertools.islice(
            glob.iglob(pattern, root_dir=base, recursive=True), _MAX_PATH_MATCHES
        )
    )
    if not matches:
        raise MissingRecipeInputError(f"--path matched no files: {pattern}")
    config_dirs = _config_locations()
    parts: list[str] = []
    total = 0
    outside = secret = 0
    for match in matches:
        shown = Path(match)
        path = base / shown if base is not None and not shown.is_absolute() else shown
        try:
            real = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if root is not None and not real.is_relative_to(root):
            outside += 1
            continue
        if not real.is_file():
            continue
        if _is_secret_path(real, config_dirs) or _is_secret_path(path, config_dirs):
            secret += 1
            continue
        if len(parts) >= _MAX_PATH_FILES or total >= _MAX_PATH_TOTAL_BYTES:
            parts.append(f"<stopped after {len(parts)} files / {total} bytes>")
            break
        try:
            text = _read_capped(real, min(_MAX_PATH_FILE_BYTES, _MAX_PATH_TOTAL_BYTES - total))
        except OSError as exc:
            text = f"<could not read: {exc.strerror or type(exc).__name__}>"
        total += len(text.encode("utf-8"))
        parts.append(f"--- {shown} ---\n{text}")
    if not parts:
        if outside:
            raise RecipePathError(
                f"--path matched only files outside the project root {root} "
                "(set FREELLMPOOL_PROJECT_ROOT to allow another directory)"
            )
        if secret:
            raise RecipePathError("--path matched only credential files, which are never read")
        raise MissingRecipeInputError(f"--path matched no readable files: {pattern}")
    return "\n\n".join(parts)
