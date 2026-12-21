#!/usr/bin/env python3
"""tinydep: install packages listed in TOML manifests into a dep folder.

Python 3.11 or later, standard library only.

As a module, the public names are those in __all__; every other name is internal:

    import tinydep

    project = tinydep.Project('.')
    for package in project.load(['tinydep.toml']):
        folder = package.install()
"""
import argparse
import contextlib
import enum
import fnmatch
import functools
import glob
import hashlib
import json
import logging
import os
import shlex
import shutil
import stat
import string
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, Protocol

__all__ = ['Error', 'NotFoundError', 'Project', 'Package', 'PackageFolder', 'main']

_MARKER_NAME = '.tinydep'
_DEFAULT_MANIFEST = 'tinydep.toml'
_DEFAULT_DEP_DIR = 'dep'
_DEFAULT_CACHE_DIR = '.cache'
_DEFAULT_COPY = (('/', '/'),)
_DEFAULT_SKIP = ('.git', '.svn', '.hg')
_FIELD_TYPES = {
    'probe': str, 'fetch': str, 'unpack': bool, 'copy': dict, 'skip': list,
    'sha256': str, 'override': str, 'deploy': str, 'redeploy': bool,
}
_NEEDS_FETCH = ('unpack', 'copy', 'sha256', 'deploy')
_WILDCARDS = '*?['
_WINDOWS_PATH_LIMIT = 260
_PATH_LIMIT = _WINDOWS_PATH_LIMIT if os.name == 'nt' else None

_log = logging.getLogger('tinydep')


class Error(Exception):
    """Every error that tinydep reports. The message names the manifest or the package."""


class NotFoundError(Error):
    """The package is not present and tinydep cannot install it.

    The message says where to provide the package, for example "lib: not found; provide dep/lib
    with lib.h or set LIB_ROOT". The caller can add how to get it.
    """


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def _relative_parts(text: str) -> list[str] | None:
    """Parts of a safe relative path, or None if it is absolute, escapes or is empty."""
    text = text.replace('\\', '/')
    if text.startswith('/'):
        return None
    parts = [part for part in text.split('/') if part not in ('', '.')]
    if not parts or '..' in parts or ':' in parts[0]:
        return None
    return parts


def _quote(argument: str) -> str:
    return subprocess.list2cmdline([argument]) if os.name == 'nt' else shlex.quote(argument)


def _is_regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _is_real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _single_regular_file(folder: Path) -> Path | None:
    entries = list(folder.iterdir())
    return entries[0] if len(entries) == 1 and _is_regular_file(entries[0]) else None


def _remove_tree(path: Path | str) -> None:
    def make_writable_and_retry(function, target, *_):
        os.chmod(target, stat.S_IWRITE)
        function(target)

    path = Path(path)
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=make_writable_and_retry)
        else:
            shutil.rmtree(path, onerror=make_writable_and_retry)


def _replace_tree(target: Path, source: Path) -> None:
    _remove_tree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))


# Packages

@dataclass(frozen=True, kw_only=True)
class Package:
    """One package of a Project: how to fetch, select and check it.

    Project.load and Project.add make packages; do not construct one. The fields other than name
    and manifest are the manifest fields, with their defaults. manifest is the path
    of the manifest file, or None for a package from Project.add.
    """
    name: str
    probe: str
    fetch: str | None = None
    unpack: bool = False
    copy: tuple[tuple[str, str], ...] = _DEFAULT_COPY
    skip: tuple[str, ...] = _DEFAULT_SKIP
    sha256: str | None = None
    override: str | None = None
    deploy: str | None = None
    redeploy: bool = False
    manifest: Path | None = None
    _project: 'Project' = field(repr=False)

    def locate(self) -> 'PackageFolder':
        """Apply the rules without changing anything, and return where the package is.

        Raise NotFoundError if no override applies and the package folder does not exist. Raise
        Error if the override folder or an unmarked package folder has no probe file. The message
        starts with the package name.
        """
        with _named(self.name):
            return self._project._locate(self)

    def install(self) -> 'PackageFolder':
        """Keep, update or install the package, and return where it is.

        Raise NotFoundError if the package is not present and has no "fetch", and Error if
        anything else fails. The message starts with the package name.
        """
        with _named(self.name):
            return self._project._install(self)

    @property
    def _recipe_hash(self) -> str:
        recipe = {'fetch': self.fetch, 'unpack': self.unpack, 'copy': [list(pair) for pair in self.copy],
                  'skip': list(self.skip), 'sha256': self.sha256}
        return _hash_text(json.dumps(recipe, sort_keys=True, separators=(',', ':')))

    def _has_probe(self, folder: Path) -> bool:
        return (folder / self.probe).is_file()


