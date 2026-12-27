"""Windows 的旧版 Qt 生命周期测试单独执行，通过后才从主套件中移出。"""
from pathlib import Path


def test_windows_suites_are_isolated_without_skipping_tests():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/pr-test.yml").read_text(encoding="utf-8")
    block = workflow.split("- name: Windows Qt lifecycle tests", 1)[1].split("- name:", 1)[0]
    assert "if: runner.os == 'Windows'" in block
    assert "shell: bash" in block
    files = block.split("for suite in ", 1)[1].split(";", 1)[0].split()
    assert sorted(files) == [
        "tests/test_memory_trim.py", "tests/test_quick_chat.py", "tests/test_quiet_mode.py",
    ]
    assert all(Path(name).is_file() for name in files)
    assert block.index('python -m pytest -q "$suite"') < block.index("--ignore=$suite") < block.index("GITHUB_ENV")
    assert "continue-on-error" not in block and "||" not in block
