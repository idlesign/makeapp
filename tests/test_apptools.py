import logging
from pathlib import Path
from textwrap import dedent

import pytest

from makeapp.apptools import RELEASE_STATE_FILENAME, ChangelogData, Project
from makeapp.exceptions import CommandError, ProjectorException
from makeapp.helpers.github import GithubHelper
from makeapp.helpers.vcs import VcsHelper
from makeapp.helpers.venvs import VenvHelper
from makeapp.utils import run_command


def test_git(in_tmp_path, get_appmaker, assert_content, monkeypatch):

    get_appmaker()

    vcs = VcsHelper.get()
    vcs.commit('initial')

    project = Project()
    project.add_change(['fix1', '* change', '! warn', '+ add'])

    assert_content(in_tmp_path / 'CHANGELOG.md', [
        dedent('''
        * !! warn.
        * ++ add.
        * ++ Basic functionality.
        * ** change.
        * ** fix1.
        ''')
    ])

    version, summary = project.get_release_info()

    assert version == 'v0.1.0'
    assert summary == '* !! warn.\n* ++ add.\n* ++ Basic functionality.\n* ** change.\n* ** fix1.'

    project.release(version, summary)

    issued_commands = []

    def dummy_communicate(self, *args, **kwargs):
        issued_commands.append(self.args)
        return b'', b''

    monkeypatch.setattr('makeapp.utils.Popen.communicate', dummy_communicate)
    project.publish()

    assert issued_commands == [
        ['uv', 'build'],
        ['uv', 'publish'],
        ['git', 'push'],
        ['git', 'push', '--follow-tags'],
        ['git', 'remote', 'get-url', 'origin'],
    ]
    assert not (in_tmp_path / RELEASE_STATE_FILENAME).exists()


def test_publish_does_not_push_after_upload_failure(in_tmp_path, get_appmaker, monkeypatch):
    get_appmaker()
    project = Project()
    git_pushed = False

    def fail_upload():
        raise RuntimeError('upload failed')

    def push():
        nonlocal git_pushed
        git_pushed = True

    monkeypatch.setattr('makeapp.apptools.DistHelper.upload', fail_upload)
    monkeypatch.setattr(project.vcs, 'push', push)

    with pytest.raises(RuntimeError, match='upload failed'):
        project.publish()

    assert not git_pushed
    assert not (in_tmp_path / RELEASE_STATE_FILENAME).exists()


def test_publish_retries_pending_git_push(in_tmp_path, get_appmaker, monkeypatch):
    get_appmaker()
    project = Project()
    pending_path = in_tmp_path / RELEASE_STATE_FILENAME
    calls = []

    monkeypatch.setattr(
        'makeapp.apptools.DistHelper.upload',
        lambda: calls.append('upload'),
    )

    def fail_push():
        calls.append('push')
        raise RuntimeError('push failed')

    monkeypatch.setattr(project.vcs, 'push', fail_push)

    with pytest.raises(RuntimeError, match='push failed'):
        project.publish()

    assert calls == ['upload', 'push']
    assert pending_path.read_text() == '{"step": "git-push"}\n'

    monkeypatch.setattr(project.vcs, 'push', lambda: calls.append('retry push'))
    project.publish()

    assert calls == ['upload', 'push', 'retry push']
    assert not pending_path.exists()


def test_venv(in_tmp_path, get_appmaker, assert_content):

    get_appmaker()

    vcs = VcsHelper.get()
    vcs.commit('initial')

    project = Project()

    project.venv_init()
    assert_content(in_tmp_path / '.venv/pyvenv.cfg', [
        'version_info ='
    ])

    project.venv_init(reset=True)
    assert_content(in_tmp_path / '.venv/pyvenv.cfg', [
        'version_info ='
    ])


@pytest.mark.parametrize(('upgrade', 'command'), [
    (False, ['tool', 'install', 'ruff']),
    (True, ['tool', 'install', '--upgrade', 'ruff']),
])
def test_tools_init_uses_unpinned_global_ruff(tmp_path, monkeypatch, upgrade, command):
    config = tmp_path / 'pyproject.toml'
    config.write_text('[tool.ruff]\nrequired-version = "==0.13.1"\n')
    before = config.read_bytes()
    uv_actions = []
    issued = []
    monkeypatch.setattr('makeapp.apptools.Uv.install', lambda: uv_actions.append('install'))
    monkeypatch.setattr('makeapp.apptools.Uv.upgrade', lambda: uv_actions.append('upgrade'))
    monkeypatch.setattr('makeapp.apptools.Uv.exec', issued.append)

    Project(project_path=tmp_path).tools_init(upgrade=upgrade)

    assert uv_actions == ['upgrade' if upgrade else 'install']
    assert issued == [command]
    assert config.read_bytes() == before