@contextlib.contextmanager
def _named(name: str) -> Iterator[None]:
    try:
        yield
    except Error as error:
        raise type(error)(f'{name}: {error}') from None
    except OSError as error:
        raise Error(f'{name}: {error}{_long_path_hint(error)}') from None


def _long_path_hint(error: OSError) -> str:
    if _PATH_LIMIT is None:
        return ''
    lengths = [len(os.fsdecode(path)) for path in (error.filename, error.filename2) if path is not None]
    longest = max(lengths, default=0)
    if longest < _PATH_LIMIT - 12:
        return ''
    return (f'; the path has {longest} characters, near or over the Windows limit of {_PATH_LIMIT}. '
            'Enable long paths in Windows (LongPathsEnabled), use a shorter --dep-dir, --cache-dir '
            'or project folder, or narrow "copy"')


def _parse_package(project: 'Project', name: str, table: object, manifest: Path | None) -> Package:
    if not isinstance(table, dict):
        raise Error('must be a table')
    if not name or name.startswith('.') or '/' in name or '\\' in name:
        raise Error('a name is one path segment that does not start with "."')
    for key, value in table.items():
        expected = _FIELD_TYPES.get(key)
        if expected is None:
            raise Error(f'unknown field "{key}"')
        if type(value) is not expected:
            raise Error(f'"{key}" must be a {expected.__name__}')
    if 'probe' not in table:
        raise Error('"probe" is required')
    if not _relative_parts(table['probe']):
        raise Error('"probe" must be a relative path inside the package folder')
    if 'fetch' not in table:
        present = [key for key in _NEEDS_FETCH if key in table]
        if present:
            raise Error(f'"{present[0]}" needs "fetch"')
    if table.get('redeploy') and 'deploy' not in table:
        raise Error('"redeploy" needs "deploy"')
    return Package(
        name=name, probe=table['probe'], fetch=table.get('fetch'), unpack=table.get('unpack', False),
        copy=_parse_copy(table['copy']) if 'copy' in table else _DEFAULT_COPY,
        skip=_parse_skip(table['skip']) if 'skip' in table else _DEFAULT_SKIP,
        sha256=_parse_sha256(table['sha256']) if 'sha256' in table else None,
        override=table.get('override'), deploy=table.get('deploy'),
        redeploy=table.get('redeploy', False), manifest=manifest, _project=project)


def _source(package: Package) -> str:
    return str(package.manifest) if package.manifest else 'Project.add'


def _conflicting_sha256(package: Package, other: Package) -> bool:
    return bool(package.sha256 and other.sha256 and package.sha256 != other.sha256)


def _parse_copy(table: dict) -> tuple[tuple[str, str], ...]:
    pairs = []
    for source, destination in table.items():
        if not isinstance(destination, str):
            raise Error('"copy" values must be strings')
        for path in (source, destination):
            if not path.startswith('/') or '..' in path.split('/') or '\\' in path:
                raise Error(f'"copy" path "{path}" must start with "/" and must not contain ".." or "\\"')
        pairs.append((source, destination))
    return tuple(pairs)


def _parse_skip(patterns: list) -> tuple[str, ...]:
    if not all(isinstance(pattern, str) and pattern for pattern in patterns):
        raise Error('"skip" must be a list of non-empty strings')
    return tuple(patterns)


def _parse_sha256(value: str) -> str:
    if len(value) != 64 or any(c not in '0123456789abcdefABCDEF' for c in value):
        raise Error('"sha256" must be 64 hex digits')
    return value.lower()


# Commands

