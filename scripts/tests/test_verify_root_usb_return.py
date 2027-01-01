import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(sys.modules, {name: Mock() for name in (
        'usb', 'usb.backend', 'usb.backend.libusb1', 'usb.core', 'usb.util',
        'root_control', 'capture_resident')}):
    import verify_root_usb_return as verifier


class Verification(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.now = 0
        self.usb, self.RootUsb, self.capture, self.time = Mock(), Mock(), Mock(), Mock()
        replacement = patch.multiple(verifier, usb=self.usb, RootUsb=self.RootUsb,
                                     capture=self.capture, time=self.time, print=Mock(), create=True)
        replacement.start()
        self.addCleanup(replacement.stop)
        self.time.monotonic.side_effect = lambda: self.now
        self.time.sleep.side_effect = lambda delay: setattr(self, 'now', self.now + delay)
        self.usb.core.USBError = OSError
        self.find = self.usb.core.find
        self.device = Mock(idProduct=0xd00d, serial_number='marble')
        self.find.return_value = [self.device]
        self.channel = self.RootUsb.return_value
        self.channel.command.side_effect = lambda cmd: 'RootStage2' if cmd == 'getvar:version' else '1'
        self.capture.return_value = {'completed': True}

    def verify(self):
        return verifier.verify(None, self.out, timeout=11, settle=0)

    def test_reconnect_before_capture(self):
        failed = Mock()
        failed.command.side_effect = OSError('disconnected')
        self.RootUsb.side_effect = [RuntimeError('temporary'), failed, self.channel]
        self.assertTrue(self.verify()['completed'])
        self.assertEqual(self.find.call_count, 3)
        failed.close.assert_called_once()
        self.capture.assert_called_once()

    def test_empty_return_count_retries_before_capture(self):
        empty = Mock()
        empty.command.return_value = ''
        self.RootUsb.side_effect = [empty, self.channel]
        self.assertTrue(self.verify()['completed'])
        self.assertEqual(self.RootUsb.call_count, 2)
        empty.close.assert_called_once()
        self.capture.assert_called_once()

    def test_enumeration_disconnect(self):
        self.find.side_effect = [OSError('offline'), [self.device]]
        self.assertTrue(self.verify()['completed'])
        self.RootUsb.assert_called_once()

    def test_deadline(self):
        self.RootUsb.side_effect = OSError('offline')
        with self.assertRaises(TimeoutError):
            self.verify()
        self.assertEqual(self.now, 11)
        self.assertEqual(self.find.call_count, 3)
        self.capture.assert_not_called()

    def test_ambiguous(self):
        devices = [self.device, Mock(idProduct=0xd00d, serial_number='marble')]
        for i, order in enumerate((devices, devices[::-1])):
            self.out = self.out / str(i)
            self.find.return_value = order
            with self.assertRaises(RuntimeError):
                self.verify()
            self.RootUsb.assert_not_called()
            self.assertEqual(self.usb.util.dispose_resources.call_args_list[-2:],
                             [call(d) for d in order])

    def test_existing_evidence(self):
        report = self.out / 'usb-verification.json'
        report.write_text('old')
        child = self.out / 'capture'
        child.mkdir()
        (child / 'old').write_text('original')
        with self.assertRaises(FileExistsError):
            self.verify()
        self.find.assert_not_called()
        self.assertEqual(report.read_text(), 'old')
        self.assertEqual((child / 'old').read_text(), 'original')

    def test_never_replay_capture(self):
        self.capture.side_effect = OSError('lost after select')
        with self.assertRaisesRegex(OSError, 'lost after select'):
            self.verify()
        self.capture.assert_called_once()
        self.channel.close.assert_called_once()
        self.find.assert_called_once()
