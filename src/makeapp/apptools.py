import json
import logging
import re
import tomllib
from contextlib import chdir
from datetime import datetime
from pathlib import Path

from .exceptions import ProjectorException
from .helpers.dist import DistHelper
from .helpers.docs import DocsHelper
from .helpers.files import FileHelper
from .helpers.github import GithubHelper
from .helpers.tests import TestsHelper
from .helpers.vcs import VcsHelper
from .helpers.venvs import VenvHelper
from .utils import MkDocs, Ruff, Uv, configure_logging

LOG = logging.getLogger(__name__)


VERSION_NUMBER_CHUNKS = ('major', 'minor', 'patch')
RELEASE_STATE_FILENAME = '.ma-release'


class DataContainer:
    """Base for information gathering classes."""

    def __init__(self, file_helper: FileHelper):
        """
        :param file_helper:

        """
        self.file_helper = file_helper

    @property
    def filepath(self):
        return self.file_helper.filepath

    @classmethod
    def get(cls, *args, **kwargs):
        raise NotImplementedError

    def write(self):
        """Writes file changes to FS."""
        self.file_helper.write()


class PackageData(DataContainer):
    """Information gathered from application package."""

    VERSION_ATTR = 'VERSION'

    def __init__(self, file_helper: FileHelper, version: tuple[int, ...]):
        """
        :param file_helper:
        :param version: Version number tuple

        """
        super().__init__(file_helper)
        self.version_current = version
        self.version_next = None
        self.version_increment = 'patch'

    @classmethod
    def get_version_str(cls, version: tuple[int, ...]) -> str:
        """Return string representation for a given version.

        :param version:

        """
        return '.'.join(map(str, version))

    @property
    def version_current_str(self):
        return self.get_version_str(self.version_current)

    @property
    def version_next_str(self):
        return self.get_version_str(self.version_next)

    @classmethod
    def get(cls, *, package_path: Path) -> 'PackageData':
        """Gathers information from a package,

        :param package_path:

        """
        LOG.debug(f'Getting version from `{package_path}` package ...')

        path_init = package_path / '__init__.py'
        init_file = FileHelper.read_file(path_init)

        version_attr = cls.VERSION_ATTR
        version_line_idx = None
        for idx, line in enumerate(init_file):
            if line.startswith(version_attr):
                version_line_idx = idx
                break

        if version_line_idx is None:
            raise ProjectorException('Version line not found in init file.')

        version_line = init_file[version_line_idx]
        version_attr = version_line.partition('=')[-1].strip(' "\'').strip()
        version = tuple(map(int, version_attr.split('.')))

        if len(version) < 3:
            raise ProjectorException(f'Unsupported version format: {version}.')

        LOG.info(f'Current version from package: `{".".join(map(str, version))}`')

        result = PackageData(
            version=version,
            file_helper=FileHelper(
                filepath=path_init,
                line_idx=version_line_idx,
                contents=init_file
            )
        )
        return result

    def get_next_version(self) -> tuple[int, ...]:
        """Calculates and returns next version number tuple."""

        increment = self.version_increment

        if increment not in VERSION_NUMBER_CHUNKS:

            raise ProjectorException(
                f'Unsupported version chunk to increment: `{increment}`. '
                f'Should be one of: {VERSION_NUMBER_CHUNKS}.')

        version_old = self.version_current
        version_next = []

        chunk_idx = VERSION_NUMBER_CHUNKS.index(increment)
        for idx, val in enumerate(version_old):
            if idx == chunk_idx:
                val += 1
            elif idx > chunk_idx:
                val = 0
            version_next.append(val)

        version_next = tuple(version_next)

        self.version_next = version_next

        return version_next

    def version_bump(self, increment: str = 'patch') -> tuple[int, ...]:
        """Bumps version number.
        Returns new version number tuple.

        :param increment: Version number chunk to increment  (major, minor, patch)

        """
        self.version_increment = increment

        version_current = self.version_current
        version_new = self.get_next_version()

        LOG.info(f'Version `{version_current}` bumped to `{version_new}`')

        version_new_str = '.'.join(map(str, version_new))
        self.file_helper.line_replace(f"{self.VERSION_ATTR} = '{version_new_str}'")

        return version_new


