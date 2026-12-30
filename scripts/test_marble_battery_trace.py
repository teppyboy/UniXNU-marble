import tempfile
import unittest
from pathlib import Path

from marble_battery_trace import read_sample


class BatteryTrace(unittest.TestCase):
    def test_power_sign_and_capacity_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'snapshot'
            path.write_text('''"BootPathUpdated" = 100
"UpdateTime" = 200
"CurrentCapacity" = 94
"MarbleGaugeRSOC" = 89
"MarbleGaugeRemainingUAh" = 3748000
"MarbleGaugeFullUAh" = 4241000
"MarbleBatteryMilliwatts" = 18446744073709546953
"MarbleUSBInputMilliwatts" = 0
"MarblePowerValid" = Yes
''')
            row = read_sample(path)
            self.assertEqual((row['system_pct'], row['rsoc_pct'], row['ratio_pct']), (94, 89, 88.37))
            self.assertEqual(row['estimated_load_mw'], 4663)
            path.write_text(path.read_text() + '"MarbleChargeStatus" = "valid=0x08000000"\n')
            invalid = read_sample(path)
            self.assertIsNone(invalid['remaining_uah'])
            self.assertIsNone(invalid['ratio_pct'])
            self.assertEqual(invalid['full_uah'], 4241000)
            path.write_text(path.read_text().replace('Yes', 'No').replace('4241000', '0'))
            row = read_sample(path)
            self.assertIsNone(row['estimated_load_mw'])
            self.assertIsNone(row['ratio_pct'])
