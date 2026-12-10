"""Build a platform wheel when ABHOST_PACKAGE_EXE points to the release host."""
import os
import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from wheel.bdist_wheel import bdist_wheel


class BuildPy(build_py):
    def run(self):
        super().run()
        executable = os.environ.get("ABHOST_PACKAGE_EXE")
        target = Path(self.build_lib) / "agentbridge" / "bin" / "abhost.exe"
        if not executable:
            target.unlink(missing_ok=True)
        if executable:
            source = Path(executable)
            if not source.is_file():
                raise FileNotFoundError(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)


class Wheel(bdist_wheel):
    def finalize_options(self):
        super().finalize_options()
        if os.environ.get("ABHOST_PACKAGE_EXE"):
            self.root_is_pure = False

    def get_tag(self):
        if os.environ.get("ABHOST_PACKAGE_EXE"):
            return "py3", "none", "win_amd64"
        return super().get_tag()


setup(cmdclass={"build_py": BuildPy, "bdist_wheel": Wheel})
