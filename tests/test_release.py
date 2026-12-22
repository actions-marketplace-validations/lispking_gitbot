"""发布自动化：版本计算（浮动 tag 过滤/降级拒绝）与更新说明生成。"""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def _repo_with_tags(tmp_path, tags):
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "f.txt").write_text("x")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "feat: init\n\nWhy.\n\nHow.")
    for tag in tags:
        _git(tmp_path, "tag", tag)
    return tmp_path


def _run_script(script, cwd, *args):
    return subprocess.run(
        [sys.executable, str(REPO / "scripts" / script), *args],
        cwd=cwd, capture_output=True, text=True, check=False)


def test_next_version_ignores_floating_major_tags(tmp_path):
    _repo_with_tags(tmp_path, ["v1.2.3", "v1", "v2"])
    out = _run_script("next_version.py", tmp_path, "--bump", "patch")
    assert out.returncode == 0 and out.stdout.strip() == "1.2.4", out.stderr
    out2 = _run_script("next_version.py", tmp_path, "--bump", "major")
    assert out2.stdout.strip() == "2.0.0"


def test_next_version_rejects_invalid_and_downgrade(tmp_path):
    _repo_with_tags(tmp_path, ["v1.2.3", "v1"])
    assert _run_script("next_version.py", tmp_path, "--version", "abc").returncode == 2
    assert _run_script("next_version.py", tmp_path, "--version", "1.2.0").returncode == 3
    ok = _run_script("next_version.py", tmp_path, "--version", "v1.2.4")
    assert ok.returncode == 0 and ok.stdout.strip() == "1.2.4"


def test_next_version_from_no_tags(tmp_path):
    _repo_with_tags(tmp_path, [])
    out = _run_script("next_version.py", tmp_path, "--bump", "minor")
    assert out.stdout.strip() == "0.1.0"


def test_release_notes_prefers_semver_tag_and_groups(tmp_path):
    _repo_with_tags(tmp_path, ["v1", "v1.2.3"])
    (tmp_path / "a.py").write_text("1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "fix: patch a bug\n\nWhy.\n\nHow.")
    out = _run_script("release_notes.py", tmp_path)
    assert out.returncode == 0
    assert "🐛 缺陷修复" in out.stdout and "fix: patch a bug" in out.stdout
    assert "feat: init" not in out.stdout  # since v1.2.3，不含其之前


def test_release_scripts_reject_leading_zero_versions(tmp_path):
    _repo_with_tags(tmp_path, ["v1.2.3", "v01.9.9"])
    out = _run_script("next_version.py", tmp_path, "--bump", "patch")
    assert out.returncode == 0 and out.stdout.strip() == "1.2.4", out.stderr
    for bad in ("01.2.3", "1.02.3", "1.2.03", "v01.2.3"):
        res = _run_script("next_version.py", tmp_path, "--version", bad)
        assert res.returncode == 2, bad
    (tmp_path / "b.py").write_text("2")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "fix: another bug\n\nWhy.\n\nHow.")
    notes = _run_script("release_notes.py", tmp_path)
    assert notes.returncode == 0
    assert "fix: another bug" in notes.stdout and "feat: init" not in notes.stdout


def test_release_scripts_fail_cleanly_outside_git_repo(tmp_path):
    for script, args in (
        ("next_version.py", ["--bump", "patch"]),
        ("release_notes.py", []),
    ):
        out = _run_script(script, tmp_path, *args)
        assert out.returncode == 1, script
        assert "Traceback" not in out.stderr and "失败" in out.stderr, out.stderr


def test_release_notes_rejects_unknown_since_tag(tmp_path):
    _repo_with_tags(tmp_path, ["v1.2.3"])
    out = _run_script("release_notes.py", tmp_path, "--since", "v9.9.9")
    assert out.returncode == 1
    assert "Traceback" not in out.stderr and "v9.9.9" in out.stderr
    bad = _run_script("release_notes.py", tmp_path, "--since=--all")
    assert bad.returncode == 1 and "非法 --since" in bad.stderr
