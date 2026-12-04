"""初始化与路径蓝图测试。"""

from manimind.bootstrap import (
    build_runtime_layout,
    check_external_paths,
    check_reference_archives,
    ensure_workspace,
    sanitize_identifier,
)


def test_sanitize_identifier_normalizes_project_id() -> None:
    assert sanitize_identifier("Demo Project 01") == "demo-project-01"


def test_build_runtime_layout_uses_repo_conventions(tmp_path) -> None:
    layout = build_runtime_layout("Demo Project", root=tmp_path)

    assert layout.project_context_dir == str(
        tmp_path / "runtime" / "projects" / "demo-project"
    )
    assert layout.session_context_root == str(tmp_path / "runtime" / "sessions")
    assert layout.output_dir == str(tmp_path / "outputs" / "demo-project")


def test_check_external_paths_matches_real_repo_layout(tmp_path) -> None:
    (tmp_path / "resources" / "skills" / "html-animation").mkdir(parents=True)
    (tmp_path / "resources" / "skills" / "manim").mkdir(parents=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "src/manimind").mkdir(parents=True)
    (tmp_path / "src/manimind/ingest.py").write_text('',encoding='utf-8')
    (tmp_path / "resources" / "skills" / "manim" / "components.py").write_text("", encoding="utf-8")

    result = check_external_paths(tmp_path)

    assert result == {
        "card_wall_skill": False,
        "card_wall_template": False,
        "html_skill_root": True,
        "manim_skill_file": True,
        "pdf_skill_root": True,
        "docs_root": True,
    }


def test_check_reference_archives_is_optional(tmp_path) -> None:
    (tmp_path / "ClaudeCode").mkdir()
    (tmp_path / "ClaudeCode" / "src.zip").write_text("", encoding="utf-8")
    (tmp_path / "ClaudeCode" / "anthropic-ai-claude-code-2.1.88.tgz").write_text(
        "",
        encoding="utf-8",
    )

    result = check_reference_archives(tmp_path)
    assert result == {
        "claude_code_source_zip": True,
        "claude_code_release_tgz": True,
    }


def test_ensure_workspace_returns_required_and_optional_checks(tmp_path) -> None:
    workspace = ensure_workspace(tmp_path)
    assert "external_paths" in workspace
    assert "reference_archives" in workspace
    assert not (tmp_path / "resources" / "references" / "hyperframes").exists()


def test_doctor_checks_selected_manimgl_backend(monkeypatch) -> None:
    from manimind.bootstrap import check_tools, manim_backend

    monkeypatch.setenv("MANIMIND_MANIM_BACKEND", "manimgl")
    monkeypatch.setattr("manimind.bootstrap.which", lambda name: "manimgl" if name == "manimgl" else None)
    tools = check_tools()
    assert manim_backend() == "manimgl"
    assert tools["manim"] is True and tools["manimgl"] is True
    assert "hyperframes" not in tools


def test_doctor_finds_explicit_codex_executable(monkeypatch, tmp_path) -> None:
    from manimind.bootstrap import check_tools

    executable = tmp_path / 'codex.exe'
    executable.write_bytes(b'fixture')
    monkeypatch.setattr('manimind.bootstrap.which', lambda name: None)
    monkeypatch.setenv('MANIMIND_CODEX_PATH', str(executable))
    assert check_tools()['codex'] is True


def test_doctor_skips_inaccessible_candidate_and_checks_the_next(monkeypatch, tmp_path) -> None:
    from pathlib import Path
    from manimind.bootstrap import check_tools

    blocked = tmp_path / "inaccessible" / "manim.exe"
    monkeypatch.setenv("MANIMIND_MANIM_BACKEND", "manimce")
    monkeypatch.setenv("MANIMIND_MANIM_PATH", str(blocked))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    fallback = tmp_path / "Programs" / "Python" / "Python312" / "Scripts" / "manim.exe"
    fallback.parent.mkdir(parents=True)
    fallback.touch()
    monkeypatch.setattr("manimind.bootstrap.which", lambda _: None)
    real_exists = Path.exists
    checked = []

    def exists(path):
        checked.append(path)
        if path == blocked:
            raise PermissionError("inaccessible tool candidate")
        return real_exists(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "exists", exists)
        tools = check_tools()
    assert blocked in checked and fallback in checked
    assert tools["manim"] is True and tools["manimce"] is True
