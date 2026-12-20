"""Tests for sase_github.workspace_plugin module (GitHub-specific functions)."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sase.workspace_provider import (
    ExternalRepoCloneResult,
    ResolvedRef,
    SUBMITTED_CHECK_EXIT_CODE_CLOSED,
)

from sase_github.workspace.projects import (
    enabled_project_records,
    github_workspace_dir,
    projects_base,
)
from sase_github.workspace.refs import peek_gh_ref, resolve_gh_ref
from sase_github.workspace.remotes import (
    DEFAULT_CLONE_TIMEOUT_SECONDS,
    ENV_CLONE_TIMEOUT,
    clone_gh_repo,
    clone_git_timeout,
)
from sase_github.workspace.sdd_repo import (
    probe_github_repo_detail,
    sidecar_sdd_candidates,
)
from sase_github.workspace.submit import _extract_pr_number
from sase_github.workspace_plugin import GitHubWorkspacePlugin


def _write_project(home: Path, project_name: str, content: str) -> Path:
    project_dir = home / ".sase" / "projects" / project_name
    project_dir.mkdir(parents=True, exist_ok=True)
    project_file = project_dir / f"{project_name}.sase"
    project_file.write_text(content, encoding="utf-8")
    return project_file


def _github_workspace(home: Path, user: str, project: str) -> str:
    workspace = home / "projects" / "github" / user / project
    workspace.mkdir(parents=True, exist_ok=True)
    return str(workspace) + "/"


def _home_patches(home: Path) -> tuple[object, object]:
    return (
        patch("sase_github.workspace.projects.Path.home", return_value=home),
        patch.dict(os.environ, {"SASE_HOME": str(home / ".sase")}),
    )


def _run_submitted_check_script(
    tmp_path: Path, gh_body: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!/bin/bash\n{gh_body}\n", encoding="utf-8")
    gh.chmod(0o755)

    script = GitHubWorkspacePlugin().ws_generate_submitted_check_script("42", "git")
    assert script is not None

    script_path = tmp_path / "check.sh"
    script_path.write_text(f"#!/bin/bash\n{script}\n", encoding="utf-8")
    script_path.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
    }
    return subprocess.run(
        [str(script_path)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _completed_gh_repo_list(
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["gh", "repo", "list"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _completed(
    *,
    args: list[str] | None = None,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=args or ["cmd"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _sdd_label_create_cmd(repo: str) -> list[str]:
    return [
        "gh",
        "label",
        "create",
        "sase--sdd",
        "--repo",
        repo,
        "--description",
        "SASE SDD sidecar repository",
        "--color",
        "0e8a16",
        "--force",
    ]


@pytest.fixture(autouse=True)
def _default_github_host() -> object:
    with patch("sase_github.config.get_default_github_host", return_value="github.com"):
        yield


@pytest.mark.parametrize(
    ("gh_body", "expected_code", "expected_state"),
    [
        ("printf 'MERGED\\n'", 0, "MERGED"),
        ("printf 'CLOSED\\n'", SUBMITTED_CHECK_EXIT_CODE_CLOSED, "CLOSED"),
        ("printf 'OPEN\\n'", 1, "OPEN"),
        ("exit 2", 1, "<unavailable>"),
    ],
)
def test_submitted_check_script_reports_pr_state(
    tmp_path: Path,
    gh_body: str,
    expected_code: int,
    expected_state: str,
) -> None:
    result = _run_submitted_check_script(tmp_path, gh_body)

    assert result.returncode == expected_code
    assert f"PR state: {expected_state}" in result.stdout


def test_submitted_check_script_has_no_bare_exit_statement() -> None:
    script = GitHubWorkspacePlugin().ws_generate_submitted_check_script("42", "git")
    assert script is not None

    for line in script.splitlines():
        stripped = line.strip()
        assert stripped != "exit"
        assert not stripped.startswith("exit ")


def test_submitted_check_closed_literal_matches_sase_contract() -> None:
    script = GitHubWorkspacePlugin().ws_generate_submitted_check_script("42", "git")
    assert script is not None
    assert f"(exit {SUBMITTED_CHECK_EXIT_CODE_CLOSED})" in script


def test_workspace_metadata_advertises_external_gh_scheme() -> None:
    metadata = GitHubWorkspacePlugin().ws_get_workflow_metadata()

    assert metadata is not None
    assert metadata.external_repo_schemes == ("gh",)


def test_external_git_source_is_canonical_and_preserves_transport_order() -> None:
    plugin = GitHubWorkspacePlugin()
    with patch(
        "sase_github.workspace_plugin.clone_git_timeout", return_value=321.0
    ):
        shorthand = plugin.ws_external_git_source("gh", "acme/widget")
        explicit = plugin.ws_external_git_source("gh", "gh:acme/widget")

    assert shorthand == explicit
    assert shorthand == {
        "canonical_name": "gh:acme/widget",
        "host": "github.com",
        "owner": "acme",
        "name": "widget",
        "transport_urls": [
            "git@github.com:acme/widget.git",
            "https://github.com/acme/widget.git",
        ],
        "timeout": 321.0,
    }


def test_external_git_source_supports_enterprise_and_rejects_invalid_refs() -> None:
    plugin = GitHubWorkspacePlugin()
    with patch(
        "sase_github.config.get_github_hosts",
        return_value=["github.com", "ghe.example.test"],
    ):
        source = plugin.ws_external_git_source(
            "gh", "ghe.example.test/acme/widget"
        )
        assert plugin.ws_external_git_source("gh", "not/a/ref/extra") is None

    assert source is not None
    assert source["canonical_name"] == "gh:ghe.example.test/acme/widget"
    assert source["transport_urls"] == [
        "git@ghe.example.test:acme/widget.git",
        "https://ghe.example.test/acme/widget.git",
    ]


def test_external_git_source_is_optional_for_older_hosts() -> None:
    # Pluggy accepts the optional hook implementation even when an older host
    # has not registered the corresponding hookspec.
    from pluggy import PluginManager

    manager = PluginManager("sase_workspace")
    manager.register(GitHubWorkspacePlugin())
    assert len(manager.get_plugins()) == 1


def test_external_repo_hook_clones_and_reports_canonical_result(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "widget"
    plugin = GitHubWorkspacePlugin()

    assert plugin.ws_clone_external_repo("gl", "acme/widget", str(dest)) is None
    with (
        patch("sase_github.workspace_plugin.clone_gh_repo") as clone,
        patch(
            "sase_github.workspace_plugin.get_default_branch",
            return_value="origin/trunk",
        ),
    ):
        result = plugin.ws_clone_external_repo("gh", "acme/widget", str(dest))

    assert result == ExternalRepoCloneResult(
        canonical_name="gh:acme/widget",
        dest_dir=str(dest),
        default_branch="trunk",
    )
    clone.assert_called_once_with("acme", "widget", str(dest), host="github.com")


def test_external_repo_hook_clones_host_qualified_ref(tmp_path: Path) -> None:
    dest = tmp_path / "widget"
    plugin = GitHubWorkspacePlugin()

    with (
        patch(
            "sase_github.config.get_github_hosts",
            return_value=["github.com", "ghe.example.test"],
        ),
        patch("sase_github.workspace_plugin.clone_gh_repo") as clone,
        patch(
            "sase_github.workspace_plugin.get_default_branch",
            return_value="origin/trunk",
        ),
    ):
        result = plugin.ws_clone_external_repo(
            "gh", "ghe.example.test/acme/widget", str(dest)
        )

    assert result == ExternalRepoCloneResult(
        canonical_name="gh:ghe.example.test/acme/widget",
        dest_dir=str(dest),
        default_branch="trunk",
    )
    clone.assert_called_once_with("acme", "widget", str(dest), host="ghe.example.test")


class TestHostAwareWorkspace:
    def test_github_com_workspace_path_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            with patch("sase_github.workspace.projects.Path.home", return_value=home):
                assert github_workspace_dir("alice", "repo", host="github.com") == (
                    str(home / "projects" / "github" / "alice" / "repo") + "/"
                )

    def test_enterprise_workspace_path_is_namespaced_by_host(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            with patch("sase_github.workspace.projects.Path.home", return_value=home):
                assert github_workspace_dir(
                    "alice",
                    "repo",
                    host="github.enterprise.test",
                ) == (
                    str(
                        home
                        / "projects"
                        / "github"
                        / "github.enterprise.test"
                        / "alice"
                        / "repo"
                    )
                    + "/"
                )

    def test_clone_uses_enterprise_ssh_url_first(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = str(Path(d) / "repo")
            with patch("sase_github.workspace.remotes.subprocess.run") as mock_run:
                clone_gh_repo(
                    "alice",
                    "repo",
                    target,
                    host="github.enterprise.test",
                )

        assert mock_run.call_args[0][0] == [
            "git",
            "clone",
            "git@github.enterprise.test:alice/repo.git",
            target,
        ]
        assert mock_run.call_args.kwargs["stdin"] is subprocess.DEVNULL
        assert mock_run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"

    def test_clone_uses_ssh_url_form_when_host_has_port(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = str(Path(d) / "repo")
            with patch("sase_github.workspace.remotes.subprocess.run") as mock_run:
                clone_gh_repo(
                    "alice",
                    "repo",
                    target,
                    host="github.enterprise.test:2222",
                )

        assert mock_run.call_args[0][0] == [
            "git",
            "clone",
            "ssh://git@github.enterprise.test:2222/alice/repo.git",
            target,
        ]

    def test_clone_falls_back_to_https_after_ssh_failure(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = str(Path(d) / "repo")
            ssh_failure = subprocess.CalledProcessError(
                128,
                ["git", "clone"],
                stderr="ssh denied",
            )
            with patch(
                "sase_github.workspace.remotes.subprocess.run",
                side_effect=[ssh_failure, MagicMock(returncode=0)],
            ) as mock_run:
                clone_gh_repo(
                    "alice",
                    "repo",
                    target,
                    host="github.enterprise.test",
                )

        assert mock_run.call_args_list[0][0][0] == [
            "git",
            "clone",
            "git@github.enterprise.test:alice/repo.git",
            target,
        ]
        assert mock_run.call_args_list[1][0][0] == [
            "git",
            "clone",
            "https://github.enterprise.test/alice/repo.git",
            target,
        ]

    def test_clone_removes_partial_ssh_target_before_https_retry(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "repo"
            calls = 0

            def clone_attempt(
                command: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                nonlocal calls
                calls += 1
                clone_target = Path(command[-1])
                clone_target.mkdir()
                if calls == 1:
                    (clone_target / "partial").write_text("ssh", encoding="utf-8")
                    raise subprocess.CalledProcessError(
                        128,
                        command,
                        stderr="ssh denied",
                    )
                assert not (clone_target / "partial").exists()
                return _completed(args=command)

            with patch(
                "sase_github.workspace.remotes.subprocess.run",
                side_effect=clone_attempt,
            ):
                remote = clone_gh_repo("alice", "repo", str(target))

        assert calls == 2
        assert remote == "https://github.com/alice/repo.git"

    def test_clone_both_fail_error_includes_both_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = str(Path(d) / "repo")
            ssh_failure = subprocess.CalledProcessError(
                128,
                ["git", "clone"],
                stderr="ssh denied",
            )
            https_failure = subprocess.CalledProcessError(
                128,
                ["git", "clone"],
                stderr="https denied",
            )
            with patch(
                "sase_github.workspace.remotes.subprocess.run",
                side_effect=[ssh_failure, https_failure],
            ):
                with pytest.raises(RuntimeError) as exc_info:
                    clone_gh_repo(
                        "alice",
                        "repo",
                        target,
                        host="github.enterprise.test",
                    )

        message = str(exc_info.value)
        assert "SSH clone" in message
        assert "ssh denied" in message
        assert "HTTPS clone" in message
        assert "https denied" in message
        assert "gh auth login" in message

    def test_clone_failure_removes_final_partial_target(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "repo"

            def fail_with_partial(
                command: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                clone_target = Path(command[-1])
                clone_target.mkdir()
                (clone_target / "partial").write_text("nope", encoding="utf-8")
                raise subprocess.CalledProcessError(
                    128,
                    command,
                    stderr="denied",
                )

            with (
                patch(
                    "sase_github.workspace.remotes.subprocess.run",
                    side_effect=fail_with_partial,
                ),
                pytest.raises(RuntimeError),
            ):
                clone_gh_repo("alice", "repo", str(target))

            assert not target.exists()

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_repo_path_uses_default_enterprise_host(
        self,
        mock_branch: MagicMock,
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            path_patch, env_patch = _home_patches(home)
            with (
                path_patch,
                env_patch,
                patch(
                    "sase_github.config.get_default_github_host",
                    return_value="github.enterprise.test",
                ),
                patch("sase_github.workspace.remotes.subprocess.run") as mock_run,
            ):
                result = resolve_gh_ref("alice/repo")

        expected = (
            str(
                home
                / "projects"
                / "github"
                / "github.enterprise.test"
                / "alice"
                / "repo"
            )
            + "/"
        )
        assert result.primary_workspace_dir == expected
        assert mock_run.call_args[0][0] == [
            "git",
            "clone",
            "git@github.enterprise.test:alice/repo.git",
            expected.rstrip("/"),
        ]


def test_projects_base_honors_sase_home(tmp_path: Path) -> None:
    sase_home = tmp_path / "custom-home"
    with patch.dict(os.environ, {"SASE_HOME": str(sase_home)}):
        assert projects_base() == sase_home / "projects"


class TestCloneTimeout:
    def test_clone_passes_default_timeout_to_git(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = str(Path(d) / "repo")
            with patch("sase_github.workspace.remotes.subprocess.run") as mock_run:
                clone_gh_repo("alice", "repo", target)

        assert mock_run.call_args.kwargs["timeout"] == clone_git_timeout()
        assert clone_git_timeout() >= DEFAULT_CLONE_TIMEOUT_SECONDS

    def test_clone_explicit_timeout_overrides_default(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = str(Path(d) / "repo")
            with patch("sase_github.workspace.remotes.subprocess.run") as mock_run:
                clone_gh_repo("alice", "repo", target, timeout=5.0)

        assert mock_run.call_args.kwargs["timeout"] == 5.0

    def test_clone_timeout_env_override(self) -> None:
        with (
            tempfile.TemporaryDirectory() as d,
            patch.dict(os.environ, {ENV_CLONE_TIMEOUT: "42"}),
        ):
            assert clone_git_timeout() == 42.0
            target = str(Path(d) / "repo")
            with patch("sase_github.workspace.remotes.subprocess.run") as mock_run:
                clone_gh_repo("alice", "repo", target)

        assert mock_run.call_args.kwargs["timeout"] == 42.0

    def test_clone_timeout_cleans_up_and_reports_remediation(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "repo"

            def hang_forever(
                command: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                clone_target = Path(command[-1])
                clone_target.mkdir()
                (clone_target / "partial").write_text("stuck", encoding="utf-8")
                raise subprocess.TimeoutExpired(command, 5.0)

            with (
                patch(
                    "sase_github.workspace.remotes.subprocess.run",
                    side_effect=hang_forever,
                ),
                pytest.raises(RuntimeError) as exc_info,
            ):
                clone_gh_repo("alice", "repo", str(target), timeout=5.0)

            assert not target.exists()

        message = str(exc_info.value)
        assert "timed out after 5s" in message
        assert "SSH clone" in message
        assert "HTTPS clone" in message
        assert "gh auth login" in message


class TestRepoCandidateCompletion:
    def test_does_not_claim_other_workflow_types(self) -> None:
        assert GitHubWorkspacePlugin().ws_list_repo_candidates("git", "alice") is None

    def test_nested_namespace_is_unsupported(self) -> None:
        result = GitHubWorkspacePlugin().ws_list_repo_candidates("gh", "group/sub")

        assert result is not None
        assert result.status == "error"
        assert result.error_kind == "unsupported_namespace"
        assert result.provider_display == "GitHub"
        assert result.entries == ()

    def test_maps_gh_repo_list_fields(self) -> None:
        payload = [
            {
                "name": "sase",
                "description": "Structured agents",
                "visibility": "PRIVATE",
                "isArchived": False,
                "isFork": True,
                "pushedAt": "2026-07-07T17:00:00Z",
            },
            {
                "name": "empty",
                "description": None,
                "visibility": "PUBLIC",
                "isArchived": True,
                "isFork": False,
                "pushedAt": None,
            },
        ]

        with (
            patch(
                "sase_github.workspace.completion._repo_completion_limit",
                return_value=2,
            ),
            patch(
                "sase_github.workspace.completion.subprocess.run",
                return_value=_completed_gh_repo_list(stdout=json.dumps(payload)),
            ) as mock_run,
        ):
            result = GitHubWorkspacePlugin().ws_list_repo_candidates("gh", "alice")

        assert result is not None
        assert result.status == "ok"
        assert result.provider_display == "GitHub"
        assert len(result.entries) == 2
        assert result.entries[0].name == "sase"
        assert result.entries[0].ref == "alice/sase"
        assert result.entries[0].description == "Structured agents"
        assert result.entries[0].visibility == "private"
        assert result.entries[0].is_fork is True
        assert result.entries[0].is_archived is False
        assert result.entries[0].pushed_at == "2026-07-07T17:00:00Z"
        assert result.entries[1].description == ""
        assert result.entries[1].visibility == "public"
        assert result.entries[1].is_archived is True
        assert result.entries[1].pushed_at is None
        assert mock_run.call_args[0][0] == [
            "gh",
            "repo",
            "list",
            "alice",
            "--json",
            "name,description,visibility,isArchived,isFork,pushedAt,"
            "id,viewerPermission,isEmpty",
            "--limit",
            "2",
        ]
        assert mock_run.call_args.kwargs["stdin"] is subprocess.DEVNULL
        assert mock_run.call_args.kwargs["env"]["GH_PROMPT_DISABLED"] == "1"
        assert mock_run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"

    def test_uses_default_github_host_for_gh_host_env(self) -> None:
        with (
            patch(
                "sase_github.config.get_default_github_host",
                return_value="github.enterprise.test",
            ),
            patch(
                "sase_github.workspace.completion.subprocess.run",
                return_value=_completed_gh_repo_list(stdout="[]"),
            ) as mock_run,
        ):
            result = GitHubWorkspacePlugin().ws_list_repo_candidates("gh", "alice")

        assert result is not None
        assert result.status == "ok"
        assert mock_run.call_args.kwargs["env"]["GH_HOST"] == "github.enterprise.test"
        assert mock_run.call_args.kwargs["env"]["GH_PROMPT_DISABLED"] == "1"

    @pytest.mark.parametrize(
        ("side_effect", "return_value", "expected_kind", "expected_message"),
        [
            (FileNotFoundError(), None, "tool_missing", "install the gh CLI"),
            (
                subprocess.TimeoutExpired(["gh"], timeout=10),
                None,
                "network",
                "network error",
            ),
            (
                None,
                _completed_gh_repo_list(
                    returncode=1,
                    stderr="To get started with GitHub CLI, run: gh auth login",
                ),
                "auth",
                "gh auth login",
            ),
            (
                None,
                _completed_gh_repo_list(
                    returncode=1,
                    stderr="Could not resolve to a User with the login of 'alice'",
                ),
                "not_found",
                "not found",
            ),
            (
                None,
                _completed_gh_repo_list(
                    returncode=1,
                    stderr="dial tcp: lookup api.github.com: no such host",
                ),
                "network",
                "network error",
            ),
            (
                None,
                _completed_gh_repo_list(returncode=1, stderr="GraphQL failed"),
                "unknown",
                "GraphQL failed",
            ),
            (
                None,
                _completed_gh_repo_list(returncode=0, stdout="{"),
                "unknown",
                "unexpected gh output",
            ),
        ],
    )
    def test_error_mapping(
        self,
        side_effect: BaseException | None,
        return_value: subprocess.CompletedProcess[str] | None,
        expected_kind: str,
        expected_message: str,
    ) -> None:
        with patch(
            "sase_github.workspace.completion.subprocess.run",
            side_effect=side_effect,
            return_value=return_value,
        ):
            result = GitHubWorkspacePlugin().ws_list_repo_candidates("gh", "alice")

        assert result is not None
        assert result.status == "error"
        assert result.error_kind == expected_kind
        assert expected_message in result.message
        assert result.provider_display == "GitHub"
        assert result.entries == ()


class TestRefNamespaceCompletion:
    def test_does_not_claim_other_workflow_types(self) -> None:
        assert GitHubWorkspacePlugin().ws_list_ref_namespaces("git") is None

    def test_lists_owners_from_active_canonical_project_records(self) -> None:
        records = [
            SimpleNamespace(project_name="gh_sase-org__sase"),
            SimpleNamespace(project_name="gh_bbugyi200__dotfiles"),
            SimpleNamespace(project_name="gh_sase-org__sase-core"),
            SimpleNamespace(project_name="sase"),
            SimpleNamespace(project_name="gh_missing_separator"),
            SimpleNamespace(project_name="gh___repo"),
            SimpleNamespace(project_name="gh_owner__"),
        ]

        with (
            patch(
                "sase_github.workspace.completion.enabled_project_records",
                return_value=records,
            ),
            patch("sase_github.config.get_github_orgs", return_value=[]),
            patch(
                "sase_github.workspace.onboarding.read_gh_account",
                return_value="",
            ),
        ):
            result = GitHubWorkspacePlugin().ws_list_ref_namespaces("gh")

        assert result is not None
        assert result.account == ""
        assert [
            (entry.name, entry.description, entry.kind_label)
            for entry in result.entries
        ] == [
            ("bbugyi200", "1 enabled project", "org"),
            ("sase-org", "2 enabled projects", "org"),
        ]

    def test_unions_config_orgs_with_case_insensitive_dedupe(self) -> None:
        records = [SimpleNamespace(project_name="gh_sase-org__sase")]

        with (
            patch(
                "sase_github.workspace.completion.enabled_project_records",
                return_value=records,
            ),
            patch(
                "sase_github.config.get_github_orgs",
                return_value=["SASE-ORG", "bbugyi200", ""],
            ),
            patch(
                "sase_github.workspace.onboarding.read_gh_account",
                return_value="",
            ),
        ):
            result = GitHubWorkspacePlugin().ws_list_ref_namespaces("gh")

        assert result is not None
        assert [(entry.name, entry.description) for entry in result.entries] == [
            ("bbugyi200", "from github_orgs"),
            ("sase-org", "1 enabled project"),
        ]

    def test_enabled_records_helper_filters_to_enabled_lifecycle(
        self, tmp_path: Path
    ) -> None:
        projects_base = tmp_path / "projects"
        projects_base.mkdir()

        with patch(
            "sase.core.project_lifecycle_facade.list_project_records",
            return_value=[],
        ) as list_records:
            assert enabled_project_records(projects_base) == []

        list_records.assert_called_once_with(
            projects_base,
            ["enabled"],
            include_home=False,
        )

    def test_ref_namespace_listing_does_not_spawn_subprocesses(self) -> None:
        records = [SimpleNamespace(project_name="gh_sase-org__sase")]

        with (
            patch(
                "sase_github.workspace.completion.enabled_project_records",
                return_value=records,
            ),
            patch("sase_github.config.get_github_orgs", return_value=["bbugyi200"]),
            patch(
                "sase_github.workspace.onboarding.read_gh_account",
                return_value="",
            ),
            patch(
                "subprocess.run",
                side_effect=AssertionError("namespace completion must stay local"),
            ),
        ):
            result = GitHubWorkspacePlugin().ws_list_ref_namespaces("gh")

        assert result is not None
        assert [entry.name for entry in result.entries] == ["bbugyi200", "sase-org"]


class TestSddMaterialization:
    def test_metadata_declares_separate_repo_policy(self) -> None:
        metadata = GitHubWorkspacePlugin().ws_get_workflow_metadata()

        assert metadata is not None
        assert metadata.sdd_storage_policy == "separate_repo"

    @pytest.mark.parametrize(
        ("config", "expected_repo"),
        [
            ({}, "acme/widget--sdd"),
            ({"sdd": {"repo": {"name": "other/custom-sdd"}}}, "other/custom-sdd"),
        ],
    )
    def test_preflight_reports_missing_sidecar_without_mutations(
        self,
        tmp_path: Path,
        config: dict[str, object],
        expected_repo: str,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(
                    stdout="https://github.enterprise.test/acme/widget.git\n"
                )
            if cmd[:3] == ["gh", "repo", "view"]:
                assert kwargs["env"]["GH_HOST"] == "github.enterprise.test"
                return _completed(returncode=1, stderr="repository not found")
            raise AssertionError(f"unexpected mutating command: {cmd}")

        merged = {"github_hosts": ["github.enterprise.test"], **config}
        with (
            patch("sase_github.config.load_merged_config", return_value=merged),
            patch("subprocess.run", side_effect=run),
        ):
            result = GitHubWorkspacePlugin().ws_preflight_sdd_sidecar(
                str(primary),
                str(primary),
                {},
            )

        assert result is not None
        assert result.status == "not_found"
        assert result.provider == "GitHub"
        assert result.host == "github.enterprise.test"
        assert result.repo == expected_repo
        assert result.visibility == "public"
        assert [cmd[:3] for cmd in calls] == [
            ["git", "config", "--get"],
            ["gh", "repo", "view"],
        ]
        assert not (primary / ".sase").exists()

    def test_preflight_reports_existing_and_unavailable_sidecars(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()

        def run_found(
            cmd: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(stdout="widget--sdd\n")
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run_found):
            found = GitHubWorkspacePlugin().ws_preflight_sdd_sidecar(
                str(primary), str(primary), {}
            )
        assert found is not None
        assert found.status == "found"

        def run_unavailable(
            cmd: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr="authentication required")
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run_unavailable):
            unavailable = GitHubWorkspacePlugin().ws_preflight_sdd_sidecar(
                str(primary), str(primary), {}
            )
        assert unavailable is not None
        assert unavailable.status == "unavailable"
        assert "gh auth login" in unavailable.message

    def test_archived_probe_is_unavailable_and_surfaces_through_adoption(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(stdout="widget--sdd\ttrue\n")
            raise AssertionError(f"archived repository must not be adopted: {cmd}")

        with patch("subprocess.run", side_effect=run):
            probe, message = probe_github_repo_detail("github.com", "acme/widget--sdd")
            preflight = GitHubWorkspacePlugin().ws_preflight_sdd_sidecar(
                str(primary), str(primary), {}
            )
            with pytest.raises(RuntimeError, match="archived and read-only"):
                GitHubWorkspacePlugin().ws_create_sdd_remote(
                    str(primary),
                    str(primary),
                    {"create": False},
                )

        assert probe == "unavailable"
        assert message is not None
        assert "sase sdd init" in message
        assert preflight is not None
        assert preflight.status == "unavailable"
        assert preflight.message == message
        view_calls = [cmd for cmd in calls if cmd[:3] == ["gh", "repo", "view"]]
        assert view_calls
        assert all("name,isArchived" in cmd for cmd in view_calls)
        assert not any(cmd[:3] == ["gh", "label", "create"] for cmd in calls)

    def test_guarded_materialization_refuses_creation_without_authorization(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr="repository not found")
            raise AssertionError(f"authorization denial must not run: {cmd}")

        with patch("subprocess.run", side_effect=run):
            with pytest.raises(RuntimeError, match="was not authorized"):
                GitHubWorkspacePlugin().ws_materialize_sdd_store(
                    str(primary),
                    str(primary),
                    {"create": True, "sdd_creation_authorized": False},
                )

        assert not any(cmd[:3] == ["gh", "repo", "create"] for cmd in calls)
        assert not any(cmd[:3] == ["gh", "label", "create"] for cmd in calls)
        assert not any(cmd[:2] == ["git", "clone"] for cmd in calls)
        assert not (primary / ".sase").exists()

    def test_sidecar_sdd_candidates_default_to_project_specific_repo(self) -> None:
        assert sidecar_sdd_candidates("acme", "widget") == [
            ("acme", "widget--sdd"),
        ]

    @pytest.mark.parametrize("suffix", ["plans", "research"])
    def test_sidecar_sdd_candidates_support_split_suffixes(self, suffix: str) -> None:
        with patch(
            "sase_github.config.load_merged_config",
            return_value={"sdd": {"repo": {"name": "ignored-for-split"}}},
        ):
            assert sidecar_sdd_candidates("acme", "widget", suffix=suffix) == [
                ("acme", f"widget--{suffix}")
            ]

    def test_sidecar_sdd_candidates_respect_repo_name_override(self) -> None:
        with patch(
            "sase_github.config.load_merged_config",
            return_value={"sdd": {"repo": {"name": "sdd"}}},
        ):
            assert sidecar_sdd_candidates("acme", "widget") == [
                ("acme", "sdd"),
            ]

    def test_sidecar_sdd_candidates_respect_owner_repo_override(self) -> None:
        with patch(
            "sase_github.config.load_merged_config",
            return_value={"sdd": {"repo": {"name": "other/custom-sdd"}}},
        ):
            assert sidecar_sdd_candidates("acme", "widget") == [
                ("other", "custom-sdd"),
            ]

    def test_found_sidecar_repo_clones_and_returns_positive_record(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        checkout = tmp_path / "widget_2"
        primary.mkdir()
        checkout.mkdir()

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(
                    stdout="https://github.enterprise.test/acme/widget.git\n"
                )
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(stdout="sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            if cmd[:2] == ["git", "clone"]:
                Path(cmd[-1]).mkdir(parents=True)
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with (
            patch(
                "sase_github.config.load_merged_config",
                return_value={"github_hosts": ["github.enterprise.test"]},
            ),
            patch(
                "sase_github.workspace.sdd_repo._sdd_network_timeout",
                return_value=7.0,
            ),
            patch("subprocess.run", side_effect=run) as mock_run,
        ):
            record = GitHubWorkspacePlugin().ws_materialize_sdd_store(
                str(primary),
                str(checkout),
                {},
            )

        assert record == {
            "schema_version": 1,
            "storage": "separate_repo",
            "provider": "github",
            "host": "github.enterprise.test",
            "repo": "acme/widget--sdd",
            "remote_url": "git@github.enterprise.test:acme/widget--sdd.git",
            "discovery": "found",
            "created": False,
        }
        assert (primary / ".sase" / "sdd").is_dir()
        gh_call = next(
            call
            for call in mock_run.call_args_list
            if call[0][0][:3] == ["gh", "repo", "view"]
        )
        assert gh_call[0][0][:4] == ["gh", "repo", "view", "acme/widget--sdd"]
        assert gh_call.kwargs["env"]["GH_HOST"] == "github.enterprise.test"
        assert gh_call.kwargs["timeout"] == 7.0
        clone_call = next(
            call
            for call in mock_run.call_args_list
            if call[0][0][:2] == ["git", "clone"]
        )
        assert clone_call[0][0] == [
            "git",
            "clone",
            "git@github.enterprise.test:acme/widget--sdd.git",
            str(primary / ".sase" / f".sdd.clone-tmp-{os.getpid()}"),
        ]
        assert _sdd_label_create_cmd("acme/widget--sdd") in [
            call[0][0] for call in mock_run.call_args_list
        ]

    def test_missing_project_sidecar_is_created_without_org_fallback(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        viewed: list[str] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                viewed.append(cmd[3])
                if cmd[3] == "acme/widget--sdd":
                    return _completed(returncode=1, stderr="repository not found")
                if cmd[3] == "acme/sdd":
                    raise AssertionError("org-level sdd must be an explicit override")
            if cmd[:3] == ["gh", "repo", "create"]:
                return _completed(stdout="created\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            if cmd[:2] == ["git", "clone"]:
                Path(cmd[-1]).mkdir(parents=True)
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_materialize_sdd_store(
                str(primary),
                str(primary),
                {"create": True, "sdd_creation_authorized": True},
            )

        assert record is not None
        assert record["discovery"] == "found"
        assert record["created"] is True
        assert record["repo"] == "acme/widget--sdd"
        assert record["remote_url"] == "git@github.com:acme/widget--sdd.git"
        assert viewed == ["acme/widget--sdd"]

    def test_sdd_repo_name_override_can_choose_org_sdd_by_name(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        viewed: list[str] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                viewed.append(cmd[3])
                if cmd[3] == "acme/sdd":
                    return _completed(stdout="sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            if cmd[:2] == ["git", "clone"]:
                Path(cmd[-1]).mkdir(parents=True)
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with (
            patch(
                "sase_github.config.load_merged_config",
                return_value={"sdd": {"repo": {"name": "sdd"}}},
            ),
            patch("subprocess.run", side_effect=run),
        ):
            record = GitHubWorkspacePlugin().ws_materialize_sdd_store(
                str(primary),
                str(primary),
                {},
            )

        assert record is not None
        assert record["discovery"] == "found"
        assert record["repo"] == "acme/sdd"
        assert record["remote_url"] == "git@github.com:acme/sdd.git"
        assert viewed == ["acme/sdd"]

    def test_not_found_probe_without_core_authorization_refuses_creation(
        self, tmp_path: Path
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        viewed: list[str] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                viewed.append(cmd[3])
                return _completed(
                    returncode=1,
                    stderr="GraphQL: Could not resolve to a Repository.",
                )
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            with pytest.raises(RuntimeError, match="was not authorized"):
                GitHubWorkspacePlugin().ws_materialize_sdd_store(
                    str(primary),
                    str(primary),
                    {},
                )

        assert viewed == ["acme/widget--sdd"]
        assert not (primary / ".sase" / "sdd").exists()

    def test_create_sdd_remote_verifies_existing_repo(self, tmp_path: Path) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(stdout="sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {"create": False},
            )

        assert record is not None
        assert record["discovery"] == "found"
        assert record["repo"] == "acme/widget--sdd"
        assert record["created"] is False
        assert _sdd_label_create_cmd("acme/widget--sdd") in calls

    def test_create_sdd_remote_creates_project_sdd_even_when_org_sdd_exists(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        viewed: list[str] = []
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                viewed.append(cmd[3])
                if cmd[3] == "acme/widget--sdd":
                    return _completed(returncode=1, stderr="repository not found")
                if cmd[3] == "acme/sdd":
                    return _completed(stdout="sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            if cmd[:3] == ["gh", "repo", "create"]:
                return _completed(stdout="created\n")
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {"create": True, "sdd_creation_authorized": True},
            )

        assert record is not None
        assert record["discovery"] == "found"
        assert record["repo"] == "acme/widget--sdd"
        assert record["created"] is True
        assert viewed == ["acme/widget--sdd"]
        assert _sdd_label_create_cmd("acme/widget--sdd") in calls

    def test_create_sdd_remote_honors_create_false_when_missing(
        self, tmp_path: Path
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        viewed: list[str] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                viewed.append(cmd[3])
                return _completed(returncode=1, stderr="repository not found")
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            with pytest.raises(RuntimeError, match="was not authorized"):
                GitHubWorkspacePlugin().ws_create_sdd_remote(
                    str(primary),
                    str(primary),
                    {"create": False, "sdd_creation_authorized": True},
                )

        assert viewed == ["acme/widget--sdd"]

    def test_create_sdd_remote_creates_missing_public_repo(
        self, tmp_path: Path
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr="repository not found")
            if cmd[:3] == ["gh", "repo", "create"]:
                return _completed(stdout="created\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {"create": True, "sdd_creation_authorized": True},
            )

        assert record is not None
        assert record["discovery"] == "found"
        assert record["repo"] == "acme/widget--sdd"
        assert record["created"] is True
        assert [
            "gh",
            "repo",
            "view",
            "acme/widget--sdd",
            "--json",
            "name,isArchived",
            "-q",
            "[.name, .isArchived] | @tsv",
        ] in calls
        assert [
            "gh",
            "repo",
            "create",
            "acme/widget--sdd",
            "--public",
            "--description",
            "SDD sidecar repository for acme/widget",
        ] in calls
        assert _sdd_label_create_cmd("acme/widget--sdd") in calls
        assert all("--private" not in cmd for cmd in calls)

    @pytest.mark.parametrize("suffix", ["plans", "research"])
    def test_create_sdd_remote_creates_public_split_sidecar(
        self, tmp_path: Path, suffix: str
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr="repository not found")
            if cmd[:3] in (["gh", "repo", "create"], ["gh", "label", "create"]):
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {
                    "create": True,
                    "sdd_creation_authorized": True,
                    "sdd_sidecar_suffix": suffix,
                },
            )

        repo = f"acme/widget--{suffix}"
        assert record is not None
        assert record["repo"] == repo
        assert record["created"] is True
        assert [
            "gh",
            "repo",
            "create",
            repo,
            "--public",
            "--description",
            f"SASE {suffix} sidecar repository for acme/widget",
        ] in calls
        assert _sdd_label_create_cmd(repo) in calls

    def test_create_sdd_remote_creates_private_split_sidecar(
        self, tmp_path: Path
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr="repository not found")
            if cmd[:3] in (["gh", "repo", "create"], ["gh", "label", "create"]):
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {
                    "create": True,
                    "sdd_creation_authorized": True,
                    "sdd_sidecar_suffix": "attachments-private",
                    "sdd_visibility": "private",
                },
            )

        repo = "acme/widget--attachments-private"
        assert record is not None
        assert record["repo"] == repo
        assert record["created"] is True
        assert [
            "gh",
            "repo",
            "create",
            repo,
            "--private",
            "--description",
            "SASE attachments-private sidecar repository for acme/widget",
        ] in calls
        assert _sdd_label_create_cmd(repo) in calls
        assert all("--public" not in cmd for cmd in calls)

    def test_create_sdd_remote_creates_private_exact_sdd_repo(
        self, tmp_path: Path
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr="repository not found")
            if cmd[:3] in (["gh", "repo", "create"], ["gh", "label", "create"]):
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {
                    "create": True,
                    "sdd_creation_authorized": True,
                    "sdd_repo": "other/custom-sdd",
                    "sdd_visibility": "private",
                },
            )

        assert record is not None
        assert record["repo"] == "other/custom-sdd"
        assert record["created"] is True
        create_cmds = [cmd for cmd in calls if cmd[:3] == ["gh", "repo", "create"]]
        assert len(create_cmds) == 1
        assert create_cmds[0][3] == "other/custom-sdd"
        assert "--private" in create_cmds[0]
        assert "--public" not in create_cmds[0]
        assert all("--public" not in cmd for cmd in calls)

    @pytest.mark.parametrize("visibility", ["public", "PRIVATE", " private "])
    def test_create_sdd_remote_public_and_normalized_visibility(
        self, tmp_path: Path, visibility: str
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr="repository not found")
            if cmd[:3] in (["gh", "repo", "create"], ["gh", "label", "create"]):
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        expected_flag = (
            "--private" if visibility.strip().casefold() == "private" else "--public"
        )
        other_flag = "--public" if expected_flag == "--private" else "--private"
        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {
                    "create": True,
                    "sdd_creation_authorized": True,
                    "sdd_visibility": visibility,
                },
            )

        assert record is not None
        create_cmds = [cmd for cmd in calls if cmd[:3] == ["gh", "repo", "create"]]
        assert len(create_cmds) == 1
        assert expected_flag in create_cmds[0]
        assert all(other_flag not in cmd for cmd in calls)

    def test_create_sdd_remote_normalizes_uppercase_private(
        self, tmp_path: Path
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        calls: list[list[str]] = []

        def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr="repository not found")
            if cmd[:3] in (["gh", "repo", "create"], ["gh", "label", "create"]):
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {
                    "create": True,
                    "sdd_creation_authorized": True,
                    "sdd_visibility": "PRIVATE",
                },
            )

        assert record is not None
        create_cmds = [cmd for cmd in calls if cmd[:3] == ["gh", "repo", "create"]]
        assert len(create_cmds) == 1
        assert "--private" in create_cmds[0]
        assert all("--public" not in cmd for cmd in calls)

    @pytest.mark.parametrize("bad_visibility", ["internal", 123, "", None])
    def test_create_sdd_remote_rejects_invalid_visibility_without_subprocess(
        self, tmp_path: Path, bad_visibility: object
    ) -> None:
        from sase_github.workspace.sdd_repo import sdd_sidecar_visibility

        primary = tmp_path / "widget"
        primary.mkdir()
        if bad_visibility in ("", None):
            assert (
                sdd_sidecar_visibility({"sdd_visibility": bad_visibility}) == "public"
            )
            return
        with patch("subprocess.run") as mock_run:
            with pytest.raises(
                RuntimeError, match="unsupported SDD sidecar visibility"
            ):
                GitHubWorkspacePlugin().ws_create_sdd_remote(
                    str(primary),
                    str(primary),
                    {
                        "create": True,
                        "sdd_creation_authorized": True,
                        "sdd_visibility": bad_visibility,
                    },
                )
            mock_run.assert_not_called()
        with patch("subprocess.run") as mock_run:
            with pytest.raises(
                RuntimeError, match="unsupported SDD sidecar visibility"
            ):
                GitHubWorkspacePlugin().ws_preflight_sdd_sidecar(
                    str(primary),
                    str(primary),
                    {"sdd_visibility": bad_visibility},
                )
            mock_run.assert_not_called()

    @pytest.mark.parametrize(
        ("stderr", "expected_status"),
        [
            ("repository not found", "not_found"),
            ("authentication required", "unavailable"),
        ],
    )
    def test_preflight_reports_private_visibility(
        self, tmp_path: Path, stderr: str, expected_status: str
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()

        def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr=stderr)
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            result = GitHubWorkspacePlugin().ws_preflight_sdd_sidecar(
                str(primary),
                str(primary),
                {"sdd_visibility": "private"},
            )

        assert result is not None
        assert result.status == expected_status
        assert result.visibility == "private"

    def test_create_sdd_remote_adopts_repo_when_create_reports_existing(
        self, tmp_path: Path
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        create_seen = False
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal create_seen
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                if create_seen and cmd[3] == "acme/widget--sdd":
                    return _completed(stdout="widget--sdd\n")
                return _completed(returncode=1, stderr="repository not found")
            if cmd[:3] == ["gh", "repo", "create"]:
                create_seen = True
                return _completed(returncode=1, stderr="name already exists")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {"create": True, "sdd_creation_authorized": True},
            )

        assert record is not None
        assert record["repo"] == "acme/widget--sdd"
        assert record["created"] is False
        assert _sdd_label_create_cmd("acme/widget--sdd") in calls

    def test_create_sdd_remote_verifies_exact_sdd_repo_option(
        self, tmp_path: Path
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        viewed: list[str] = []
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                viewed.append(cmd[3])
                assert kwargs["env"]["GH_HOST"] == "github.enterprise.test"
                return _completed(stdout="custom-sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                assert kwargs["env"]["GH_HOST"] == "github.enterprise.test"
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {
                    "create": True,
                    "sdd_repo": "other/custom-sdd",
                    "sdd_host": "github.enterprise.test",
                    "sdd_remote_url": "git@github.enterprise.test:other/custom-sdd.git",
                },
            )

        assert record is not None
        assert record["host"] == "github.enterprise.test"
        assert record["repo"] == "other/custom-sdd"
        assert record["remote_url"] == "git@github.enterprise.test:other/custom-sdd.git"
        assert record["created"] is False
        assert viewed == ["other/custom-sdd"]
        assert _sdd_label_create_cmd("other/custom-sdd") in calls

    def test_create_sdd_remote_repairs_mismatched_repo_remote_pair(
        self, tmp_path: Path
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()
        viewed: list[str] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                viewed.append(cmd[3])
                assert kwargs["env"]["GH_HOST"] == "github.enterprise.test"
                return _completed(stdout="custom-sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {
                    "create": True,
                    "sdd_repo": "other/custom-sdd",
                    "sdd_host": "github.enterprise.test",
                    "sdd_remote_url": "https://github.com/acme/widget--sdd.git",
                },
            )

        assert record is not None
        assert record["repo"] == "other/custom-sdd"
        assert record["remote_url"] == (
            "git@github.enterprise.test:other/custom-sdd.git"
        )
        assert viewed == ["other/custom-sdd"]

    def test_transport_probe_failure_does_not_cache_negative_record(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(
                    returncode=1, stderr="lookup api.github.com: no such host"
                )
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            with pytest.raises(RuntimeError, match="could not reach github.com"):
                GitHubWorkspacePlugin().ws_materialize_sdd_store(
                    str(primary),
                    str(primary),
                    {},
                )

        assert not (primary / ".sase" / "sdd").exists()

    @pytest.mark.parametrize(
        ("stderr", "expected"),
        [
            ("authentication required; run gh auth login", "gh auth login"),
            ("lookup api.github.com: no such host", "could not reach github.com"),
            (
                "HTTP 403: Resource not accessible by personal access token "
                "(https://api.github.com/repos/acme/widget--sdd)",
                "could not verify GitHub repository",
            ),
        ],
    )
    def test_create_sdd_remote_raises_actionable_probe_errors(
        self,
        tmp_path: Path,
        stderr: str,
        expected: str,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(returncode=1, stderr=stderr)
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            with pytest.raises(RuntimeError, match=expected):
                GitHubWorkspacePlugin().ws_create_sdd_remote(
                    str(primary),
                    str(primary),
                    {"create": True},
                )

        with patch("subprocess.run", side_effect=run):
            with pytest.raises(RuntimeError, match=expected):
                GitHubWorkspacePlugin().ws_materialize_sdd_store(
                    str(primary),
                    str(primary),
                    {},
                )

    @pytest.mark.parametrize(
        ("label_failure", "expected"),
        [
            ("missing", "gh not found"),
            ("timeout", "could not reach github.com"),
            ("auth", "gh auth login"),
            ("network", "could not reach github.com"),
            ("permission", "label-management permissions"),
            ("forbidden_pat", "label-management permissions"),
        ],
    )
    def test_create_sdd_remote_warns_on_label_failures(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        label_failure: str,
        expected: str,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(stdout="widget--sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                if label_failure == "missing":
                    raise FileNotFoundError("gh")
                if label_failure == "timeout":
                    raise subprocess.TimeoutExpired(cmd, 7)
                if label_failure == "auth":
                    return _completed(
                        returncode=1,
                        stderr="authentication required; run gh auth login",
                    )
                if label_failure == "network":
                    return _completed(
                        returncode=1,
                        stderr="lookup api.github.com: no such host",
                    )
                if label_failure == "forbidden_pat":
                    return _completed(
                        returncode=1,
                        stderr=(
                            "HTTP 403: Resource not accessible by personal "
                            "access token (https://api.github.com/repos/"
                            "acme/widget--sdd/labels)"
                        ),
                    )
                return _completed(
                    returncode=1,
                    stderr="Resource not accessible by integration",
                )
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_create_sdd_remote(
                str(primary),
                str(primary),
                {"create": True},
            )

        assert record is not None
        assert record["repo"] == "acme/widget--sdd"
        assert record["discovery"] == "found"
        err = capsys.readouterr().err
        assert "warning:" in err
        assert expected in err
        if label_failure == "forbidden_pat":
            assert "gh auth login" not in err

    def test_create_sdd_remote_raises_when_gh_is_missing(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                raise FileNotFoundError("gh")
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            with pytest.raises(RuntimeError, match="gh not found"):
                GitHubWorkspacePlugin().ws_create_sdd_remote(
                    str(primary),
                    str(primary),
                    {"create": True},
                )

        with patch("subprocess.run", side_effect=run):
            with pytest.raises(RuntimeError, match="gh not found"):
                GitHubWorkspacePlugin().ws_materialize_sdd_store(
                    str(primary),
                    str(primary),
                    {},
                )

    def test_existing_local_sdd_content_is_not_clobbered(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        primary = tmp_path / "widget"
        sdd_dir = primary / ".sase" / "sdd"
        sdd_dir.mkdir(parents=True)
        (sdd_dir / "README.md").write_text("local", encoding="utf-8")

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(stdout="widget--sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            if cmd[:2] == ["git", "clone"]:
                raise AssertionError("local SDD content must not be clobbered")
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_materialize_sdd_store(
                str(primary),
                str(primary),
                {},
            )

        assert record is not None
        assert record["discovery"] == "found"
        assert (sdd_dir / "README.md").read_text(encoding="utf-8") == "local"
        assert capsys.readouterr().err == ""

    def test_existing_matching_sdd_remote_is_adopted(self, tmp_path: Path) -> None:
        primary = tmp_path / "widget"
        sdd_dir = primary / ".sase" / "sdd"
        (sdd_dir / ".git").mkdir(parents=True)

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                cwd = Path(str(kwargs["cwd"]))
                if cwd == primary:
                    return _completed(stdout="https://github.com/acme/widget.git\n")
                if cwd == sdd_dir:
                    return _completed(stdout="git@github.com:acme/widget--sdd.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                if cmd[3] == "acme/widget--sdd":
                    return _completed(stdout="widget--sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            if cmd[:2] == ["git", "clone"]:
                raise AssertionError("matching SDD remote should be adopted")
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("subprocess.run", side_effect=run):
            record = GitHubWorkspacePlugin().ws_materialize_sdd_store(
                str(primary),
                str(primary),
                {},
            )

        assert record is not None
        assert record["discovery"] == "found"
        assert record["remote_url"] == "git@github.com:acme/widget--sdd.git"

    def test_sdd_repo_name_override_can_choose_owner_and_name(
        self,
        tmp_path: Path,
    ) -> None:
        primary = tmp_path / "widget"
        primary.mkdir()

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "config", "--get", "remote.origin.url"]:
                return _completed(stdout="https://github.com/acme/widget.git\n")
            if cmd[:3] == ["gh", "repo", "view"]:
                return _completed(stdout="custom-sdd\n")
            if cmd[:3] == ["gh", "label", "create"]:
                return _completed()
            if cmd[:2] == ["git", "clone"]:
                Path(cmd[-1]).mkdir(parents=True)
                return _completed()
            raise AssertionError(f"unexpected command: {cmd}")

        with (
            patch(
                "sase_github.config.load_merged_config",
                return_value={"sdd": {"repo": {"name": "other/custom-sdd"}}},
            ),
            patch("subprocess.run", side_effect=run) as mock_run,
        ):
            record = GitHubWorkspacePlugin().ws_materialize_sdd_store(
                str(primary),
                str(primary),
                {},
            )

        assert record is not None
        assert record["repo"] == "other/custom-sdd"
        calls = [call[0][0] for call in mock_run.call_args_list]
        assert any(
            call[:4] == ["gh", "repo", "view", "other/custom-sdd"] for call in calls
        )
        assert any(
            call[:3] == ["git", "clone", "git@github.com:other/custom-sdd.git"]
            for call in calls
        )


class TestResolveGhRef:
    def test_repo_path_refuses_nonexistent_repository_without_creating_project(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            path_patch, env_patch = _home_patches(home)
            clone_failure = subprocess.CalledProcessError(
                128,
                ["git", "clone"],
                stderr="repository not found",
            )
            with (
                path_patch,
                env_patch,
                patch(
                    "sase_github.workspace.remotes.subprocess.run",
                    side_effect=[clone_failure, clone_failure],
                ),
                pytest.raises(RuntimeError, match="git clone failed for acme/missing"),
            ):
                resolve_gh_ref("acme/missing")

            project_dir = home / ".sase" / "projects" / "gh_acme__missing"
            assert not project_dir.exists()

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_repo_path_creates_canonical_project_and_name(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            primary = _github_workspace(home, "alice", "myrepo")
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                result = resolve_gh_ref("alice/myrepo")

            project_file = (
                home
                / ".sase"
                / "projects"
                / "gh_alice__myrepo"
                / "gh_alice__myrepo.sase"
            )
            content = project_file.read_text(encoding="utf-8")
            assert result.project_name == "gh_alice__myrepo"
            assert result.project_file == str(project_file)
            assert result.primary_workspace_dir == primary
            assert result.checkout_target == "origin/main"
            assert result.canonical_ref == "gh_alice__myrepo"
            assert f"WORKSPACE_DIR: {primary}\n" in content
            assert "PROJECT_NAME: myrepo\n" in content
            assert "PROJECT_ALIASES" not in content

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_duplicate_repo_basename_gets_distinct_name(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            _github_workspace(home, "foo-org", "foo")
            _github_workspace(home, "bar-org", "foo")
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                first = resolve_gh_ref("foo-org/foo")
                second = resolve_gh_ref("bar-org/foo")

            first_file = Path(first.project_file)
            second_file = Path(second.project_file)
            assert first.project_name == "gh_foo-org__foo"
            assert second.project_name == "gh_bar-org__foo"
            assert "PROJECT_NAME: foo\n" in first_file.read_text(encoding="utf-8")
            assert "PROJECT_NAME: foo_1\n" in second_file.read_text(encoding="utf-8")

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_repo_path_reuses_legacy_basename_project(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            primary = _github_workspace(home, "alice", "myrepo")
            project_file = _write_project(
                home,
                "myrepo",
                f"WORKSPACE_DIR: {primary}\nNAME: legacy\n",
            )
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                result = resolve_gh_ref("alice/myrepo")

            content = project_file.read_text(encoding="utf-8")
            assert result.project_name == "myrepo"
            assert result.project_file == str(project_file)
            assert "PROJECT_ALIASES" not in content

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_repo_path_reuses_existing_auto_aliased_project_without_migration(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            primary = _github_workspace(home, "alice", "myrepo")
            project_file = _write_project(
                home,
                "gh_alice__myrepo",
                f"WORKSPACE_DIR: {primary}\nPROJECT_ALIASES: myrepo\nNAME: legacy\n",
            )
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                result = resolve_gh_ref("alice/myrepo")

            content = project_file.read_text(encoding="utf-8")
            assert result.project_name == "gh_alice__myrepo"
            assert result.project_file == str(project_file)
            assert "PROJECT_ALIASES: myrepo\n" in content
            assert "PROJECT_NAME" not in content

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_repo_path_duplicate_basename_no_longer_conflicts(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            primary = _github_workspace(home, "alice", "foo")
            _write_project(
                home,
                "foo",
                "WORKSPACE_DIR: /some/other/path/\nNAME: other\n",
            )
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                result = resolve_gh_ref("alice/foo")

            content = Path(result.project_file).read_text(encoding="utf-8")
            assert result.project_name == "gh_alice__foo"
            assert result.primary_workspace_dir == primary
            assert "PROJECT_NAME: foo_1\n" in content
            assert "PROJECT_ALIASES" not in content

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_repo_path_suffixes_occupied_canonical_project_name(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            _github_workspace(home, "alice", "foo")
            _write_project(
                home,
                "gh_alice__foo",
                "WORKSPACE_DIR: /some/other/path/\nNAME: other\n",
            )
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                result = resolve_gh_ref("alice/foo")

            assert result.project_name == "gh_alice__foo-2"
            assert "PROJECT_NAME: foo\n" in Path(result.project_file).read_text(
                encoding="utf-8"
            )

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_repo_path_suffixes_case_variant_canonical_project_name(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            _github_workspace(home, "alice", "foo")
            _write_project(
                home,
                "GH_ALICE__FOO",
                "WORKSPACE_DIR: /some/other/path/\nNAME: other\n",
            )
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                result = resolve_gh_ref("alice/foo")

            assert result.project_name == "gh_alice__foo-2"

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_alias_resolves_to_canonical_ref_after_repo_path_first_use(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            _github_workspace(home, "alice", "myrepo")
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                first = resolve_gh_ref("alice/myrepo")
                alias = resolve_gh_ref("myrepo")

            assert alias.project_name == first.project_name
            assert alias.project_file == first.project_file
            assert alias.primary_workspace_dir == first.primary_workspace_dir
            assert alias.canonical_ref == first.project_name

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_project_name_shorthand_resolves_canonical_project(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            _github_workspace(home, "foo-org", "foo")
            _github_workspace(home, "bar-org", "foo")
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                resolve_gh_ref("foo-org/foo")
                canonical = resolve_gh_ref("bar-org/foo")
                alias = resolve_gh_ref("foo_1")

            assert alias.project_name == canonical.project_name
            assert alias.project_file == canonical.project_file
            assert alias.primary_workspace_dir == canonical.primary_workspace_dir
            assert alias.canonical_ref == canonical.project_name

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_project_shorthand(self, mock_branch: MagicMock) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                proj_dir = os.path.join(d, ".sase", "projects", "myproj")
                os.makedirs(proj_dir)
                spec = os.path.join(proj_dir, "myproj.sase")
                with open(spec, "w") as f:
                    f.write("WORKSPACE_DIR: /work/myproj/\nNAME: cl\n")

                result = resolve_gh_ref("myproj")
                assert result.project_name == "myproj"
                assert result.primary_workspace_dir == "/work/myproj/"
                assert result.checkout_target == "origin/main"
                assert result.canonical_ref is None

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_project_shorthand_legacy_gp_fallback(self, mock_branch: MagicMock) -> None:
        """Legacy ``.gp`` project spec is still resolvable when no ``.sase`` exists."""
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            path_patch, env_patch = _home_patches(home)
            with path_patch, env_patch:
                proj_dir = os.path.join(d, ".sase", "projects", "myproj")
                os.makedirs(proj_dir)
                gp = os.path.join(proj_dir, "myproj.gp")
                with open(gp, "w") as f:
                    f.write("WORKSPACE_DIR: /work/myproj/\nNAME: cl\n")

                result = resolve_gh_ref("myproj")
                assert result.project_name == "myproj"
                assert result.primary_workspace_dir == "/work/myproj/"
                assert result.checkout_target == "origin/main"
                assert result.canonical_ref is None

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    @patch("sase_github.workspace.refs.find_all_patches")
    def test_patch_name(
        self,
        mock_find: MagicMock,
        mock_branch: MagicMock,
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            spec = os.path.join(d, "proj.sase")
            with open(spec, "w") as f:
                f.write("WORKSPACE_DIR: /work/proj/\nNAME: my-feature\n")

            cs = MagicMock()
            cs.name = "my-feature"
            cs.file_path = spec
            cs.project_basename = "proj"
            mock_find.return_value = [cs]

            # Need to fail mode 2 (project shorthand) first
            with patch(
                "sase_github.workspace.projects.Path.home",
                return_value=Path("/nonexistent"),
            ):
                result = resolve_gh_ref("my-feature")
                assert result.checkout_target == "origin/my-feature"
                assert result.project_name == "proj"
                assert result.canonical_ref is None

    @patch("sase_github.workspace.refs.find_all_patches")
    def test_patch_no_workspace_dir(self, mock_find: MagicMock) -> None:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".sase", delete=False) as f:
            f.write("NAME: my-feature\n")
            f.flush()

            cs = MagicMock()
            cs.name = "my-feature"
            cs.file_path = f.name
            cs.project_basename = "proj"
            mock_find.return_value = [cs]

            with patch(
                "sase_github.workspace.projects.Path.home",
                return_value=Path("/nonexistent"),
            ):
                with pytest.raises(ValueError, match="WORKSPACE_DIR is not set"):
                    resolve_gh_ref("my-feature")
            os.unlink(f.name)

    @patch("sase_github.workspace.refs.find_all_patches", return_value=[])
    def test_not_found(self, mock_find: MagicMock) -> None:
        with patch(
            "sase_github.workspace.projects.Path.home",
            return_value=Path("/nonexistent"),
        ):
            with pytest.raises(ValueError, match="Cannot resolve"):
                resolve_gh_ref("unknown-thing")

    def test_invalid_repo_path(self) -> None:
        with pytest.raises(ValueError, match="expected 'user/project'"):
            resolve_gh_ref("a/b/c")

    @patch("sase_github.workspace.refs.clone_gh_repo")
    def test_repo_path_rejects_unsafe_components(self, mock_clone: MagicMock) -> None:
        for gh_ref in ("../widget", "acme/..", "acme/re po", "acme/$(id)"):
            with pytest.raises(ValueError, match="expected 'user/project'"):
                resolve_gh_ref(gh_ref)
        mock_clone.assert_not_called()

    @patch("sase_github.workspace.refs.get_default_branch", return_value="origin/main")
    def test_host_qualified_ref_uses_enterprise_layout(
        self, mock_branch: MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            workspace = (
                home / "projects" / "github" / "ghe.example.test" / "acme" / "widget"
            )
            workspace.mkdir(parents=True)
            path_patch, env_patch = _home_patches(home)
            with (
                path_patch,
                env_patch,
                patch(
                    "sase_github.config.get_github_hosts",
                    return_value=["github.com", "ghe.example.test"],
                ),
            ):
                result = resolve_gh_ref("ghe.example.test/acme/widget")

            assert result.primary_workspace_dir == str(workspace) + "/"
            assert result.project_name == "gh_acme__widget"


class TestPeekGhRef:
    def test_repo_path_existing_workspace_resolves_without_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            primary = _github_workspace(home, "alice", "myrepo")
            path_patch, env_patch = _home_patches(home)
            with (
                path_patch,
                env_patch,
                patch(
                    "subprocess.run",
                    side_effect=AssertionError("peek must not spawn subprocesses"),
                ),
            ):
                result = GitHubWorkspacePlugin().ws_peek_ref("alice/myrepo", "gh")

        assert result is not None
        assert result.project_name == "gh_alice__myrepo"
        assert result.primary_workspace_dir == primary
        assert result.checkout_target == "origin/main"
        assert result.canonical_ref == "gh_alice__myrepo"

    def test_repo_path_missing_workspace_returns_none_without_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            path_patch, env_patch = _home_patches(home)
            with (
                path_patch,
                env_patch,
                patch(
                    "subprocess.run",
                    side_effect=AssertionError("peek must not spawn subprocesses"),
                ),
            ):
                result = peek_gh_ref("alice/myrepo")

        assert result is None

    def test_project_shorthand_resolves_without_default_branch_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            path_patch, env_patch = _home_patches(home)
            with (
                path_patch,
                env_patch,
                patch(
                    "subprocess.run",
                    side_effect=AssertionError("peek must not spawn subprocesses"),
                ),
            ):
                proj_dir = home / ".sase" / "projects" / "myproj"
                proj_dir.mkdir(parents=True)
                spec = proj_dir / "myproj.sase"
                spec.write_text("WORKSPACE_DIR: /work/myproj/\nNAME: cl\n")

                result = peek_gh_ref("myproj")

        assert result is not None
        assert result.project_name == "myproj"
        assert result.primary_workspace_dir == "/work/myproj/"
        assert result.checkout_target == "origin/main"

    def test_does_not_claim_other_workflow_types(self) -> None:
        assert GitHubWorkspacePlugin().ws_peek_ref("alice/myrepo", "git") is None

    @patch("sase_github.workspace.refs.clone_gh_repo")
    def test_peek_repo_path_rejects_unsafe_components(
        self, mock_clone: MagicMock
    ) -> None:
        for gh_ref in ("../widget", "acme/..", "acme/re po", "acme/$(id)"):
            assert peek_gh_ref(gh_ref) is None
        mock_clone.assert_not_called()


class TestWsResolveRef:
    def test_passes_canonical_ref_through(self) -> None:
        resolved = ResolvedRef(
            project_file="/tmp/gh_alice__myrepo.sase",
            project_name="gh_alice__myrepo",
            primary_workspace_dir="/tmp/myrepo/",
            checkout_target="origin/main",
            canonical_ref="gh_alice__myrepo",
        )

        with patch(
            "sase_github.workspace_plugin.resolve_gh_ref", return_value=resolved
        ):
            result = GitHubWorkspacePlugin().ws_resolve_ref("alice/myrepo", "gh")

        assert result is not None
        assert result.project_name == "gh_alice__myrepo"
        assert result.canonical_ref == "gh_alice__myrepo"


class TestGhSetup:
    def test_preallocated_workspace_reconciles_origin_before_provider_assertion(
        self, tmp_path: Path
    ) -> None:
        from sase_github.scripts import gh_setup

        workspace_dir = str(tmp_path / "prealloc")
        Path(workspace_dir).mkdir()
        resolved = ResolvedRef(
            project_file="/tmp/gh_acme__widget.sase",
            project_name="gh_acme__widget",
            primary_workspace_dir="/work/widget/",
            checkout_target="origin/main",
            canonical_ref="gh_acme__widget",
        )
        order: list[str] = []

        def reconcile(*_args: object, **_kwargs: object) -> None:
            order.append("reconcile")

        def assert_provider(*_args: object, **_kwargs: object) -> None:
            order.append("provider")

        with (
            patch("sase_github.scripts.gh_setup.resolve_ref", return_value=resolved),
            patch.dict(
                os.environ,
                {
                    "SASE_GH_PRE_ALLOCATED": "1",
                    "SASE_GH_WORKSPACE_NUM": "13",
                    "SASE_GH_WORKSPACE_DIR": workspace_dir,
                },
            ),
            patch("sase_github.scripts.gh_setup.materialize_sdd_store"),
            patch(
                "sase_github.scripts.gh_setup.reconcile_managed_checkout_origin",
                side_effect=reconcile,
            ) as mock_reconcile,
            patch(
                "sase_github.scripts.gh_setup._assert_github_vcs_provider",
                side_effect=assert_provider,
            ),
            patch("sase_github.scripts.gh_setup.ensure_workspace_not_occupied"),
        ):
            gh_setup.main(gh_ref="acme/widget", n=None, release=True)

        assert order[:2] == ["reconcile", "provider"]
        mock_reconcile.assert_called_once_with(
            workspace_dir,
            primary_workspace_dir="/work/widget/",
            assume_managed_checkout=True,
        )

    def test_materializes_sdd_store_after_atomic_claim(self) -> None:
        from sase_github.scripts import gh_setup

        resolved = ResolvedRef(
            project_file="/tmp/gh_acme__widget.sase",
            project_name="gh_acme__widget",
            primary_workspace_dir="/work/widget/",
            checkout_target="origin/main",
            canonical_ref="gh_acme__widget",
        )
        order: list[str] = []

        def claim_next(*_args: object, **_kwargs: object) -> int:
            order.append("claim")
            return 7

        def materialize(*_args: object, **_kwargs: object) -> None:
            order.append("materialize")

        with (
            patch("sase_github.scripts.gh_setup.resolve_ref", return_value=resolved),
            patch.dict(os.environ, {"SASE_GH_PRE_ALLOCATED": "0"}),
            patch(
                "sase_github.scripts.gh_setup.ensure_workspace_checkout",
                return_value="/work/widget_7/",
            ),
            patch(
                "sase_github.scripts.gh_setup.claim_next_axe_workspace",
                side_effect=claim_next,
            ),
            patch(
                "sase_github.scripts.gh_setup.materialize_sdd_store",
                side_effect=materialize,
            ) as materialize_mock,
            patch("sase_github.scripts.gh_setup._assert_github_vcs_provider"),
        ):
            gh_setup.main(gh_ref="acme/widget", n=None, release=False)

        materialize_mock.assert_called_once_with("/work/widget_7/", 7)
        assert order == ["claim", "materialize"]

    def test_materialization_failure_releases_claimed_slot(self) -> None:
        from sase_github.scripts import gh_setup

        resolved = ResolvedRef(
            project_file="/tmp/gh_acme__widget.sase",
            project_name="gh_acme__widget",
            primary_workspace_dir="/work/widget/",
            checkout_target="origin/main",
            canonical_ref="gh_acme__widget",
        )

        with (
            patch("sase_github.scripts.gh_setup.resolve_ref", return_value=resolved),
            patch.dict(os.environ, {"SASE_GH_PRE_ALLOCATED": "0"}),
            patch(
                "sase_github.scripts.gh_setup.ensure_workspace_checkout",
                return_value="/work/widget_7/",
            ),
            patch(
                "sase_github.scripts.gh_setup.claim_next_axe_workspace",
                return_value=7,
            ) as claim,
            patch("sase_github.scripts.gh_setup.release_workspace") as release,
            patch(
                "sase_github.scripts.gh_setup.materialize_sdd_store",
                side_effect=RuntimeError("sidecar setup failed"),
            ),
            pytest.raises(RuntimeError, match="sidecar setup failed"),
        ):
            gh_setup.main(gh_ref="acme/widget", n=None, release=False)

        claim.assert_called_once()
        release.assert_called_once_with(
            "/tmp/gh_acme__widget.sase",
            7,
            "gh-acme/widget",
            None,
            caller_tag="gh-setup",
        )

    def test_non_github_workspace_provider_releases_claimed_slot(self) -> None:
        from sase_github.scripts import gh_setup

        resolved = ResolvedRef(
            project_file="/tmp/gh_acme__widget.sase",
            project_name="gh_acme__widget",
            primary_workspace_dir="/work/widget/",
            checkout_target="origin/main",
            canonical_ref="gh_acme__widget",
        )

        with (
            patch("sase_github.scripts.gh_setup.resolve_ref", return_value=resolved),
            patch.dict(os.environ, {"SASE_GH_PRE_ALLOCATED": "0"}),
            patch(
                "sase_github.scripts.gh_setup.ensure_workspace_checkout",
                return_value="/work/widget_7/",
            ),
            patch(
                "sase_github.scripts.gh_setup.claim_next_axe_workspace",
                return_value=7,
            ),
            patch(
                "sase_github.scripts.gh_setup.materialize_sdd_store",
                return_value=None,
            ),
            patch(
                "sase_github.scripts.gh_setup._detect_vcs_provider_name",
                return_value="bare_git",
            ),
            patch(
                "sase_github.scripts.gh_setup._origin_url",
                side_effect=lambda path: {
                    "/work/widget_7/": "/work/widget/",
                    "/work/widget/": "git@github.com:acme/widget.git",
                }[path],
            ),
            patch("sase_github.scripts.gh_setup.release_workspace") as release,
            pytest.raises(RuntimeError) as exc_info,
        ):
            gh_setup.main(gh_ref="acme/widget", n=None, release=False)

        message = str(exc_info.value)
        assert "VCS provider resolved to 'bare_git'" in message
        assert "workspace origin: /work/widget/" in message
        assert "expected GitHub origin: git@github.com:acme/widget.git" in message
        release.assert_called_once_with(
            "/tmp/gh_acme__widget.sase",
            7,
            "gh-acme/widget",
            None,
            caller_tag="gh-setup",
        )


# ── detect_workflow_type (via plugin) ────────────────────────────────


class TestDetectWorkflowTypeForProject:
    def test_hg_no_git(self) -> None:
        """Returns None when no WORKSPACE_DIR or no .git directory."""
        plugin = GitHubWorkspacePlugin()
        with tempfile.NamedTemporaryFile(mode="w", suffix=".sase", delete=False) as f:
            f.write("NAME: cl\n")
            f.flush()
            assert plugin.ws_detect_workflow_type(project_file=f.name) is None
            os.unlink(f.name)

    @patch("sase_github.workspace_plugin.subprocess.run")
    def test_git_bare_repo_dir_set(self, mock_run: MagicMock) -> None:
        """Returns None when BARE_REPO_DIR is set in project file."""
        plugin = GitHubWorkspacePlugin()
        with tempfile.TemporaryDirectory() as d:
            workspace = os.path.join(d, "repo")
            os.makedirs(os.path.join(workspace, ".git"))
            spec = os.path.join(d, "proj.sase")
            with open(spec, "w") as f:
                f.write(
                    f"WORKSPACE_DIR: {workspace}\n"
                    "BARE_REPO_DIR: /repos/proj.git\n"
                    "NAME: cl\n"
                )
            assert plugin.ws_detect_workflow_type(project_file=spec) is None

    @patch("sase_github.workspace_plugin.subprocess.run")
    def test_git_local_origin_url(self, mock_run: MagicMock) -> None:
        """Returns None when origin remote URL is a local path."""
        mock_run.return_value = MagicMock(
            returncode=0, stdout="/home/user/repos/proj.git\n"
        )
        plugin = GitHubWorkspacePlugin()
        with tempfile.TemporaryDirectory() as d:
            workspace = os.path.join(d, "repo")
            os.makedirs(os.path.join(workspace, ".git"))
            spec = os.path.join(d, "proj.sase")
            with open(spec, "w") as f:
                f.write(f"WORKSPACE_DIR: {workspace}\nNAME: cl\n")
            assert plugin.ws_detect_workflow_type(project_file=spec) is None

    @patch("sase_github.workspace_plugin.subprocess.run")
    def test_gh_github_origin_url(self, mock_run: MagicMock) -> None:
        """Returns 'gh' when origin remote URL is a GitHub URL."""
        mock_run.return_value = MagicMock(
            returncode=0, stdout="https://github.com/user/repo.git\n"
        )
        plugin = GitHubWorkspacePlugin()
        with tempfile.TemporaryDirectory() as d:
            workspace = os.path.join(d, "repo")
            os.makedirs(os.path.join(workspace, ".git"))
            spec = os.path.join(d, "proj.sase")
            with open(spec, "w") as f:
                f.write(f"WORKSPACE_DIR: {workspace}\nNAME: cl\n")
            assert plugin.ws_detect_workflow_type(project_file=spec) == "gh"

    @patch("sase_github.config.get_github_hosts", return_value=["github.com"])
    @patch("sase_github.workspace_plugin.subprocess.run")
    def test_github_origin_with_ssh_port_returns_gh(
        self, mock_run: MagicMock, _mock_hosts: MagicMock
    ) -> None:
        """Ports in ssh:// remotes still match a configured GitHub host."""
        mock_run.return_value = MagicMock(
            returncode=0, stdout="ssh://git@github.com:22/user/repo.git\n"
        )
        plugin = GitHubWorkspacePlugin()
        with tempfile.TemporaryDirectory() as d:
            workspace = os.path.join(d, "repo")
            os.makedirs(os.path.join(workspace, ".git"))
            spec = os.path.join(d, "proj.sase")
            with open(spec, "w") as f:
                f.write(f"WORKSPACE_DIR: {workspace}\nNAME: cl\n")
            assert plugin.ws_detect_workflow_type(project_file=spec) == "gh"

    @patch("sase_github.config.get_github_hosts", return_value=["github.com"])
    @patch("sase_github.workspace_plugin.subprocess.run")
    def test_non_github_https_origin_returns_none(
        self, mock_run: MagicMock, _mock_hosts: MagicMock
    ) -> None:
        """Returns None when the origin host is not a GitHub host."""
        mock_run.return_value = MagicMock(
            returncode=0, stdout="https://gitlab.com/user/repo.git\n"
        )
        plugin = GitHubWorkspacePlugin()
        with tempfile.TemporaryDirectory() as d:
            workspace = os.path.join(d, "repo")
            os.makedirs(os.path.join(workspace, ".git"))
            spec = os.path.join(d, "proj.sase")
            with open(spec, "w") as f:
                f.write(f"WORKSPACE_DIR: {workspace}\nNAME: cl\n")
            assert plugin.ws_detect_workflow_type(project_file=spec) is None

    @patch("sase_github.config.get_github_hosts", return_value=["github.com"])
    @patch("sase_github.workspace_plugin.subprocess.run")
    def test_non_github_ssh_origin_returns_none(
        self, mock_run: MagicMock, _mock_hosts: MagicMock
    ) -> None:
        """Returns None for scp-style origins on non-GitHub hosts."""
        mock_run.return_value = MagicMock(
            returncode=0, stdout="git@gitlab.com:user/repo.git\n"
        )
        plugin = GitHubWorkspacePlugin()
        with tempfile.TemporaryDirectory() as d:
            workspace = os.path.join(d, "repo")
            os.makedirs(os.path.join(workspace, ".git"))
            spec = os.path.join(d, "proj.sase")
            with open(spec, "w") as f:
                f.write(f"WORKSPACE_DIR: {workspace}\nNAME: cl\n")
            assert plugin.ws_detect_workflow_type(project_file=spec) is None

    @patch(
        "sase_github.config.get_github_hosts",
        return_value=["github.enterprise.test", "github.com"],
    )
    @patch("sase_github.workspace_plugin.subprocess.run")
    def test_configured_enterprise_origin_returns_gh(
        self, mock_run: MagicMock, _mock_hosts: MagicMock
    ) -> None:
        """Returns 'gh' when the origin host is a configured GitHub host."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="https://github.enterprise.test/user/repo.git\n",
        )
        plugin = GitHubWorkspacePlugin()
        with tempfile.TemporaryDirectory() as d:
            workspace = os.path.join(d, "repo")
            os.makedirs(os.path.join(workspace, ".git"))
            spec = os.path.join(d, "proj.sase")
            with open(spec, "w") as f:
                f.write(f"WORKSPACE_DIR: {workspace}\nNAME: cl\n")
            assert plugin.ws_detect_workflow_type(project_file=spec) == "gh"


class TestPrUrlParsing:
    def test_extract_change_identifier_accepts_enterprise_pr_url(self) -> None:
        plugin = GitHubWorkspacePlugin()

        assert plugin.ws_extract_change_identifier(
            "https://github.enterprise.test/user/repo/pull/42"
        ) == ("42", "git")

    def test_extract_pr_number_accepts_enterprise_pr_url(self) -> None:
        assert (
            _extract_pr_number("https://github.enterprise.test/user/repo/pull/42")
            == "42"
        )

    def test_supports_reviewer_comments_accepts_enterprise_url(self) -> None:
        plugin = GitHubWorkspacePlugin()

        assert (
            plugin.ws_supports_reviewer_comments(
                "https://github.enterprise.test/user/repo/pull/42"
            )
            is False
        )
