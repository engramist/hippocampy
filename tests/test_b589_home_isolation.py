"""B589: tests must not be able to reach the developer's real home folder."""
import os
import pwd
import subprocess
import sys
from pathlib import Path

from campy import paths
from campy.cli import launchd, uninstall

REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def test_home_is_not_the_real_one():
    assert Path.home().resolve() != REAL_HOME
    child = subprocess.run([sys.executable, "-c", "from pathlib import Path; print(Path.home())"],
                           capture_output=True, text=True, check=True)
    assert Path(child.stdout.strip()) == Path.home()


def test_paths_fixed_at_import_are_in_the_test_home():
    for path in (paths.runtime_dir(), launchd.PLIST_PATH, uninstall.SIDEQUESTS_HOME, uninstall.DB_PATH,
                 uninstall._OPENCLAW_CONFIG_PATH):
        assert Path(path).resolve().is_relative_to(Path.home().resolve()), path
