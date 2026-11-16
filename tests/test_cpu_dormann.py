"""Klaus Dormann's 6502 functional test (decimal mode on).

The binary is not stored in the repo. Get it once with:
  curl -L -o tests/.cache/6502_functional_test.bin \
    https://raw.githubusercontent.com/Klaus2m5/6502_65C02_functional_tests/master/bin_files/6502_functional_test.bin
"""
import os
import unittest

from tools.tracer.cpu6502 import CPU

BIN = os.path.join(os.path.dirname(__file__), ".cache", "6502_functional_test.bin")
SUCCESS = 0x3469


class FlatBus:
    def __init__(self, data):
        self.mem = bytearray(data)
        self.rmw_second_write = False

    def read(self, a):
        return self.mem[a]

    def write(self, a, v):
        self.mem[a] = v


@unittest.skipUnless(os.path.exists(BIN), "Dormann test binary not downloaded")
class DormannTest(unittest.TestCase):
    def test_functional(self):
        bus = FlatBus(open(BIN, "rb").read())
        cpu = CPU(bus, decimal=True)
        cpu.pc = 0x0400
        last = None
        for _ in range(100_000_000):
            pc = cpu.pc
            cpu.step()
            if cpu.pc == pc:  # trapped
                last = pc
                break
        self.assertEqual(last, SUCCESS, f"trapped at ${last:04X}" if last is not None else "no trap")


if __name__ == "__main__":
    unittest.main()