class ChangelogData(DataContainer):
    """Information gathered from changelog file."""

    change_marker_important = '!'
    """Important change/improvement/fix."""

    change_marker_feature = '+'
    """New feature / addition."""

    change_marker_removal = '-'
    """Feature deprecation / removal."""

    change_marker_minor = '*'
    """Minor change/improvement/fix."""

    change_markers = (
        change_marker_important
        + change_marker_feature
        + change_marker_removal
        + change_marker_minor
    )
    """All known line prefixes, in changelog sort order."""

    change_marker_default = change_marker_minor

    change_markers_breaking = change_marker_important + change_marker_removal
    """Line prefixes denoting breaking changes."""

    filename = 'CHANGELOG.md'
    marker_unreleased = 'Unreleased'

    _prefix_version = '### '
    _prefix_change = '* '
    _offset_change = 1

    @classmethod
    def is_breaking_change(cls, line: str) -> bool:
        """Returns whether a changelog line denotes a breaking change."""
        return any(
            line.startswith(f'{cls._prefix_change}{marker * 2} ')
            for marker in cls.change_markers_breaking)

    @classmethod
    def get(cls) -> 'ChangelogData':
        """Gathers information from a changelog."""

        filepath = Path(cls.filename)

        LOG.debug(f'Getting changelog from: {filepath.name} ...')

        if not filepath.is_file():
            raise ProjectorException('Changelog file not found.')

        changelog = FileHelper.read_file(filepath)

        if not changelog[0].startswith('# '):
            raise ProjectorException('Unexpected changelog file format.')

        unreleased_str = cls.marker_unreleased
        prefix_version = cls._prefix_version
        version_line_idx = None
        first_version_idx = None
        unreleased_entry_exists = False
        in_fence = False

        for line_idx, line in enumerate(changelog):
            if line.lstrip().startswith('```'):
                in_fence = not in_fence
                continue
            match = None if in_fence else re.match(r'^#{1,6}\s+(.+?)\s*$', line)
            if not match:
                continue
            heading = match.group(1)
            if heading == unreleased_str:
                version_line_idx, unreleased_entry_exists = line_idx, True
                break
            if heading.startswith('v') and first_version_idx is None:
                first_version_idx = line_idx

        version_line_idx = version_line_idx if version_line_idx is not None else first_version_idx
        if version_line_idx is None:
            raise ProjectorException('Version line not found in the changelog.')

        if not unreleased_entry_exists:
            # Add `Unreleased` entry.
            changelog[version_line_idx:version_line_idx] = [
                f'{prefix_version}{unreleased_str}',
                ''
            ]

        cls._normalize(changelog, version_line_idx=version_line_idx)

        result = ChangelogData(
            file_helper=FileHelper(
                filepath=filepath,
                line_idx=version_line_idx,
                contents=changelog
            )
        )

        return result

    @classmethod
    def _normalize(cls, changelog: list[str], *, version_line_idx: int) -> None:
        """Normalizes changelog entries in place."""
        prefixes = ('* ', '- ')
        markers = tuple(f'{marker * 2} ' for marker in cls.change_markers)
        default = f'{cls.change_marker_default * 2} '

        start = idx = version_line_idx + 1
        while idx < len(changelog) and not changelog[idx].strip():
            idx += 1

        if idx == len(changelog) or not changelog[idx].startswith(prefixes):
            return

        if idx > start:
            del changelog[start:idx]

        for idx in range(start, len(changelog)):
            line = changelog[idx]

            if not line.startswith(prefixes):
                break

            if line.startswith(cls._prefix_change) and line.startswith(markers, 2):
                continue

            description = line[2:]
            if not description.startswith(markers):
                description = f'{default}{description}'

            changelog[idx] = f'{cls._prefix_change}{description}'

    def deduce_version_increment(self) -> str:
        """Deduces version increment chunk from a changelog.

        Changelog markers:
            * changed/fixed
            + new/feature
            - removed

        Deduction rules:
            By default `patch` chunk is incremented.
            If any `+` entries, `minor` is incremented.

        Returns: major, minor, patch

        """
        supposed_chunk = 'patch'
        feature_prefix = f'{self._prefix_change}{self.change_marker_feature * 2}'

        for change in self.get_changes():
            if change.startswith(feature_prefix):
                supposed_chunk = 'minor'
                break
        return supposed_chunk

    def version_bump(self, new_version: tuple[int, ...]) -> str:
        """Bumps version number.

        Returns version number string as in changelog.

        :param new_version:

        """
        version_num = f"v{'.'.join(map(str, new_version))}"
        version_with_date = f"{self._prefix_version}{version_num} [{datetime.now().strftime('%Y-%m-%d')}]"

        replace = self.file_helper.line_replace

        replace(version_with_date)

        return version_num

    def add_change(self, description: str):
        """Adds change into changelog.

        :param description:

        """
        if not description:
            return

        marker = description[0]
        markers = self.change_markers

        if marker not in markers:
            marker = self.change_marker_default

        description = description.lstrip(f' {markers}')
        description = f'{self._prefix_change}{marker * 2} {description}'

        if description in self.get_changes():
            # Already registered, skip to prevent duplicates.
            return

        self.file_helper.insert(description, offset=self._offset_change)

    def get_changes(self) -> list[str]:
        """Returns a list of new version changes from a changelog."""

        changes = []

        for line in self.file_helper.iter_after(offset=self._offset_change):

            if not line.strip():
                break

            changes.append(line)

        return changes

    def get_version_summary(self) -> str:
        """Return version summary string."""

        return '\n'.join(self.get_changes()).strip()

    def sort_version_changes(self):
        """Sorts changes of the latest version inplace."""

        priorities = {prefix: priority for priority, prefix in enumerate(self.change_markers)}
        priority_default = 3

        def sorter(line):
            line = line.lower().replace('\'"`', '')
            priority = priorities.get(line[2], priority_default)
            return f'{priority} {line}'

        for line_offset, change in enumerate(sorted(self.get_changes(), key=sorter), 1):
            self.file_helper.line_replace(change, offset=line_offset)

    def write(self):
        self.sort_version_changes()
        super().write()


