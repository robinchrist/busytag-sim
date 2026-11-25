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

from busytag_sim.device import Device, LedEngine, PatternLine, led_output
from busytag_sim.protocol import Protocol


class ProtocolTest(unittest.TestCase):
    wis_events = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.master, slave = os.openpty()
        tty.setraw(self.master)
        self.dev = Device(Path(self.tmp.name), "busytag-5100A1", "3.0")
        self.proto = Protocol(self.dev, os.ttyname(slave), flash_speed=1024 * 1024,
                              wis_events=self.wis_events)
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

    def error(self, line: str) -> str:
        return self.cmd(line, until=b"\r\n").strip()

    def upload(self, name: str, data: bytes) -> str:
        self.assertEqual(self.cmd(f"AT+UF={name},{len(data)}", until=b">"), ">")
        os.write(self.master, data[:-1])
        os.write(self.master, data[-1:])
        return self.read(b"OK\r\n", timeout=5).decode()


class Basics(ProtocolTest):
    def test_connect_sequence(self):
        self.assertEqual(self.cmd("AT+GDN"), "+DN:busytag-5100A1\r\nOK\r\n")
        self.assertIn("+FV:3.0", self.cmd("AT+GFV"))
        self.assertIn("+HV:2.0", self.cmd("AT+GHV"))
        self.assertIn("+SP:def.png", self.cmd("AT+SP?"))
        self.assertIn("+SC:127,990000", self.cmd("AT+SC?"))
        self.assertIn("+DB:100", self.cmd("AT+DB?"))
        self.assertTrue(self.cmd("AT+TZ=CET-1CEST,M3.5.0,M10.5.0/3").endswith("OK\r\n"))
        self.assertRegex(self.cmd("AT+GFL"), r"^\+FL:def\.png,png,\d+\r\nOK\r\n$")

    def test_storage_consistent(self):
        tss = int(self.cmd("AT+GTSS").split(":")[1].split()[0])
        fss = int(self.cmd("AT+GFSS").split(":")[1].split()[0])
        size = int(self.cmd("AT+GFL").split(",")[2].split()[0])
        self.assertEqual(tss - fss, size)  # the library formats the disk otherwise
        self.assertLess(tss, 3 * 1024 * 1024)

    def test_errors(self):
        self.assertEqual(self.error("AT+NOPE"), "ERROR:1")
        self.assertEqual(self.error("AT+DB=101"), "ERROR:2")
        self.assertEqual(self.error("AT+SC=nonsense"), "ERROR:2")
        self.assertEqual(self.error("AT+UF=x.png,0"), "ERROR:2")
        self.assertEqual(self.error(f"AT+UF=x.png,{0x100000}"), "ERROR:4")
        self.assertEqual(self.error(f"AT+UF=fw.bin,{0x200000}"), "ERROR:4")  # .bin: 2 MiB
        self.assertEqual(self.error("AT+SP=nope.png"), "ERROR:3")
        self.assertEqual(self.error("AT+DF=def.png"), "ERROR:0")

    def test_no_space(self):
        self.dev.free_space = lambda: 1000
        self.assertEqual(self.error("AT+UF=x.png,2000"), "ERROR:7")
        # an existing file of the same name counts as reclaimable
        size = (self.dev.files_dir / "def.png").stat().st_size
        self.assertEqual(self.cmd(f"AT+UF=def.png,{size + 900}", until=b">"), ">")

    def test_second_instance_refused(self):
        self.proto.lock()
        with self.assertRaises(RuntimeError):
            Protocol(self.dev, self.proto.port).lock()


