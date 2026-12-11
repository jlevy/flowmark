"""
FileResolver — main entry point for file discovery.

Resolves a mix of files, directories, and glob patterns into a deduplicated,
sorted list of concrete file paths, applying all configured filters.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Sequence
from pathlib import Path

import pathspec
from pathspec.pattern import Pattern

from flowmark.file_resolver.gitignore import load_gitignore, load_tool_ignore
from flowmark.file_resolver.types import FileResolverConfig

_PathSpec = pathspec.PathSpec[Pattern]

# Characters that indicate a path is a glob pattern rather than a literal path.
_GLOB_CHARS = frozenset("*?[")


class FileResolver:
    """
    Discovers files matching configured include patterns while respecting
    gitignore, tool-specific ignore files, and default/custom exclusions.

    Designed for future extraction as a standalone library — no imports
    from `flowmark` outside this `file_resolver` package.
    """

    def __init__(self, config: FileResolverConfig) -> None:
        self._config: FileResolverConfig = config
        self._exclude_spec: _PathSpec = pathspec.PathSpec.from_lines(
            "gitignore", config.effective_exclude
        )
        self._include_spec: _PathSpec = pathspec.PathSpec.from_lines(
            "gitignore", config.effective_include
        )
        self._tool_ignore_cache: dict[Path, tuple[Path, _PathSpec] | None] = {}
        # Cache gitignore specs per directory to avoid re-reading from disk.
        self._gitignore_cache: dict[Path, _PathSpec | None] = {}

    def resolve(self, paths: Sequence[str | Path]) -> list[Path]:
        """
        Resolve input paths into a sorted, deduplicated list of files.

        Each input is handled as:
        - Existing file → included directly (unless `force_exclude` filters it)
        - Existing directory → recursively walked with all filters applied
        - Contains glob characters → expanded then filtered
        - Otherwise → `FileNotFoundError`
        """
        seen: set[Path] = set()
        result: list[Path] = []

        for raw_path in paths:
            p = Path(raw_path)

            if p.is_file():
                resolved = p.resolve()
                if resolved not in seen and self._should_include_explicit(p):
                    seen.add(resolved)
                    result.append(resolved)
            elif p.is_dir():
                for found in self._walk_directory(p):
                    resolved = found.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        result.append(resolved)
            elif any(c in str(raw_path) for c in _GLOB_CHARS):
                for found in self._expand_glob(str(raw_path)):
                    resolved = found.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        result.append(resolved)
            else:
                raise FileNotFoundError(f"Path not found: {raw_path}")

        result.sort()
        return result

    def _should_include_explicit(self, path: Path) -> bool:
        """Check if an explicitly-named file should be included."""
        # Files named explicitly on the command line override exclusions by default
        # (matching Black/Ruff). Under `force_exclude` — the flag pre-commit hooks set —
        # both configured/default patterns and a tool ignore file (`.flowmarkignore`)
        # apply to explicit files too.
        if self._config.force_exclude:
            if self._spec_matches_path(self._exclude_spec, path):
                return False
            tool_ignore_entry = self._get_tool_ignore(path.parent)
            if tool_ignore_entry is not None and self._spec_matches_path(
                tool_ignore_entry[1], path, base=tool_ignore_entry[0]
            ):
                return False
        if self._exceeds_max_size(path):
            return False
        return True

    def _spec_matches_path(self, spec: _PathSpec, path: Path, base: Path | None = None) -> bool:
        """
        Match an explicitly-named file against a gitignore-style spec, checking the
        basename, the path relative to cwd (so multi-component patterns like `docs/api/`
        work), the path relative to `base` when given (so patterns in a nested ignore file
        resolve like git), and each ancestor directory component (e.g. `node_modules/`).
        """
        if spec.match_file(path.name):
            return True
        if base is not None:
            try:
                rel_to_base = path.resolve().relative_to(base.resolve())
                if spec.match_file(rel_to_base.as_posix()):
                    return True
            except ValueError:
                pass
        try:
            rel = path.resolve().relative_to(Path.cwd().resolve())
            if spec.match_file(rel.as_posix()):
                return True
        except ValueError:
            pass
        for part in path.parts[:-1]:
            if spec.match_file(part + "/"):
                return True
        return False

    @staticmethod
    def _matches_ignore(
        spec: _PathSpec, base: Path, resolved_path: Path, *, is_dir: bool = False
    ) -> bool:
        """
        Match a resolved path against an ignore spec relative to the directory that
        holds the ignore file, matching git's behavior for nested patterns.
        """
        try:
            rel = resolved_path.relative_to(base)
        except ValueError:
            return False
        value = rel.as_posix()
        return spec.match_file(value + "/" if is_dir else value)

    def _walk_directory(self, root: Path) -> Iterable[Path]:
        """
        Walk a directory tree using `os.walk()`, pruning excluded directories
        in-place for performance.
        """
        tool_ignore_entry = self._get_tool_ignore(root)

        for dirpath, dirnames, filenames in os.walk(root):
            current = Path(dirpath)
            rel_to_root = current.relative_to(root)

            # Prune excluded directories in-place (prevents descent)
            dirnames[:] = [
                d
                for d in dirnames
                if not self._is_dir_excluded(d, rel_to_root / d, current, tool_ignore_entry, root)
            ]

            # Collect gitignore specs for this directory (including ancestors)
            gitignore_specs: list[tuple[Path, _PathSpec]] = []
            if self._config.respect_gitignore:
                gitignore_specs = self._get_gitignore_chain(current, root)

            # Yield files matching include patterns (applying gitignore + tool ignore)
            for filename in filenames:
                filepath = current / filename
                if not self._include_spec.match_file(filename):
                    continue
                if self._exceeds_max_size(filepath):
                    continue
                resolved_file = filepath.resolve()
                # Exclude patterns are gitignore-style: match the basename and the
                # path relative to the walk root, not the basename alone.
                if self._spec_matches_path(self._exclude_spec, filepath) or (
                    self._exclude_spec.match_file((rel_to_root / filename).as_posix())
                ):
                    continue
                if any(
                    self._matches_ignore(spec, base, resolved_file)
                    for base, spec in gitignore_specs
                ):
                    continue
                if tool_ignore_entry is not None and self._matches_ignore(
                    tool_ignore_entry[1], tool_ignore_entry[0], resolved_file
                ):
                    continue
                yield filepath

    def _is_dir_excluded(
        self,
        dirname: str,
        rel_path: Path,
        current_dir: Path,
        tool_ignore_entry: tuple[Path, _PathSpec] | None,
        walk_root: Path | None = None,
    ) -> bool:
        """Check if a directory should be pruned during traversal."""
        dir_with_slash = dirname + "/"
        rel_with_slash = str(rel_path) + "/"

        if self._exclude_spec.match_file(dir_with_slash):
            return True
        if self._exclude_spec.match_file(rel_with_slash):
            return True

        directory = (current_dir / dirname).resolve()
        if self._config.respect_gitignore:
            root = walk_root if walk_root is not None else current_dir
            for base, spec in self._get_gitignore_chain(current_dir, root):
                if self._matches_ignore(spec, base, directory, is_dir=True):
                    return True

        if tool_ignore_entry is not None and self._matches_ignore(
            tool_ignore_entry[1], tool_ignore_entry[0], directory, is_dir=True
        ):
            return True

        return False

    def _expand_glob(self, pattern: str) -> Iterable[Path]:
        """Expand a glob pattern, then apply all filters."""
        # Determine the root for globbing
        parts = Path(pattern).parts
        root = Path(".")
        glob_part = pattern
        for i, part in enumerate(parts):
            if any(c in part for c in _GLOB_CHARS):
                root = Path(*parts[:i]) if i > 0 else Path(".")
                glob_part = str(Path(*parts[i:]))
                break

        for path in root.glob(glob_part):
            if path.is_file() and self._include_spec.match_file(path.name):
                if not self._exceeds_max_size(path):
                    yield path

    def _exceeds_max_size(self, path: Path) -> bool:
        """Check if a file exceeds the configured max size. 0 = no limit."""
        if self._config.files_max_size == 0:
            return False
        try:
            return path.stat().st_size > self._config.files_max_size
        except OSError:
            return False

    def _get_gitignore(self, directory: Path) -> _PathSpec | None:
        """Load and cache gitignore for a directory."""
        if directory not in self._gitignore_cache:
            self._gitignore_cache[directory] = load_gitignore(directory)
        return self._gitignore_cache[directory]

    def _get_gitignore_chain(
        self, directory: Path, walk_root: Path
    ) -> list[tuple[Path, _PathSpec]]:
        """Collect all gitignore specs from walk_root down to directory (inclusive)."""
        specs: list[tuple[Path, _PathSpec]] = []
        resolved_root = walk_root.resolve()
        resolved_dir = directory.resolve()
        # Walk from root down to current directory
        current = resolved_root
        while True:
            spec = self._get_gitignore(current)
            if spec is not None:
                specs.append((current, spec))
            if current == resolved_dir:
                break
            try:
                next_part = resolved_dir.relative_to(current).parts[0]
            except (ValueError, IndexError):
                break
            current = current / next_part
        return specs

    def _get_tool_ignore(self, start_dir: Path) -> tuple[Path, _PathSpec] | None:
        """Lazily load tool-specific ignore file, cached per resolved start directory."""
        resolved = start_dir.resolve()
        if resolved not in self._tool_ignore_cache:
            self._tool_ignore_cache[resolved] = load_tool_ignore(self._config.tool_name, start_dir)
        return self._tool_ignore_cache[resolved]
