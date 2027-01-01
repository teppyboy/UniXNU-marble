import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(sys.modules, root_control=Mock()):
    import capture_resident as resident


class Evidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.symbols = {'_msgbufp': 1, '_native_resident_panic_message': 2}
        self.blocks = {1: struct.pack('<Q', 3), 2: b'fatal\xff'.ljust(512, b'\0'),
                       3: struct.pack('<4IQ', 0x063061, 6, 2, 0, 10),
                       10: b'AB\0C\0D', 12: b'\0C\0D'}
        self.memory = Mock(ttbr1=1, tcr=2, base=3, size=4)
        self.memory.read.side_effect = lambda addr, n: self.blocks[addr][:n]

    def tail(self):
        return resident.capture_log(None, None, self.out, memory=self.memory, symbols=self.symbols)

    def test_wrapped_tail(self):
        self.assertEqual(self.tail()['cursor'], 2)
        self.assertEqual((self.out / 'kernel.log').read_bytes(), b'\0C\0DAB')
        self.assertEqual((self.out / 'panic.txt').read_bytes(), b'fatal\xff\n')
        self.assertEqual((self.out / 'msgbuf-header.bin').read_bytes(), self.blocks[3])

    def test_reuse(self):
        (self.out / 'panic.txt').write_bytes(b'old')
        del self.symbols['_native_resident_panic_message']
        with self.assertRaises(FileExistsError):
            self.tail()
        self.assertFalse((self.out / 'kernel.log').exists())

    def test_invalid_header_preserves_panic(self):
        self.blocks[3] = bytes(24)
        with self.assertRaises(ValueError):
            self.tail()
        self.assertEqual((self.out / 'panic.txt').read_bytes(), b'fatal\xff\n')

    def test_panic_read_failure_preserves_log(self):
        def read(addr, size):
            if addr == 2:
                raise OSError('panic unavailable')
            return self.blocks[addr][:size]
        self.memory.read.side_effect = read
        with self.assertRaisesRegex(OSError, 'panic unavailable'):
            self.tail()
        self.assertEqual((self.out / 'kernel.log').read_bytes(), b'\0C\0DAB')

    def test_full_capture(self):
        channel = Mock()
        channel.command.return_value = 'memory-read'
        channel.read_back.return_value = bytes(65536)
        with patch.object(resident, 'RetainedKernel', return_value=self.memory), \
             patch.object(resident, 'kernel_symbols', return_value=self.symbols):
            resident.capture(channel, self.out / 'kernel', self.out)
        self.assertEqual((self.out / 'msgbuf.bin').read_bytes(), self.blocks[10])
        self.assertEqual((self.out / 'panic.txt').read_bytes(), b'fatal\xff\n')
        with self.assertRaises(FileExistsError):
            resident.capture(channel, self.out / 'kernel', self.out)
        self.assertTrue(json.loads((self.out / 'capture.json').read_text())['completed'])


if __name__ == '__main__':
    unittest.main()