class Files(ProtocolTest):
    def test_upload_download_show(self):
        data = bytes(range(256)) * 4  # 1024: ends on a 64-byte packet boundary
        self.assertEqual(self.upload("t.gif", data), "\r\nOK\r\n")  # v3.0: no WIS events
        self.assertEqual((self.dev.files_dir / "t.gif").read_bytes(), data)
        os.write(self.master, b"AT+GF=t.gif\r\n")
        header = b"+GF:t.gif,1024\r\n\r\n"
        self.assertEqual(self.read(size=len(header) + 1024), header + data)
        self.assertEqual(self.cmd("AT+SP=t.gif"), "+evn:SP,t.gif\r\nOK\r\n")
        self.assertEqual(self.dev.snapshot().image, "t.gif")

    def test_overwrite_displayed_file_fails_on_first_chunk(self):
        self.assertEqual(self.cmd("AT+UF=def.png,20", until=b">"), ">")  # accepted...
        os.write(self.master, b"0123456789")
        self.assertEqual(self.read(b"\r\n"), b"ERROR:3\r\n")              # ...fails on data
        os.write(self.master, b"0123456789")                            # rest is discarded
        self.assertEqual(self.read(b"\r\n", timeout=0.3), b"")
        self.assertTrue(self.cmd("AT+GDN").endswith("OK\r\n"))
        self.assertNotEqual((self.dev.files_dir / "def.png").stat().st_size, 20)

    def test_flash_speed_limits_upload(self):
        self.proto.flash_speed = 20 * 1024  # 10 KiB -> 0.5 s
        t0 = time.monotonic()
        self.assertTrue(self.upload("big.png", bytes(10 * 1024)).endswith("OK\r\n"))
        self.assertGreaterEqual(time.monotonic() - t0, 0.45)

    def test_receiving_shown(self):
        self.proto.flash_speed = 10 * 1024
        self.assertEqual(self.cmd("AT+UF=r.png,4096", until=b">"), ">")
        os.write(self.master, bytes(2048))
        time.sleep(0.1)
        self.assertEqual(self.dev.snapshot().receiving, ("r.png", 50))
        os.write(self.master, bytes(2048))
        self.read(b"OK\r\n", timeout=2)
        self.assertIsNone(self.dev.snapshot().receiving)


class WisEvents(ProtocolTest):
    wis_events = True

    def test_wis_option(self):
        out = self.upload("w.png", bytes(100))
        out += self.read(b"WIS,0").decode()
        self.assertIn("+evn:WIS,1\r\nOK\r\n", out)
        self.assertIn("+evn:WIS,0", out)


class Display(ProtocolTest):
    def test_fill_and_back(self):
        self.assertEqual(self.cmd("AT+DC?"), "+DC:FFFFFF\r\nOK\r\n")
        self.assertEqual(self.cmd("AT+DC=102030"), "OK\r\n")
        snap = self.dev.snapshot()
        self.assertEqual((snap.display_mode, snap.fill_color), ("color", (0x10, 0x20, 0x30)))
        self.assertEqual(self.cmd("AT+DC?"), "+DC:102030\r\nOK\r\n")
        self.cmd("AT+SP=def.png")
        self.assertEqual(self.dev.snapshot().display_mode, "image")

    def test_qr(self):
        self.assertEqual(self.cmd("AT+QR=1"), "+QR:1\r\nOK\r\n")
        self.assertEqual(self.dev.snapshot().display_mode, "qr")
        self.cmd("AT+QR=0")
        self.assertEqual(self.dev.snapshot().display_mode, "image")

    def test_auto_dim(self):
        self.assertEqual(self.cmd("AT+DDC=1,3"), "+DDC:1,3\r\nOK\r\n")
        self.assertEqual(self.error("AT+DDC=0,3"), "ERROR:2")
        self.assertEqual(self.cmd("AT+DD=1"), "+DD:1\r\nOK\r\n")
        self.assertEqual(self.dev.snapshot().backlight, 100)
        time.sleep(1.1)
        self.assertEqual(self.dev.snapshot().backlight, 3)
        self.cmd("AT+GDN")  # input wakes it
        self.assertEqual(self.dev.snapshot().backlight, 100)

    def test_power_save(self):
        self.assertEqual(self.cmd("AT+PS=1"), "+PS:1\r\nOK\r\n")
        self.assertEqual(self.cmd("AT+PS?"), "+PS:1\r\nOK\r\n")
        self.assertEqual(self.error("AT+PS=2"), "ERROR:2")