class _Shell:
    """Runs manifest commands in the platform shell after variable expansion."""

    def __init__(self, environ: Mapping[str, str], python: str = sys.executable):
        self._environ = environ
        self._python = python

    def expand(self, command: str) -> str:
        values = {**self._environ, 'PYTHON': _quote(self._python)}
        try:
            return string.Template(command).substitute(values)
        except KeyError as error:
            raise Error(f'unknown variable ${error.args[0]} in "{command}"') from None
        except ValueError:
            raise Error(f'invalid "$" in "{command}"; write "$$" for a literal "$"') from None

    def run(self, command: str, cwd: Path, action: str) -> None:
        expanded = self.expand(command)
        sys.stdout.flush()
        child_environ = {**self._environ, 'PYTHON': self._python}
        status = subprocess.run(expanded, shell=True, cwd=cwd, env=child_environ).returncode
        if status:
            raise Error(f'{action} failed with exit code {status}: {expanded}')


# Rules

@dataclass(frozen=True)
class PackageFolder:
    """The folder that holds a package, as the rules found or installed it.

    managed is true for a folder that tinydep installed and may replace, and false for a folder
    that you provide. stale is true only from Package.locate, for a managed folder whose marker
    does not match the recipe or that has no probe file. Package.install (or the command line)
    updates it.
    """
    path: Path
    managed: bool
    stale: bool = False


def _read_marker(folder: Path) -> str | None:
    try:
        return (folder / _MARKER_NAME).read_text(encoding='utf-8').strip()
    except OSError:
        return None


def _write_marker(folder: Path, recipe_hash: str) -> None:
    (folder / _MARKER_NAME).write_text(recipe_hash + '\n', encoding='utf-8')


class _Action(enum.Enum):
    OVERRIDE = enum.auto()
    USER = enum.auto()
    UP_TO_DATE = enum.auto()
    REDEPLOY = enum.auto()
    INSTALL = enum.auto()


@dataclass(frozen=True)
class _Decision:
    action: _Action
    found: PackageFolder | None = None


def _decide(package: Package, folder: Path, environ: Mapping[str, str], *, force: bool) -> _Decision:
    """The rules in order: override, user folder, up to date, install. With force, an unmarked
    folder counts as absent. For INSTALL, found is the stale managed folder, or None."""
    override_root = environ.get(package.override) if package.override else None
    if override_root:
        if not package._has_probe(Path(override_root)):
            raise Error(f'{package.override}={override_root} does not contain {package.probe}')
        return _Decision(_Action.OVERRIDE, PackageFolder(Path(override_root), managed=False))
    exists = os.path.lexists(folder)
    marked = _read_marker(folder) if exists else None
    if exists and marked is None and not force:
        if package._has_probe(folder):
            return _Decision(_Action.USER, PackageFolder(folder, managed=False))
        raise Error(f'{folder} has no {_MARKER_NAME} marker and no {package.probe}; '
                    'fix or remove it, or use --force')
    if marked is not None:
        stale = marked != package._recipe_hash or not package._has_probe(folder)
        found = PackageFolder(folder, managed=True, stale=stale)
        if stale:
            return _Decision(_Action.INSTALL, found)
        return _Decision(_Action.REDEPLOY if package.redeploy else _Action.UP_TO_DATE, found)
    return _Decision(_Action.INSTALL)


def _not_found(package: Package, folder: Path) -> NotFoundError:
    hint = f' or set {package.override}' if package.override else ''
    return NotFoundError(f'not found; provide {folder} with {package.probe}{hint}')


# Cache

class _Cache:
    """Single-file fetch results, keyed by the fetch command."""

    def __init__(self, root: Path):
        self._root = root

    def lookup(self, command: str) -> Path | None:
        entry = self._entry(command)
        return _single_regular_file(entry) if _is_real_dir(entry) else None

    def store(self, command: str, file: Path) -> Path:
        entry = self._entry(command)
        temporary = entry.with_name(entry.name + '.tmp')
        _remove_tree(temporary)
        _remove_tree(entry)
        temporary.mkdir(parents=True)
        shutil.move(str(file), str(temporary / file.name))
        temporary.rename(entry)
        return entry / file.name

    def discard(self, command: str) -> None:
        _remove_tree(self._entry(command))

    def _entry(self, command: str) -> Path:
        return self._root / 'files' / _hash_text(command)


