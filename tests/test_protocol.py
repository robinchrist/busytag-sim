"""Protocol tests over a pseudo-terminal pair (no USB gadget, no root needed).

Run: .venv/bin/python -m unittest discover tests
"""
import os
import select
import tempfile
import threading
import time
import tty
import unittest
from pathlib import Path

from busytag_sim.device import Device
from busytag_sim.protocol import Protocol


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.master, slave = os.openpty()
        tty.setraw(self.master)
        self.dev = Device(Path(self.tmp.name), "busytag-5100A1", "3.0", unit_ms=1.0)
        self.proto = Protocol(self.dev, os.ttyname(slave), flash_speed=1024 * 1024)
        os.close(slave)
        self.stop = threading.Event()
        threading.Thread(target=self.proto.run, args=(self.stop,), daemon=True).start()
        threading.Thread(target=self.dev.run_led_thread, args=(self.stop,), daemon=True).start()
        deadline = time.monotonic() + 2
        while self.proto.fd is None and time.monotonic() < deadline:
            time.sleep(0.01)

    def tearDown(self):
        self.stop.set()
        os.close(self.master)
        self.tmp.cleanup()

    def read(self, until: bytes | None = None, timeout=1.0, size: int | None = None) -> bytes:
        out = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if until and until in out or size is not None and len(out) >= size:
                break
            if select.select([self.master], [], [], 0.02)[0]:
                out += os.read(self.master, 65536)
        return out

    def cmd(self, line: str, until=b"OK\r\n", **kw) -> str:
        os.write(self.master, (line + "\n").encode())
        return self.read(until, **kw).decode("utf-8", "replace")

    def test_connect_sequence(self):
        self.assertEqual(self.cmd("AT+GDN"), "+DN:busytag-5100A1\r\nOK\r\n")
        self.assertIn("+FV:3.0", self.cmd("AT+GFV"))
        self.assertIn("+SP:def.png", self.cmd("AT+SP?"))
        self.assertIn("+SC:127,990000", self.cmd("AT+SC?"))
        self.assertIn("+DB:100", self.cmd("AT+DB?"))
        self.assertTrue(self.cmd("AT+TZ=CET-1CEST,M3.5.0,M10.5.0/3").endswith("OK\r\n"))
        self.assertRegex(self.cmd("AT+GFL"), r"\+FL:def\.png,\d+\r\nOK\r\n")

    def test_storage_consistent(self):
        tss = int(self.cmd("AT+GTSS").split(":")[1].split()[0])
        fss = int(self.cmd("AT+GFSS").split(":")[1].split()[0])
        size = int(self.cmd("AT+GFL").split(",")[1].split()[0])
        self.assertEqual(tss - fss, size)  # the library formats the disk otherwise

    def test_upload_download_show(self):
        data = bytes(range(256)) * 4  # 1024: ends on a 64-byte packet boundary
        self.assertEqual(self.cmd("AT+UF=t.gif,1024", until=b">"), ">")
        os.write(self.master, data[:-1])
        os.write(self.master, data[-1:])
        self.assertIn("+evn:WIS,1\r\nOK\r\n", self.read(b"OK\r\n").decode())
        self.assertIn("+evn:WIS,0", self.read(b"WIS,0").decode())
        self.assertEqual((self.dev.files_dir / "t.gif").read_bytes(), data)

        os.write(self.master, b"AT+GF=t.gif\r\n")
        header = b"+GF:t.gif,1024\r\n\r\n"
        got = self.read(size=len(header) + 1024)
        self.assertEqual(got, header + data)

        self.assertEqual(self.cmd("AT+SP=t.gif"), "+evn:SP,t.gif\r\nOK\r\n")
        self.assertEqual(self.dev.snapshot().image, "t.gif")
        self.assertEqual(self.cmd("AT+DF=t.gif", until=b"\r\n"), "ERROR:0\r\n")
        self.assertEqual(self.cmd("AT+SP=nope.png", until=b"\r\n"), "ERROR:3\r\n")

    def test_overwrite_displayed_file_refused(self):
        self.assertEqual(self.cmd("AT+SP?").split()[0], "+SP:def.png")
        self.assertEqual(self.cmd("AT+UF=def.png,10", until=b"\r\n"), "ERROR:3\r\n")
        self.assertIsNone(self.proto.upload)  # still in command mode
        self.assertTrue(self.cmd("AT+GDN").endswith("OK\r\n"))

    def test_flash_write_time(self):
        self.proto.flash_speed = 20 * 1024  # 10 KiB -> 0.5 s
        data = bytes(10 * 1024)
        self.assertEqual(self.cmd("AT+UF=big.png,10240", until=b">"), ">")
        os.write(self.master, data)
        t0 = time.monotonic()
        self.assertIn("+evn:WIS,1", self.read(b"OK\r\n").decode())
        os.write(self.master, b"AT+GDN\n")  # sent while the device is writing
        out = self.read(b"+DN:", timeout=2).decode()
        elapsed = time.monotonic() - t0
        self.assertLess(out.index("+evn:WIS,0"), out.index("+DN:"))  # answered after the write
        self.assertGreaterEqual(elapsed, 0.45)
        self.assertLess(elapsed, 1.0)
        self.assertEqual((self.dev.files_dir / "big.png").stat().st_size, 10240)

    def test_solid_and_mask(self):
        self.cmd("AT+SC=127,000000")
        self.cmd("AT+SC=15,0000FF")
        self.assertEqual(self.dev.snapshot().leds, [(0, 0, 255)] * 4 + [(0, 0, 0)] * 3)
        self.cmd("AT+SC=130,FF0000")  # bit 7: unmasked LEDs off
        self.assertEqual(self.dev.snapshot().leds[1], (255, 0, 0))
        self.assertEqual(sum(1 for c in self.dev.snapshot().leds if c != (0, 0, 0)), 1)

    def test_pattern(self):
        self.assertEqual(self.cmd("AT+CP=2", until=b">"), ">")
        os.write(self.master, b"+CP:127,FF0000,5,5\n")
        self.assertEqual(self.cmd("+CP:127,00FF00,5,5"), "OK\r\n")
        self.assertIn("+CP:127,FF0000,5,5\r\n+CP:127,00FF00,5,5\r\nOK", self.cmd("AT+CP?"))
        out = self.cmd("AT+PP=1,2", until=b"+evn:PP,1")
        self.assertIn("OK", out)
        # 2 repeats x 2 lines x 10 ms, then revert to the solid colour
        end = self.read(b"+evn:SC", timeout=2).decode()
        self.assertIn("+evn:PP,0", end)
        self.assertIn("+evn:SC,127,990000", end)
        self.assertEqual(self.dev.snapshot().leds, [(0x99, 0, 0)] * 7)
        self.assertEqual(self.cmd("AT+PP?", until=b"\r\n"), "+PP:0,2\r\n")

    def test_second_instance_refused(self):
        self.proto.lock()
        other = Protocol(self.dev, self.proto.port)
        with self.assertRaises(RuntimeError):
            other.lock()

    def test_unknown(self):
        self.assertEqual(self.cmd("AT+NOPE", until=b"\r\n"), "ERROR:1\r\n")


if __name__ == "__main__":
    unittest.main()
