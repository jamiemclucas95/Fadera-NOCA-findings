import unittest
from recovery import Outcome, recovery
class RecoveryTests(unittest.TestCase):
    def test_verified(self): self.assertEqual(recovery(Outcome.VERIFIED), 'continue')
    def test_rejected(self): self.assertEqual(recovery(Outcome.REJECTED_BEFORE_WRITE), 'correct_and_replan')
    def test_stale(self): self.assertEqual(recovery(Outcome.STALE_BEFORE_WRITE), 'refresh_and_replan')
    def test_uncertain(self): self.assertEqual(recovery(Outcome.UNCERTAIN), 'inspect_without_replay')
if __name__ == '__main__': unittest.main()