def test_style_uses_shared_ruff(tmp_path, monkeypatch):
    (tmp_path / 'pyproject.toml').write_text('[project]\nname = "sample"\n')
    issued = []
    monkeypatch.setattr(
        'makeapp.utils.Uv.exec',
        lambda *args, **kwargs: pytest.fail('Unexpected project Ruff execution'),
    )
    monkeypatch.setattr(
        'makeapp.utils.run_command',
        lambda command, **kwargs: issued.append((command, Path.cwd())),
    )

    Project(project_path=tmp_path).style()

    assert issued == [(['ruff', 'check', '--fix'], tmp_path)]


def test_style_uses_project_ruff_version(tmp_path, monkeypatch):
    config = tmp_path / 'pyproject.toml'
    config.write_text('[tool.ruff]\nrequired-version = "==0.13.1"\n')
    before = config.read_bytes()
    issued = []
    monkeypatch.setattr(
        'makeapp.utils.run_command',
        lambda *args, **kwargs: pytest.fail('Unexpected shared Ruff execution'),
    )
    monkeypatch.setattr(
        'makeapp.utils.Uv.exec',
        lambda command: issued.append((command, Path.cwd())),
    )

    project = Project(project_path=tmp_path)
    project.get_project_data()
    monkeypatch.setattr(
        'makeapp.apptools.tomllib.load',
        lambda *args, **kwargs: pytest.fail('Unexpected pyproject.toml reread'),
    )
    project.style()

    assert issued == [(
        ['tool', 'run', '--from', 'ruff==0.13.1', 'ruff', 'check', '--fix'],
        tmp_path,
    )]
    assert config.read_bytes() == before
    assert not (tmp_path / '.venv').exists()


def test_style_uses_project_ruff_dependency(tmp_path, monkeypatch):
    (tmp_path / 'pyproject.toml').write_text(
        '[dependency-groups]\nlinters = ["ruff==0.12.0"]\n'
    )
    issued = []
    monkeypatch.setattr(
        'makeapp.utils.run_command',
        lambda *args, **kwargs: pytest.fail('Unexpected shared Ruff execution'),
    )
    monkeypatch.setattr(
        'makeapp.utils.Uv.exec',
        lambda command: issued.append((command, Path.cwd())),
    )

    Project(project_path=tmp_path).style()

    assert issued == [(
        ['run', '--group', 'linters', 'python', '-m', 'ruff', 'check', '--fix'],
        tmp_path,
    )]


def test_changelog(in_tmp_path):

    fchangelog = (in_tmp_path / ChangelogData.filename)
    fchangelog.write_text(dedent("""    # {{ app_name }} changelog

    ### Unreleased
    * ++ Basic functionality.

    """))

    def load():
        data_ = ChangelogData.get()
        contents_ = data_.file_helper.contents
        return data_, contents_

    data, contents = load()
    assert len(contents) == 5

    assert data.deduce_version_increment() == 'minor'
    data.sort_version_changes()

    data.add_change('Some fix')
    assert len(contents) == 6

    assert data.get_version_summary() == '* ** Some fix\n* ++ Basic functionality.'

    assert data.version_bump((1, 2, 3)) == 'v1.2.3'
    assert '1.2.3' in contents[2]
    data.write()
    changelog_bytes = fchangelog.read_bytes()
    assert changelog_bytes.endswith(b'\n')
    assert not changelog_bytes.endswith(b'\n\n')

    # another loop
    data, contents = load()
    assert len(contents) == 7  # Unreleased added
    assert data.deduce_version_increment() == 'patch'

    data.add_change('+ Some feature')
    assert len(contents) == 8
    assert data.deduce_version_increment() == 'minor'

    assert data.get_version_summary() == '* ++ Some feature'


def test_project_path_is_used_for_settings_and_commands(tmp_path, monkeypatch):
    project_path = tmp_path / 'target'
    project_path.mkdir()
    (project_path / 'pyproject.toml').write_text(
        '[tool.makeapp]\nmarker = "target"\n'
    )
    project = Project(project_path=project_path)
    command_paths = []

    def record_path(*args, **kwargs):
        command_paths.append(Path.cwd())
        return {
            'OK': [],
            'FAIL': [],
        }

    monkeypatch.setattr('makeapp.apptools.TestsHelper.run_tests', record_path)
    monkeypatch.setattr('makeapp.apptools.Ruff.check', record_path)
    monkeypatch.setattr('makeapp.apptools.MkDocs.build', record_path)
    monkeypatch.setattr(project.venv, 'initialize', record_path)

    assert project.get_settings() == {'marker': 'target'}
    project.run_tests()
    project.style()
    project.docs(serve=False)
    project.venv_init()

    assert command_paths == [project_path] * 4