class Leds(ProtocolTest):
    def test_solid_and_mask(self):
        self.cmd("AT+SC=127,000000")
        self.cmd("AT+SC=15,0000FF")
        self.assertEqual(self.dev.snapshot().leds, [(0, 0, 255)] * 4 + [(0, 0, 0)] * 3)
        self.cmd("AT+SC=130,FF0000")  # bit 7: unmasked LEDs off
        self.assertEqual(self.dev.snapshot().leds, [(0, 0, 0), (255, 0, 0)] + [(0, 0, 0)] * 5)

    def test_mixed_colours_at_30_percent(self):
        self.assertEqual(led_output((255, 0, 0)), (255, 0, 0))
        self.assertEqual(led_output((255, 255, 0)), (76, 76, 0))
        self.cmd("AT+SC=127,FFFFFF")
        self.assertEqual(self.dev.snapshot().leds[0], (76, 76, 76))
        self.assertIn("+SC:127,FFFFFF", self.cmd("AT+SC?"))  # stored as sent

    def test_pattern_receive_and_play(self):
        self.assertEqual(self.cmd("AT+CP=2", until=b">"), ">")
        os.write(self.master, b"+CP:127,FF0000,5,5\n")
        self.assertEqual(self.cmd("+CP:127,00FF00,5,5"), "OK\r\n")
        self.assertIn("+CP:127,FF0000,5,5\r\n+CP:127,00FF00,5,5\r\nOK", self.cmd("AT+CP?"))
        self.assertIn("OK", self.cmd("AT+PP=1,2", until=b"+evn:PP,1"))
        # each line: 51 fade steps x 6 ticks x 250 us = 77 ms; 2 passes x 2 lines
        t0 = time.monotonic()
        end = self.read(b"+evn:SC", timeout=2).decode()
        self.assertGreater(time.monotonic() - t0, 0.2)
        self.assertIn("+evn:PP,0", end)
        self.assertIn("+evn:SC,127,990000", end)
        self.assertEqual(self.dev.snapshot().leds, [(0x99, 0, 0)] * 7)
        self.assertEqual(self.cmd("AT+PP?", until=b"\r\n"), "+PP:0,2\r\n")

    def test_pattern_limits(self):
        self.assertEqual(self.error("AT+CP=40"), "ERROR:4")
        self.assertEqual(self.cmd("AT+CP=39", until=b">"), ">")

    def test_pp_zero_count_aborts(self):
        self.cmd("AT+PP=1,255", until=b"+evn:PP,1")
        self.assertTrue(self.dev.snapshot().playing)
        out = self.cmd("AT+PP=1,0", until=b"+evn:SC")
        self.assertIn("+evn:PP,0", out)
        self.assertFalse(self.dev.snapshot().playing)

    def test_presets(self):
        lst = self.cmd("AT+GDPL")
        self.assertEqual(lst.count("+DPL:"), 25)
        self.assertIn("+DPL:1,Police 1", lst)
        self.assertEqual(self.cmd("AT+DP=1"), "OK\r\n")
        self.assertIn("+CP:120,FF0000,5,50", self.cmd("AT+CP?"))
        self.assertFalse(self.dev.snapshot().playing)  # DP does not start playback
        self.assertEqual(self.error("AT+DP=25"), "ERROR:2")

    def test_cpd(self):
        self.assertEqual(self.cmd(r"AT+CPD=+CP:1,FF0000,0,100\r+CP:2,00FF00,0,100"), "OK\r\n")
        self.assertIn("+CP:1,FF0000,0,100\r\n+CP:2,00FF00,0,100\r\nOK", self.cmd("AT+CP?"))
        self.assertEqual(self.error("AT+CPD=junk"), "ERROR:2")


class Engine(unittest.TestCase):
    def test_fade_rate_and_delay(self):
        e = LedEngine()
        e.set_solid(127, (0, 0, 0))
        # speed 3: 5 levels per (3+1) x 250 us = 1 ms -> 255 levels in 51 ms; delay 200 ms
        e.start([PatternLine(1, "FF0000", 3, 200)], 1, now=0.0)
        e.tick(0.010)
        self.assertEqual(e.leds[0], (50, 0, 0))
        e.tick(0.060)
        self.assertEqual(e.leds[0], (255, 0, 0))
        self.assertFalse(e.tick(0.150))   # fade done, delay still running
        self.assertTrue(e.tick(0.201))    # one pass, then back to the solid frame
        self.assertEqual(e.leds[0], (0, 0, 0))

    def test_exclusive_bit_in_pattern_returns_to_solid_frame(self):
        e = LedEngine()
        e.set_solid(127, (0, 0, 9))
        e.start([PatternLine(1, "000000", 0, 0), PatternLine(128 | 2, "FF0000", 0, 1000)], 1, 0.0)
        e.tick(0.5)  # line 1 done instantly; line 2 running
        self.assertEqual(e.leds[1], (255, 0, 0))
        self.assertEqual(e.leds[0], (0, 0, 9))  # unmasked -> solid frame, not off


if __name__ == "__main__":
    unittest.main()