# Archives

_MemberOpener = Callable[[], IO[bytes]]


class _ArchiveFormat(Protocol):
    def recognizes(self, archive: Path) -> bool: ...

    def regular_files(self, archive: Path) -> Iterator[tuple[str, _MemberOpener]]: ...


class _ZipFormat:
    def recognizes(self, archive: Path) -> bool:
        return zipfile.is_zipfile(archive)

    def regular_files(self, archive: Path) -> Iterator[tuple[str, _MemberOpener]]:
        with zipfile.ZipFile(archive) as zip_archive:
            for info in zip_archive.infolist():
                if not info.is_dir() and not self._is_symlink(info):
                    yield info.filename, functools.partial(zip_archive.open, info)

    @staticmethod
    def _is_symlink(info: zipfile.ZipInfo) -> bool:
        return (info.external_attr >> 16) & 0o170000 == 0o120000


class _TarFormat:
    def recognizes(self, archive: Path) -> bool:
        return tarfile.is_tarfile(archive)

    def regular_files(self, archive: Path) -> Iterator[tuple[str, _MemberOpener]]:
        with tarfile.open(archive) as tar:
            for member in tar:
                if member.isfile():
                    yield member.name, functools.partial(tar.extractfile, member)


_ARCHIVE_FORMATS: tuple[_ArchiveFormat, ...] = (_ZipFormat(), _TarFormat())


def _unpack(archive: Path, dest: Path, copier: '_Copier') -> None:
    """Write the regular files of a tar or zip archive that copier can reach; skip unsafe paths and
    symlinks. Create the folders that copier can reach, so that it sees the same tree as after a
    full unpack."""
    try:
        archive_format = next((each for each in _ARCHIVE_FORMATS if each.recognizes(archive)), None)
        if archive_format is None:
            raise Error(f'{archive.name} is not a tar or zip archive')
        for name, open_member in archive_format.regular_files(archive):
            parts = _relative_parts(name)
            if parts is None:
                continue
            if not copier.reaches_file(parts):
                depth = copier.reachable_depth(parts[:-1])
                if depth:
                    dest.joinpath(*parts[:depth]).mkdir(parents=True, exist_ok=True)
                continue
            target = dest.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with open_member() as source, open(target, 'wb') as out:
                shutil.copyfileobj(source, out)
    except (Error, OSError):
        raise
    except Exception as error:
        raise Error(f'cannot unpack {archive.name}: {error}') from None


# Copy

