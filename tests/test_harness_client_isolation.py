from pet.chat.agent_tools import default_fs_roots
from tests.test_harness_client_support import isolated


def test_isolated_home_does_not_leak_cached_read_roots(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    desktop = outside / "Desktop"
    desktop.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(outside))
    monkeypatch.setenv("USERPROFILE", str(outside))
    default_fs_roots.cache_clear()
    try:
        assert desktop in default_fs_roots(use_qt=False)
        inside = tmp_path / "isolated"
        with isolated(inside):
            inner_desktop = inside / "profile" / "Desktop"
            inner_desktop.mkdir()
            assert default_fs_roots(use_qt=False) == (inner_desktop,)
        assert default_fs_roots(use_qt=False) == (desktop,)
    finally:
        default_fs_roots.cache_clear()
