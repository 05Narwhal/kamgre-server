"""Settings of the test copy: the server's production settings, with every outside request sent to the replay."""
import os

from prestop_production import *  # noqa: F401,F403

import testcopy_outbound

testcopy_outbound.install(os.environ['TESTCOPY_REPLAY'])
