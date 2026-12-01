"""Tests. Run from the `health_inbox` folder: python3 -m unittest"""

import logging

# Keep expected warnings out of the test output. assertLogs still works: it
# sets its own level on the logger it watches.
logging.getLogger("app").setLevel(logging.CRITICAL + 1)
