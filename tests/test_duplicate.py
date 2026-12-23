import subprocess

import pytest

from lie.duplicate import duplicate_repository


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


@pytest.fixture
def source(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "main.py").write_text("print('committed')\n")
    git(repo, "add", "main.py")
    git(repo, "commit", "-m", "Initial fixture")
    return repo


def test_duplicate_copies_same_commit_into_independent_repositories(source):
    (source / "main.py").write_text("print('uncommitted')\n")
    (source / ".env").write_text("PRIVATE=test")
    expected = git(source, "rev-parse", "HEAD")
    first = source.parent / "antigravity"
    second = source.parent / "opencode"
    result = duplicate_repository(source, first, "antigravity")
    duplicate_repository(source, second, "opencode")
    assert result.base_commit == expected
    assert result.source_has_local_changes
    assert git(first, "branch", "--show-current") == "agent/antigravity"
    assert git(second, "branch", "--show-current") == "agent/opencode"
    assert git(first, "remote") == ""
    assert not (first / ".env").exists()
    assert (first / ".git").is_dir()
    assert not (first / ".git/objects/info/alternates").exists()
    assert (first / "main.py").read_text() == "print('committed')\n"
    (first / "main.py").write_text("print('agent edit')\n")
    assert (second / "main.py").read_text() == "print('committed')\n"
    assert (source / "main.py").read_text() == "print('uncommitted')\n"
    assert git(source, "branch", "--show-current") == "main"


def test_duplicate_rejects_nested_existing_or_invalid_destination(source):
    with pytest.raises(ValueError, match="outside"):
        duplicate_repository(source, source / "agent", "review")
    existing = source.parent / "existing"
    existing.mkdir()
    (existing / "unrelated").touch()
    with pytest.raises(ValueError, match="exists"):
        duplicate_repository(source, existing, "review")
    assert (existing / "unrelated").is_file()
    with pytest.raises(ValueError, match="Agent name"):
        duplicate_repository(source, source.parent / "invalid", "../invalid")


def test_duplicate_can_include_tracked_work_with_explicit_option(source):
    (source / "main.py").write_text("print('working')\n")
    git(source, "add", "main.py")
    (source / ".env").write_text("PRIVATE=local")
    copy = source.parent / "working"
    result = duplicate_repository(source, copy, "working", include_tracked_changes=True)
    assert result.tracked_changes_copied
    assert (copy / "main.py").read_text() == "print('working')\n"
    assert not (copy / ".env").exists()
    assert git(copy, "rev-parse", "HEAD") == result.base_commit
    assert git(source, "status", "--porcelain").splitlines()[0] == "M  main.py"
