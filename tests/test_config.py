import pytest

from geller.config import Config


def test_dangling_home_symlink_is_reported(tmp_path):
    home = tmp_path / "geller"
    home.symlink_to(tmp_path / "unmounted" / "geller")
    with pytest.raises(FileNotFoundError, match="is that disk mounted"):
        Config.load(home).ensure_dirs()
    assert not (tmp_path / "unmounted").exists()
