"""
BaseRPMBuilder source preparation and mock configuration tests: a build
task's spec file, git reference and mock options are controlled by the task
creator and must never be executed on the build node host.
"""

import bz2
import collections
import io
import logging
import os
import subprocess
import tarfile
import textwrap
from unittest.mock import Mock, patch

import pytest
from albs_common_lib.errors import BuildConfigurationError, BuildError
from albs_common_lib.utils.git_utils import WrappedGitRepo

from build_node.builders.base_rpm_builder import (
    MODSIGN_CONTENT,
    MODSIGN_MACROS_PATH,
    BaseRPMBuilder,
)

MARKER = 'pwned'
GIT_ENV = {
    'GIT_AUTHOR_NAME': 'Test',
    'GIT_AUTHOR_EMAIL': 'test@example.com',
    'GIT_COMMITTER_NAME': 'Test',
    'GIT_COMMITTER_EMAIL': 'test@example.com',
}


def git(repo_dir, *args):
    subprocess.run(
        ['git', *args],
        cwd=repo_dir,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(tmp_path)
    yield tmp_path
    for root, _, files in os.walk(tmp_path):
        assert MARKER not in files, root


def make_repo(workdir, spec, files=None, branch='master'):
    repo_dir = workdir / 'project'
    repo_dir.mkdir()
    git(repo_dir, 'init', '-q', '-b', 'master')
    (repo_dir / 'project.spec').write_text(textwrap.dedent(spec))
    (repo_dir / 'project.c').write_text('int main() { return 0; }\n')
    for name, content in (files or {}).items():
        (repo_dir / name).write_text(content)
    git(repo_dir, 'add', '.')
    git(repo_dir, 'commit', '-q', '-m', 'initial')
    if branch != 'master':
        git(repo_dir, 'branch', branch)
    return repo_dir


def make_builder(task, git_ref, definitions=None):
    task.ref.git_ref = git_ref
    if definitions is not None:
        task.platform.data['definitions'] = definitions
    return BaseRPMBuilder(
        Mock(), logging.getLogger('test'), task, None, None, None
    )


def read_tar_bz2(path):
    with open(path, 'rb') as fd:
        data = bz2.decompress(fd.read())
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return sorted(tar.getnames())


def test_koji_sources_regular_spec(workdir, build_task):
    repo_dir = make_repo(
        workdir,
        """\
        %global commit 0123abcd
        Name: project
        Version: 1.0
        Release: 1%{?dist}
        Summary: Test
        License: MIT
        Source0: %{name}-%{version}.tar.bz2
        Source1: project.conf
        Source2: https://example.com/%{name}/%{commit}/data.tar.gz
        Patch0: fix.patch

        %description
        Test
        """,
        files={'project.conf': 'conf\n', 'fix.patch': 'patch\n'},
    )
    output_dir = workdir / 'output'
    output_dir.mkdir()
    builder = make_builder(build_task, 'master', {'dist': '.el9'})
    with patch(
        'build_node.builders.base_rpm_builder.download_file'
    ) as download_file:
        spec_path = builder.prepare_koji_sources(
            WrappedGitRepo(str(repo_dir)), str(repo_dir), str(output_dir)
        )
    assert spec_path == str(output_dir / 'project.spec')
    download_file.assert_called_once_with(
        'https://example.com/project/0123abcd/data.tar.gz', str(output_dir)
    )
    assert sorted(os.listdir(output_dir)) == [
        'fix.patch',
        'project-1.0.tar.bz2',
        'project.conf',
        'project.spec',
    ]
    assert 'project-1.0/project.c' in read_tar_bz2(
        output_dir / 'project-1.0.tar.bz2'
    )


def test_koji_sources_malicious_spec(workdir, build_task):
    branch = 'x;touch${IFS}pwned'
    repo_dir = make_repo(
        workdir,
        """\
        %define evil %(touch pwned; echo 1.0)
        %{lua: os.execute("touch pwned")}
        Name: project
        Version: 1.0
        Release: 1%{?dist}%(touch pwned)
        Summary: Test
        License: MIT
        Source0: a$(touch pwned)`touch pwned`;touch pwned;.tar.gz
        Source1: %{evil}.txt
        Patch0: fix.patch

        %description
        Test
        """,
        files={'fix.patch': 'patch\n'},
        branch=branch,
    )
    output_dir = workdir / 'output'
    output_dir.mkdir()
    builder = make_builder(
        build_task,
        branch,
        {
            'dist': '%(touch pwned)',
            'rhel': '%{lua:os.execute("touch pwned")}',
        },
    )
    builder.prepare_koji_sources(
        WrappedGitRepo(str(repo_dir)), str(repo_dir), str(output_dir)
    )
    tarball = output_dir / 'a$(touch pwned)`touch pwned`;touch pwned;.tar.gz'
    assert tarball.exists()
    assert 'project-1.0/project.c' in read_tar_bz2(tarball)
    assert (output_dir / 'fix.patch').exists()


def test_koji_sources_option_like_ref(workdir, build_task):
    repo_dir = make_repo(
        workdir,
        """\
        Name: project
        Version: 1.0
        Source0: project-1.0.tar.bz2
        """,
    )
    output_dir = workdir / 'output'
    output_dir.mkdir()
    builder = make_builder(build_task, '--output=/tmp/pwned')
    builder.prepare_koji_sources(
        WrappedGitRepo(str(repo_dir)), str(repo_dir), str(output_dir)
    )
    assert sorted(os.listdir(output_dir)) == ['project.spec']
    assert not os.path.exists('/tmp/pwned')


def test_download_remote_sources_does_not_evaluate(workdir):
    spec_path = workdir / 'test.spec'
    spec_path.write_text(
        textwrap.dedent(
            """\
            Name: project
            Version: %(touch pwned; echo 1.0)
            URL: https://example.com/%{name}
            Source0: https://example.com/project-%{version}.tar.gz
            Source1: https://example.com/present.tar.gz
            Source2: local.tar.gz
            Source3: %{url}/extra-%{?dist}.tar.gz
            """
        )
    )
    (workdir / 'present.tar.gz').write_text('x')
    with patch(
        'build_node.builders.base_rpm_builder.download_file'
    ) as download_file:
        BaseRPMBuilder.download_remote_sources(
            str(workdir), str(spec_path), {'dist': '.el9'}
        )
    # Source0 needs spec evaluation and is skipped, Source1 is present
    download_file.assert_called_once_with(
        'https://example.com/project/extra-.el9.tar.gz', str(workdir)
    )


def test_koji_sources_url_macro(workdir, build_task):
    repo_dir = make_repo(
        workdir,
        """\
        Name: project
        Version: 1.0
        URL: https://example.com/%{name}
        Source0: %{url}/archive/v%{version}/%{name}-%{version}.tar.gz
        """,
    )
    output_dir = workdir / 'output'
    output_dir.mkdir()
    builder = make_builder(build_task, 'master')
    with patch(
        'build_node.builders.base_rpm_builder.download_file'
    ) as download_file:
        builder.prepare_koji_sources(
            WrappedGitRepo(str(repo_dir)), str(repo_dir), str(output_dir)
        )
    download_file.assert_called_once_with(
        'https://example.com/project/archive/v1.0/project-1.0.tar.gz',
        str(output_dir),
    )


@pytest.mark.parametrize(
    'version, source0',
    [
        ('%(cat VERSION)', 'project-1.0.tar.gz'),
        ('1.0', 'project-%{shortcommit}.tar.gz'),
    ],
)
def test_koji_sources_unresolved_no_tarball(
    workdir, build_task, version, source0
):
    repo_dir = make_repo(
        workdir,
        """\
        %global shortcommit %(echo abc)
        Name: project
        Version: {0}
        Source0: {1}
        """.format(
            version, source0
        ),
    )
    output_dir = workdir / 'output'
    output_dir.mkdir()
    builder = make_builder(build_task, 'master')
    builder.prepare_koji_sources(
        WrappedGitRepo(str(repo_dir)), str(repo_dir), str(output_dir)
    )
    # a tarball with a wrong name or prefix isn't generated
    assert os.listdir(output_dir) == ['project.spec']


def test_build_rejects_invalid_mock_options(workdir, build_task):
    build_task.platform.data['definitions'] = {'dist': '%(touch pwned)'}
    builder = BaseRPMBuilder(
        Mock(), logging.getLogger('test'), build_task, None, None, None
    )
    with patch.object(BaseRPMBuilder, 'checkout_git_sources') as checkout:
        with pytest.raises(BuildError, match='must not contain'):
            builder.build()
    checkout.assert_not_called()


@patch('build_node.builders.base_rpm_builder.extract_metadata')
def test_is_build_excluded_does_not_evaluate(
    extract_metadata, workdir, build_task
):
    extract_metadata.return_value = {
        'exclusivearch': ['%(touch pwned)', 'x86_64'],
        'excludearch': ['%{lua:os.execute("touch pwned")}'],
    }
    builder = make_builder(build_task, 'master')
    assert builder.is_build_excluded('test.src.rpm') == (False, None)


@patch('build_node.builders.base_rpm_builder.extract_metadata')
def test_is_build_excluded_arch_macros(extract_metadata, build_task):
    builder = make_builder(build_task, 'master')
    extract_metadata.return_value = {'exclusivearch': ['%{ix86}']}
    excluded, reason = builder.is_build_excluded('test.src.rpm')
    assert excluded
    assert 'ExclusiveArch' in reason
    extract_metadata.return_value = {'excludearch': ['x86_64', 'aarch64']}
    excluded, reason = builder.is_build_excluded('test.src.rpm')
    assert excluded
    assert 'ExcludeArch' in reason


def make_config():
    config = Mock()
    config.base_arch = 'x86_64'
    config.mock_basedir = None
    config.npm_proxy = None
    return config


def execute_mock_config(mock_config, workdir):
    config_path = workdir / 'mock.cfg'
    mock_config.dump_to_file(str(config_path))

    def tree():
        return collections.defaultdict(tree)

    config_opts = tree()
    config_opts['plugin_conf']['bind_mount_opts']['dirs'] = []
    config_opts['nspawn_args'] = []
    namespace = {'config_opts': config_opts}
    exec(compile(config_path.read_text(), 'mock.cfg', 'exec'), namespace)
    return config_opts


def test_mock_config_secure_boot_macros(workdir, build_task):
    build_task.is_secure_boot = True
    build_task.platform.data.update({'mock': {}, 'yum': {}})
    mock_config = BaseRPMBuilder.generate_mock_config(make_config(), build_task)
    config_opts = execute_mock_config(mock_config, workdir)
    content = config_opts['files'][MODSIGN_MACROS_PATH]
    assert content == MODSIGN_CONTENT
    # rpm needs single backslashes as line continuations
    assert '%__spec_install_post \\\n' in content
    assert '\\\\' not in content


def test_mock_config_user_options(workdir, build_task):
    build_task.platform.data.update({
        'mock': {
            'target_arch': 'x86_64_v2',
            'module_enable': ['nodejs:18'],
        },
        'yum': {'exclude': 'kernel* foo-devel'},
    })
    mock_config = BaseRPMBuilder.generate_mock_config(make_config(), build_task)
    config_opts = execute_mock_config(mock_config, workdir)
    assert config_opts['target_arch'] == 'x86_64_v2'
    assert config_opts['module_enable'] == ['nodejs:18']
    assert '\nexclude = kernel* foo-devel\n' in config_opts['yum.conf']


def test_mock_config_rejects_yum_injection(build_task):
    build_task.platform.data.update({
        'mock': {},
        'yum': {'exclude': 'x"""\n__import__("os").system("touch pwned")\n#'},
    })
    with pytest.raises(ValueError):
        BaseRPMBuilder.generate_mock_config(make_config(), build_task)


def test_build_rejects_yum_injection(workdir, build_task):
    build_task.platform.data['yum'] = {'exclude': 'x"""\nimport os\n"""'}
    builder = BaseRPMBuilder(
        Mock(), logging.getLogger('test'), build_task, None, None, None
    )
    with patch.object(BaseRPMBuilder, 'checkout_git_sources') as checkout:
        with pytest.raises(BuildError):
            builder.build()
    checkout.assert_not_called()


def test_build_rejects_invalid_definitions_type(build_task):
    build_task.platform.data['definitions'] = ['dist']
    builder = BaseRPMBuilder(
        Mock(), logging.getLogger('test'), build_task, None, None, None
    )
    with pytest.raises(BuildError):
        builder.build()


def test_validation_error_type(build_task):
    from build_node.utils.mock_options import validate_platform_data

    with pytest.raises(BuildConfigurationError):
        validate_platform_data({'mock': {'target_arch': 'x;y'}})