def test_release_package_prefers_normalized_project_name(tmp_path):
    first = tmp_path / 'src' / 'first'
    preferred = tmp_path / 'src' / 'sample_package'
    first.mkdir(parents=True)
    preferred.mkdir()
    (first / '__init__.py').touch()
    (preferred / '__init__.py').touch()

    assert Project.find_release_package(tmp_path, 'sample-package') == preferred


def test_release_package_rejects_ambiguous_candidates(tmp_path):
    for name in ('first', 'second'):
        package = tmp_path / 'src' / name
        package.mkdir(parents=True, exist_ok=True)
        (package / '__init__.py').touch()

    with pytest.raises(ProjectorException, match='Unable to identify release package'):
        Project.find_release_package(tmp_path, 'unknown')


def test_project_reports_missing_vcs(tmp_path):
    (tmp_path / 'pyproject.toml').write_text('[project]\nname = "sample"\n')
    project = Project(project_path=tmp_path)

    with pytest.raises(ProjectorException, match='No supported VCS repository'):
        project.pull()


def test_changelog_finds_headings_after_preamble(in_tmp_path):
    fchangelog = in_tmp_path / ChangelogData.filename
    fchangelog.write_text(dedent('''
        # Sample changelog

        Project release history.

        ```md
        ### Unreleased
        ```

        ### v1.0.0 [2026-01-01]
        * ** Existing change.
    ''').lstrip())

    data = ChangelogData.get()
    line_idx = data.file_helper.line_idx

    assert data.file_helper.contents[line_idx] == '### Unreleased'
    assert data.file_helper.contents[line_idx + 2].startswith('### v1.0.0')


def test_changelog_add_change_dedup(in_tmp_path):
    fchangelog = (in_tmp_path / ChangelogData.filename)
    fchangelog.write_text(dedent("""    # dummy changelog

    ### Unreleased
    * ** Existing change.
    """))

    data = ChangelogData.get()
    data.add_change('Existing change.')
    data.add_change('Existing change.')
    data.add_change('! Important')

    assert data.get_changes() == [
        '* !! Important',
        '* ** Existing change.',
    ]


def test_changelog_blank_line_and_dash_bullets(in_tmp_path):
    fchangelog = in_tmp_path / ChangelogData.filename
    fchangelog.write_text(dedent("""    # dummy changelog

    ### Unreleased

    - Some feature.
    - Some fix.
    * ++ Marked feature.

    ### v1.0.0 [2026-01-01]
    * ** Old change.
    """))

    data = ChangelogData.get()
    contents = data.file_helper.contents

    # Blank line dropped, `- ` bullets become `* `, unmarked entries get `**`.
    assert data.get_changes() == [
        '* ** Some feature.',
        '* ** Some fix.',
        '* ++ Marked feature.',
    ]
    assert data.deduce_version_increment() == 'minor'

    data.add_change('+ Another feature')
    data.version_bump((1, 1, 0))
    data.write()

    assert contents[2].startswith('### v1.1.0 [')
    assert contents[3:7] == [
        '* ++ Another feature',
        '* ++ Marked feature.',
        '* ** Some feature.',
        '* ** Some fix.',
    ]
    assert fchangelog.read_text().endswith(dedent("""
    ### v1.0.0 [2026-01-01]
    * ** Old change.
    """))

    # An empty Unreleased keeps its blank line before the next heading.
    fchangelog.write_text(dedent("""    # dummy changelog

    ### Unreleased

    ### v1.0.0 [2026-01-01]
    * ** Old change.
    """))
    data = ChangelogData.get()
    contents = data.file_helper.contents
    assert data.get_changes() == []
    assert contents[3] == ''
    assert contents[4].startswith('### v1.0.0')


def test_add_change_notifies_pre_staged(in_tmp_path, get_appmaker, caplog):
    get_appmaker()

    (in_tmp_path / 'staged.txt').write_text('1')
    run_command(['git', 'add', 'staged.txt'])

    with caplog.at_level(logging.INFO):
        Project().add_change('Some change')

    assert 'Previously staged files will be included' in caplog.text
    assert 'staged.txt' in caplog.text


def test_add_change_commit_message_keeps_trailing_marker_chars(in_tmp_path, get_appmaker):
    get_appmaker()

    VcsHelper.get().commit('initial')

    Project().add_change(['+ Support of Python 3.12+'])

    message = run_command(['git', 'log', '-1', '--pretty=%B'])
    assert message == ['Support of Python 3.12+']