class Project:
    """Encapsulates application (project) related logic."""

    @staticmethod
    def find_packages(where: Path) -> list[Path]:
        if not where.is_dir():
            return []
        return [
            obj for obj in where.iterdir()
            if obj.is_dir() and (obj / '__init__.py').exists() and obj.name != 'tests'
        ]

    @classmethod
    def find_release_package(cls, project_path: Path, project_name: str) -> Path:
        packages = cls.find_packages(project_path) + cls.find_packages(project_path / 'src')
        preferred_name = re.sub(r'[-.]+', '_', project_name)
        preferred = [package for package in packages if package.name == preferred_name]
        candidates = preferred or packages

        if len(candidates) != 1:
            found = ', '.join(map(str, candidates)) or 'none'
            raise ProjectorException(f'Unable to identify release package; candidates: {found}.')

        return candidates[0]

    def __init__(self, project_path: Path = None, *, log_level: int = None):
        """
        :param project_path: Application root (containing pyproject.toml) path.
        :param log_level: Logging level

        """
        self.configure_logging(log_level)

        project_path = project_path or Path.cwd()
        self.project_path = Path(project_path).resolve()
        self.package: PackageData | None = None
        self.changelog: ChangelogData | None = None
        self._vcs = VcsHelper.get(self.project_path)
        self.venv = VenvHelper(self.project_path)
        self._project_data: dict | None = None
        self._setting: dict | None = None

    @property
    def vcs(self) -> VcsHelper:
        if self._vcs is None:
            raise ProjectorException(
                f'No supported VCS repository found in `{self.project_path}`.'
            )
        return self._vcs

    def configure_logging(self, verbosity_lvl: int = None, format: str = '%(message)s'):
        """Switches on logging at a given level.

        :param verbosity_lvl:
        :param format:

        """
        configure_logging(verbosity_lvl, logger=LOG, format=format)

    def get_project_data(self) -> dict:
        if self._project_data is None:
            path = self.project_path / 'pyproject.toml'
            if not path.exists():
                raise ProjectorException(
                    f'No `pyproject.toml` file found in `{self.project_path}`.'
                )
            with path.open('rb') as f:
                self._project_data = tomllib.load(f)
        return self._project_data

    def get_settings(self) -> dict:
        """Return project settings from pyproject.toml, or an empty dictionary."""
        if self._setting is None:
            self._setting = self.get_project_data().get('tool', {}).get('makeapp', {})
        return self._setting

    def _gather_data(self):
        """Gathers data relevant for project related functions."""

        if self.package or self.changelog:
            return

        with chdir(self.project_path):
            project_path = self.project_path

            LOG.debug(f'Gathering info from `{project_path}` directory ...')

            project_data = self.get_project_data()
            self.vcs.check()

            project_name = project_data.get('project', {}).get('name', project_path.name)
            package = self.find_release_package(project_path, project_name)
            LOG.debug(f'Found release package: {package}')

            self.package = PackageData.get(package_path=package)
            self.changelog = ChangelogData.get()

    def pull(self):
        """Pulls changes from a remote repository"""
        with chdir(self.project_path):
            self.vcs.pull()

    def get_release_info(self, increment: str | None = None) -> tuple[str, str]:
        """Returns release info tuple as part of release preparation.

        :param increment: Version chunk to increment (major, minor, patch)
            If not set, will be deduced from changelog data.

        """
        self._gather_data()
        changelog = self.changelog

        increment = increment or changelog.deduce_version_increment()

        next_version = self.package.version_bump(increment)
        next_version_str = changelog.version_bump(next_version)

        version_summary = changelog.get_version_summary()

        return next_version_str, version_summary

    def release(self, next_version_str: str, version_summary: str):
        """Makes application package release.

        * Bumps version number
        * Adds changelog info
        * Tags VCS
        """
        self._gather_data()
        vcs = self.vcs

        with chdir(self.project_path):

            for info in (self.package, self.changelog):
                info.write()
                vcs.add(info.filepath)

            LOG.debug('Commit VCS changes ...')

            vcs.commit(f'Release {next_version_str}')

            vcs.add_tag(next_version_str, version_summary, overwrite=True)

    def add_change(self, descriptions: list[str] | tuple[str, ...] | str, *, stage_modified: bool = True):
        """Add a change description into changelog.

        :param descriptions: Single change description.
            Or multiple changes descriptions in list or tuple.

        :param stage_modified: Whether to stage modified files to commit.

        """
        self._gather_data()
        LOG.debug('Adding change ...')

        with chdir(self.project_path):
            changelog = self.changelog

            if not isinstance(descriptions, (list, tuple)):
                descriptions = [descriptions]

            for description in descriptions:

                description = description.strip(' ')

                if not description.endswith(('.', '!')):
                    description += '.'

                changelog.add_change(description)

            changelog.write()

            commit_message = f'{changelog.filename} updated'

            files_to_stage = [changelog.filepath]

            # Commit will include everything already present in the index.
            pre_staged = self.vcs.run_command(['diff', '--cached', '--name-only'])

            if pre_staged:
                LOG.info('Previously staged files will be included: %s', ', '.join(pre_staged))

            if stage_modified:
                files_to_stage.extend(self.vcs.get_modified())

                # Set a description as a commit message.
                commit_message = '\n'.join(
                    description.lstrip(f' {changelog.change_markers}')
                    for description in descriptions
                )

            self.vcs.add(files_to_stage)
            self.vcs.commit(commit_message.strip())

    @staticmethod
    def _record_release_step(pending_path: Path, step: str) -> str:
        """Records the given release step into the pending state file and returns it."""
        pending_path.write_text(f'{{"step": "{step}"}}\n')
        return step

    def publish(self):
        """Uploads project data to remote VCS and Python Package Index server."""
        LOG.info('Publishing application ...')

        with chdir(self.project_path):
            pending_path = Path(RELEASE_STATE_FILENAME)
            step = None

            if pending_path.exists():
                step = json.loads(pending_path.read_text())['step']

            if step is None:
                DistHelper.upload()
                step = self._record_release_step(pending_path, 'git-push')

            if step == 'git-push':
                self.vcs.push()
                step = self._record_release_step(pending_path, 'github-release')

            if step == 'github-release':
                self.publish_github_release()
                pending_path.unlink()

    def publish_github_release(self):
        """Creates a GitHub release for the latest tag, if possible."""
        github = GithubHelper(self.vcs)

        if not github.is_available():
            LOG.warning('GitHub release was not created: `gh` CLI is not available.')
            return

        if not github.get_repo_slug():
            LOG.warning('GitHub release was not created: origin remote does not point to GitHub.')
            return

        url = github.create_release()
        LOG.info(f'GitHub release created: {url}')

    def run_tests(self, *, only: list[str] | None = None) -> dict[str, list[str]]:
        LOG.info('Running tests ...')
        with chdir(self.project_path):
            helper = TestsHelper(settings=self.get_settings().get('tests', {}), only=only)
            return helper.run_tests()

    def docs_check(self) -> list[str]:
        """Performs documentation checks (currently: external links).
        Returns a list of found problems.

        """
        return DocsHelper.check_links(self.project_path / 'docs')

    def get_python_requires(self) -> str | None:
        """Returns requires-python specification from pyproject.toml."""
        return self.get_project_data().get('project', {}).get('requires-python')

    def check_python_requires(self) -> list[str]:
        """Checks that the virtual environment Python satisfies requires-python.
        Returns found problems.

        """
        problems = []
        spec = self.get_python_requires()

        if spec is None:
            return problems

        match = re.search(r'>=\s*(\d+)\.(\d+)', spec)

        if not match:
            return problems

        floor = (int(match.group(1)), int(match.group(2)))
        venv_version = self.venv.get_python_version()

        if venv_version is not None and venv_version < floor:
            venv_version_str = '.'.join(map(str, venv_version))
            problems.append(
                f'Virtual environment Python {venv_version_str} does not satisfy requires-python ({spec}).')

        return problems

    def check_project_urls(self) -> list[str]:
        """Checks URLs declared in pyproject.toml [project.urls]. Returns found problems."""
        urls = self.get_project_data().get('project', {}).get('urls', {})

        return [f'Project URL is dead: {url}' for url in urls.values() if not DocsHelper.is_url_alive(url)]

    def check(self) -> list[str]:
        """Performs pre-release checks: style, tests, documentation build and links.
        Returns a list of found problems.

        """
        problems = []

        self.style()

        stats = self.run_tests()

        if stats[TestsHelper.KEY_FAIL]:
            problems.append(f"Tests failed: {' '.join(stats[TestsHelper.KEY_FAIL])}")

        self.docs(serve=False)

        problems.extend(self.docs_check())
        problems.extend(self.check_python_requires())
        problems.extend(self.check_project_urls())

        return problems

    def style(self):
        LOG.info('Styling ...')
        with chdir(self.project_path):
            Ruff.check(project_data=self.get_project_data())

    def docs(self, *, serve: bool = True):
        LOG.info('Making docs ...')
        with chdir(self.project_path):
            MkDocs.serve() if serve else MkDocs.build()

    def venv_init(self, *, reset: bool = False, register_tool: bool = False):
        with chdir(self.project_path):
            self.venv.initialize(reset=reset)

            register_tool and self.venv.register_tool()

    def tools_init(self, upgrade: bool = False):
        LOG.info(f'{"Upgrading" if upgrade else "Bootstrapping"} development tools ...')

        tools_default = [
            'ruff',
        ]

        LOG.info('Processing uv ...')

        if upgrade:
            Uv.upgrade()
        else:
            Uv.install()

        for tool in tools_default:
            LOG.info(f'Processing {tool} ...')

            Uv.tool_install(tool, upgrade=upgrade)
