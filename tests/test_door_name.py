"""The door's own name: what apps call it (server.door.server)."""

import unittest

from server.door.server import NAME


class NameTests(unittest.TestCase):
    def test_its_name_is_bob_growth_os(self):
        self.assertEqual(NAME, "bob-growth-os")


if __name__ == "__main__":
    unittest.main()