def test_publish_creates_github_release(in_tmp_path, get_appmaker, monkeypatch):
    get_appmaker()

    vcs = VcsHelper.get()
    vcs.commit('initial')

    project = Project()
    project.add_change(['+ Some feature'])
    version, summary = project.get_release_info()
    project.release(version, summary)

    monkeypatch.setattr(GithubHelper, 'is_available', lambda *args: True)
    monkeypatch.setattr(GithubHelper, 'get_repo_slug', lambda self: 'owner/repo')
    monkeypatch.setattr(GithubHelper, 'get_latest_tag', lambda self: version)

    issued_commands = []

    def dummy_communicate(self, *args, **kwargs):
        issued_commands.append(self.args)
        return b'', b''

    monkeypatch.setattr('makeapp.utils.Popen.communicate', dummy_communicate)
    project.publish()

    assert ['gh', 'release', 'create', version, '--title', version, '--notes-from-tag'] in issued_commands


def test_publish_indicates_missing_github_release(in_tmp_path, get_appmaker, monkeypatch, caplog):
    get_appmaker()

    vcs = VcsHelper.get()
    vcs.commit('initial')

    project = Project()
    project.add_change(['+ Some feature'])
    version, summary = project.get_release_info()
    project.release(version, summary)

    monkeypatch.setattr(GithubHelper, 'is_available', lambda *args: True)
    monkeypatch.setattr(GithubHelper, 'get_repo_slug', lambda self: None)

    monkeypatch.setattr('makeapp.utils.Popen.communicate', lambda self, *a, **k: (b'', b''))
    project.publish()

    assert 'GitHub release was not created' in caplog.text


def test_publish_retries_pending_github_release(in_tmp_path, get_appmaker, monkeypatch):
    get_appmaker()

    vcs = VcsHelper.get()
    vcs.commit('initial')

    project = Project()
    project.add_change(['+ Some feature'])
    version, summary = project.get_release_info()
    project.release(version, summary)

    pending_path = in_tmp_path / RELEASE_STATE_FILENAME
    calls = []

    monkeypatch.setattr('makeapp.apptools.DistHelper.upload', lambda: calls.append('upload'))
    monkeypatch.setattr(project.vcs, 'push', lambda: calls.append('push'))
    monkeypatch.setattr(GithubHelper, 'is_available', lambda *args: True)
    monkeypatch.setattr(GithubHelper, 'get_repo_slug', lambda self: 'owner/repo')

    def fail_release(self, tag=None):
        calls.append('github-release')
        raise CommandError('gh failed')

    monkeypatch.setattr(GithubHelper, 'create_release', fail_release)

    with pytest.raises(CommandError, match='gh failed'):
        project.publish()

    assert calls == ['upload', 'push', 'github-release']
    assert pending_path.read_text() == '{"step": "github-release"}\n'

    monkeypatch.setattr(
        GithubHelper, 'create_release', lambda self, tag=None: calls.append('retry github-release') or 'url')

    project.publish()

    assert calls == ['upload', 'push', 'github-release', 'retry github-release']
    assert not pending_path.exists()


@pytest.mark.parametrize(('line', 'expected'), [
    ('* !! Removed something.', True),
    ('* -- Dropped something.', True),
    ('* ++ Added something.', False),
    ('* ** Fixed something.', False),
])
def test_changelog_is_breaking_change(line, expected):
    assert ChangelogData.is_breaking_change(line) is expected


class TestCheckPythonRequires:

    def make_project(self, tmp_path, monkeypatch, requires_python=None, venv_python=None):
        pyproject = '[project]\nname = "sample"\n'

        if requires_python:
            pyproject += f'requires-python = "{requires_python}"\n'

        (tmp_path / 'pyproject.toml').write_text(pyproject)

        if venv_python:
            monkeypatch.setattr(VenvHelper, 'get_python_version', lambda self: venv_python)

        return Project(project_path=tmp_path)

    def test_fresh_floor_and_venv_drift(self, tmp_path, monkeypatch):
        project = self.make_project(tmp_path, monkeypatch, requires_python='>=3.13', venv_python=(3, 11))

        problems = project.check_python_requires()

        assert problems == ['Virtual environment Python 3.11 does not satisfy requires-python (>=3.13).']

    def test_no_spec(self, tmp_path, monkeypatch):
        project = self.make_project(tmp_path, monkeypatch)

        assert project.check_python_requires() == []


class TestCheckProjectUrls:

    def test_dead_urls(self, tmp_path, monkeypatch):
        (tmp_path / 'pyproject.toml').write_text(
            '[project]\nname = "sample"\n'
            '[project.urls]\nHomepage = "https://ok.example/"\nDocs = "https://dead.example/"\n')

        monkeypatch.setattr(
            'makeapp.apptools.DocsHelper.is_url_alive',
            lambda url: 'dead' not in url)

        project = Project(project_path=tmp_path)

        assert project.check_project_urls() == ['Project URL is dead: https://dead.example/']