class _Copier:
    """Copies the paths of a "copy" mapping from a source tree; never copies skipped names or symlinks."""

    def __init__(self, mapping: Iterable[tuple[str, str]], skip: Iterable[str]):
        self._mapping = tuple(mapping)
        self._skip = tuple(skip)
        self._source_segments = tuple(tuple(part for part in source.split('/') if part)
                                      for source, _ in self._mapping)

    def reaches_file(self, parts: list[str]) -> bool:
        """Whether a file at these path parts can match a source path or be inside one."""
        return any(len(parts) >= len(segments) and _matched_depth(parts, segments) == len(parts)
                   for segments in self._source_segments)

    def reachable_depth(self, parts: list[str]) -> int:
        """How many leading parts of a folder path a source path can match or be inside."""
        return max((_matched_depth(parts, segments) for segments in self._source_segments), default=0)

    def copy(self, source_root: Path, out: Path) -> None:
        written = set()
        for source_pattern, destination in self._mapping:
            origin = self._resolve(source_root, source_pattern)
            destination_root = PurePosixPath(*[part for part in destination.split('/') if part])
            for file, relative in self._regular_files_under(origin):
                if self._is_skipped(file.relative_to(source_root)):
                    continue
                target = destination_root / relative
                if not target.parts:
                    raise Error(f'"{source_pattern}" is a file; its destination needs a file name, not "/"')
                if target in written:
                    raise Error(f'two "copy" entries write /{target.as_posix()}')
                written.add(target)
                path = out.joinpath(*target.parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(file, path)

    def _resolve(self, root: Path, pattern: str) -> Path:
        current = root
        segments = [part for part in pattern.split('/') if part]
        for index, segment in enumerate(segments):
            if any(c in segment for c in _WILDCARDS):
                last = index == len(segments) - 1
                matches = [entry for entry in current.iterdir()
                           if fnmatch.fnmatchcase(entry.name, segment) and not entry.is_symlink()
                           and (last or entry.is_dir()) and not self._is_skipped(PurePosixPath(entry.name))]
                if len(matches) != 1:
                    found = ', '.join(sorted(entry.name for entry in matches)) or 'nothing'
                    raise Error(f'"copy" source "{pattern}": "{segment}" must match exactly one entry, '
                                f'found {found}')
                current = matches[0]
            else:
                current = current / segment
                if current.is_symlink() or not current.exists():
                    raise Error(f'"copy" source "{pattern}" matches nothing')
        return current

    def _is_skipped(self, relative: PurePosixPath | Path) -> bool:
        return any(fnmatch.fnmatchcase(part, pattern) for part in relative.parts for pattern in self._skip)

    @staticmethod
    def _regular_files_under(origin: Path) -> Iterator[tuple[Path, PurePosixPath]]:
        """(file, path relative to origin) for each regular file; symlinks are not followed."""
        if _is_regular_file(origin):
            yield origin, PurePosixPath()
            return
        for folder, subfolders, files in os.walk(origin):
            folder = Path(folder)
            subfolders[:] = [name for name in subfolders if not (folder / name).is_symlink()]
            for name in files:
                file = folder / name
                if _is_regular_file(file):
                    yield file, PurePosixPath(file.relative_to(origin).as_posix())


def _matched_depth(parts: list[str], segments: tuple[str, ...]) -> int:
    for depth, (part, segment) in enumerate(zip(parts, segments)):
        if not fnmatch.fnmatchcase(part, segment):
            return depth
    return len(parts)


# Build

class _Builder:
    """Builds a package in a staging folder, then replaces its package folder."""

    def __init__(self, shell: _Shell, cache: _Cache, stage_root: Path):
        self._shell = shell
        self._cache = cache
        self._stage_root = stage_root

    def build(self, package: Package, folder: Path) -> PackageFolder:
        with self._staging(package) as stage:
            tree = self._source_tree(package, stage)
            out = self._copy(package, tree, stage)
            _replace_tree(folder, out)
        self._deploy_or_remove(package, folder)
        _write_marker(folder, package._recipe_hash)
        return PackageFolder(folder, managed=True)

    def deploy(self, package: Package, path: Path) -> None:
        self._shell.run(package.deploy, path, 'deploy')

    @contextlib.contextmanager
    def _staging(self, package: Package) -> Iterator[Path]:
        stage = self._stage_root / package.name
        _remove_tree(stage)
        stage.mkdir(parents=True)
        try:
            yield stage
        finally:
            _remove_tree(stage)

    def _source_tree(self, package: Package, stage: Path) -> Path:
        file = self._cached_file(package)
        if file is None:
            fetched = stage / 'fetch'
            fetched.mkdir()
            self._shell.run(package.fetch, fetched, 'fetch')
            single = _single_regular_file(fetched)
            if single is None:
                if package.unpack or package.sha256:
                    raise Error('"unpack" and "sha256" need a fetch result of exactly one file')
                return fetched
            self._verify(package, single)
            file = self._cache.store(package.fetch, single)
        tree = stage / 'tree'
        tree.mkdir()
        if package.unpack:
            _unpack(file, tree, _Copier(package.copy, package.skip))
        else:
            shutil.copy2(file, tree / file.name)
        return tree

    def _cached_file(self, package: Package) -> Path | None:
        file = self._cache.lookup(package.fetch)
        if file and package.sha256 and _hash_file(file) != package.sha256:
            _log.info('%s: cached file does not match sha256; fetching again', package.name)
            self._cache.discard(package.fetch)
            return None
        return file

    @staticmethod
    def _verify(package: Package, file: Path) -> None:
        if package.sha256:
            actual = _hash_file(file)
            if actual != package.sha256:
                raise Error(f'sha256 mismatch for {file.name}: expected {package.sha256}, got {actual}')

    @staticmethod
    def _copy(package: Package, tree: Path, stage: Path) -> Path:
        out = stage / 'out'
        out.mkdir()
        _Copier(package.copy, package.skip).copy(tree, out)
        if not package._has_probe(out):
            raise Error(f'{package.probe} not found after copy; check "fetch", "unpack" and "copy"')
        return out

    def _deploy_or_remove(self, package: Package, folder: Path) -> None:
        if not package.deploy:
            return
        try:
            self.deploy(package, folder)
        except Error:
            _remove_tree(folder)
            raise


# Project

class Project:
    """A folder with manifests, a dep folder and a cache, and the packages that share them.

    root (default: the current folder) is where relative paths start. dep_dir and cache_dir are
    the folders that --dep-dir and --cache-dir name; force is --force. environ (default
    os.environ) supplies the override variables and the command variables, so a build script can
    give other values without changing its own environment. Package.install sends progress
    messages to the "tinydep" logger at level INFO.

    Package names are unique in a project. Packages with the same "fetch" share one cached file,
    so their "sha256" values must not differ.
    """

    def __init__(self, root: str | os.PathLike = '.', *, dep_dir: str | os.PathLike = _DEFAULT_DEP_DIR,
                 cache_dir: str | os.PathLike = _DEFAULT_CACHE_DIR, force: bool = False,
                 environ: Mapping[str, str] | None = None):
        self._root = Path(root).resolve()
        self._dep_dir = (self._root / dep_dir).resolve()
        self._force = force
        self._environ = os.environ if environ is None else environ
        cache_dir = (self._root / cache_dir).resolve()
        self._builder = _Builder(_Shell(self._environ), _Cache(cache_dir), cache_dir / 'stage')
        self._packages: dict[str, Package] = {}
        self._by_fetch: dict[str, Package] = {}

    def load(self, manifests: Iterable[str | os.PathLike] | str | os.PathLike = (),
             on_error: Callable[[Error], None] | None = None) -> list[Package]:
        """The packages of the manifests, in file order and then in table order.

        manifests are paths or glob patterns, relative to root; none means tinydep.toml. Each of
        these is an Error: a pattern without a match, a manifest that cannot be read or is not
        valid, a name that another package of the project has, and a "sha256" that differs from
        a package with the same "fetch". Loading a manifest again gives the same packages.

        Without on_error, the Error is raised. With on_error, it is passed to on_error and loading
        continues: a pattern without a match gives no packages at all, a bad manifest gives no
        packages, and the earlier package keeps its name.
        """
        def report(error: Error) -> None:
            if on_error is None:
                raise error
            on_error(error)

        if isinstance(manifests, (str, os.PathLike)):
            manifests = [manifests]
        try:
            paths = self._manifest_paths(list(manifests))
        except Error as error:
            report(error)
            return []
        loaded: dict[str, Package] = {}
        for path in paths:
            try:
                packages = self._read_manifest(path)
            except Error as error:
                report(error)
                continue
            for package in packages:
                try:
                    package = self._register(package)
                except Error as error:
                    report(error)
                    continue
                loaded.setdefault(package.name, package)
        return list(loaded.values())

    def add(self, name: str, table: dict) -> Package:
        """The package of one table in the shape of a manifest table, as tomllib returns it.

        Raise Error if the table is not valid, or for a name or "sha256" conflict as load does.
        Adding an equal table again gives the same package.
        """
        try:
            package = _parse_package(self, name, table, None)
        except Error as error:
            raise Error(f'{name}: {error}') from None
        return self._register(package)

    def _manifest_paths(self, arguments: list[str | os.PathLike]) -> list[Path]:
        if not arguments:
            return [self._root / _DEFAULT_MANIFEST]
        paths = []
        for argument in map(str, arguments):
            if any(c in argument for c in _WILDCARDS):
                matches = [self._root / match for match in sorted(glob.glob(argument, root_dir=self._root))]
                if not matches:
                    raise Error(f'no manifest matches "{argument}"')
                paths.extend(matches)
            else:
                paths.append(self._root / argument)
        return paths

    def _read_manifest(self, path: Path) -> list[Package]:
        try:
            with open(path, 'rb') as stream:
                data = tomllib.load(stream)
        except OSError as error:
            raise Error(f'{path}: cannot read: {error.strerror or error}') from None
        except tomllib.TOMLDecodeError as error:
            raise Error(f'{path}: invalid TOML: {error}') from None
        packages = []
        for name, table in data.items():
            try:
                packages.append(_parse_package(self, name, table, path))
            except Error as error:
                raise Error(f'{path}: {name}: {error}') from None
        return packages

    def _register(self, package: Package) -> Package:
        where = f'{package.manifest}: ' if package.manifest else ''
        if earlier := self._packages.get(package.name):
            if earlier == package:
                return earlier
            raise Error(f'{where}{package.name}: already defined in {_source(earlier)}')
        if (same_fetch := self._by_fetch.get(package.fetch)) and _conflicting_sha256(package, same_fetch):
            raise Error(f'{where}{package.name}: "sha256" differs from {same_fetch.name} in '
                        f'{_source(same_fetch)}, which has the same "fetch"')
        self._packages[package.name] = package
        if package.fetch is not None:
            self._by_fetch.setdefault(package.fetch, package)
        return package

    def _folder(self, package: Package) -> Path:
        return self._dep_dir / package.name

    def _decide(self, package: Package, force: bool = False) -> _Decision:
        return _decide(package, self._folder(package), self._environ, force=force)

    def _locate(self, package: Package) -> PackageFolder:
        found = self._decide(package).found
        if found is None:
            raise _not_found(package, self._folder(package))
        return found

    def _install(self, package: Package) -> PackageFolder:
        decision = self._decide(package, force=self._force)
        found = decision.found
        match decision.action:
            case _Action.INSTALL:
                if package.fetch is None:
                    raise _not_found(package, self._folder(package))
                found = self._builder.build(package, self._folder(package))
                _log.info('%s: installed in %s', package.name, found.path)
            case _Action.REDEPLOY:
                self._builder.deploy(package, found.path)
                _log.info('%s: up to date', package.name)
            case _Action.UP_TO_DATE:
                _log.info('%s: up to date', package.name)
            case _Action.OVERRIDE:
                _log.info('%s: using %s from %s', package.name, found.path, package.override)
            case _Action.USER:
                _log.info('%s: using your folder %s (no %s marker)', package.name, found.path, _MARKER_NAME)
        return found


# Command line

@contextlib.contextmanager
def _console_logging() -> Iterator[None]:
    handler = logging.StreamHandler(sys.stdout)
    saved_level, saved_propagate = _log.level, _log.propagate
    _log.addHandler(handler)
    _log.setLevel(logging.INFO)
    _log.propagate = False
    try:
        yield
    finally:
        _log.removeHandler(handler)
        _log.setLevel(saved_level)
        _log.propagate = saved_propagate


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Install packages listed in TOML manifests.')
    parser.add_argument('manifests', nargs='*', metavar='MANIFEST',
                        help=f'manifest path or glob pattern (default: {_DEFAULT_MANIFEST})')
    parser.add_argument('-C', '--directory', default='.', metavar='DIR',
                        help='resolve relative paths and defaults in DIR, not in the current folder')
    parser.add_argument('--force', action='store_true', help='also replace folders without a marker')
    parser.add_argument('--dep-dir', default=_DEFAULT_DEP_DIR, help=f'package folder (default: {_DEFAULT_DEP_DIR})')
    parser.add_argument('--cache-dir', default=_DEFAULT_CACHE_DIR,
                        help=f'cache folder (default: {_DEFAULT_CACHE_DIR})')
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the command line in this process and return the exit code (0, or 1 on any error).

    argv defaults to sys.argv[1:], for example main(['-C', 'build', 'tests.toml']).
    """
    args = _argument_parser().parse_args(argv)
    project = Project(args.directory, dep_dir=args.dep_dir, cache_dir=args.cache_dir, force=args.force)
    failures = []

    def report(error: Error) -> None:
        failures.append(error)
        print(f'tinydep: error: {error}', file=sys.stderr, flush=True)

    with _console_logging():
        for package in project.load(args.manifests, on_error=report):
            try:
                package.install()
            except Error as error:
                report(error)
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
