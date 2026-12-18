import os
import tempfile
from unittest.mock import patch

tempfile.tempdir = os.path.realpath(tempfile.gettempdir())
HOME = tempfile.TemporaryDirectory(prefix="fleet-tests-home-")
os.environ.update(TMPDIR=tempfile.tempdir, HOME=HOME.name)
patch("fleet.orca.adapter.require_codex_wrapper").start()
