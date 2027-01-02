import unittest
from rhythm_micro import RhythmMicroEngine
class RhythmMicroTests(unittest.TestCase):
    def test_trade_events_build_one_second_bars(self):
        e=RhythmMicroEngine()
        for i in range(1,25):
            e.add_trade({"txType":"buy","solAmount":0.01,"tokenAmount":1000,"timestamp":i})
        self.assertGreaterEqual(len(e.bars),20)
    def test_invalid_trade_is_ignored(self):
        self.assertIsNone(RhythmMicroEngine().add_trade({"txType":"buy","solAmount":0,"tokenAmount":1}))
    def test_loss_cap_is_never_above_fifty_percent(self):
        self.assertEqual(RhythmMicroEngine(max_loss_pct=90).max_loss_pct,50.0)
    def test_paper_budget_is_virtual(self):
        self.assertEqual(RhythmMicroEngine(budget_sol=0.01).budget_sol,0.01)
if __name__=="__main__": unittest.main()
