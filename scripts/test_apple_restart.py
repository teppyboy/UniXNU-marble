"""Simulate the entire USB handoff without restarting a real device."""
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from apple_restart import restart_apple


class AppleRestart(unittest.TestCase):
    def setUp(self):
        def mock(name, **kw):
            obj = patch(name, **kw)
            self.addCleanup(obj.stop)
            return obj.start()

        mock('marble_debug.board_udid', return_value='target')
        self.listing = mock('subprocess.check_output', return_value='target\n')
        self.restart = mock('subprocess.run')
        self.props = mock('marble_debug.usb_properties', return_value=dict(
            NativeKernelUUID='a1245678-0000-4000-8000-000000000000',
            NativeBootSessionUUID='b1245678-0000-4000-8000-000000000000'))
        mock('usb.backend.libusb1.get_backend')
        mock('time.sleep')
        self.device = SimpleNamespace(product='iPhone', bus=2, port_numbers=(1, 2))
        self.root = SimpleNamespace(serial_number='marble', bus=2, port_numbers=(1, 2))
        self.find = mock('usb.core.find', side_effect=[[self.device], None, self.root])
        self.channel = mock('root_control.RootUsb').return_value

    def test_refuse_wrong_device_or_missing_session(self):
        self.listing.return_value = 'other\n'
        with self.assertRaises(SystemExit):
            restart_apple()
        self.listing.return_value = 'target\n'
        self.props.return_value = {}
        with self.assertRaises(SystemExit):
            restart_apple()
        self.restart.assert_not_called()

    def test_lost_restart_reply_and_same_port(self):
        self.restart.side_effect = subprocess.TimeoutExpired('restart', 10)
        self.channel.command.side_effect = ['firmware', '0001', 'OK']
        restart_apple()
        self.restart.assert_called_once_with(['idevicediagnostics', '-u', 'target', 'restart'],
                                             check=True, timeout=10)
        match = self.find.call_args.kwargs['custom_match']
        self.assertTrue(match(self.root))
        self.assertFalse(match(SimpleNamespace(bus=2, port_numbers=(1, 3))))
        self.assertEqual([c.args[0] for c in self.channel.command.call_args_list],
                         ['getvar:phase', 'getvar:returns', 'reboot-bootloader'])
        self.channel.close.assert_called_once()

    def test_no_replay_after_reset_error(self):
        self.find.side_effect = [[self.device], self.root, self.root, self.root]
        self.channel.command.side_effect = ['kernel', 'firmware', '0', 'firmware', '1',
                                            RuntimeError('lost reset reply')]
        with self.assertRaisesRegex(RuntimeError, 'lost reset'):
            restart_apple()
        self.assertEqual(self.channel.close.call_count, 3)
        self.restart.assert_called_once()
