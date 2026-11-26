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
    wis_events = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.master, slave = os.openpty()
        tty.setraw(self.master)
        self.dev = Device(Path(self.tmp.name), "3.0")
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

    def cmd(self, line: str, until=b"\r\n", **kw) -> str:
        os.write(self.master, (line + "\n").encode())
        return self.read(until, **kw).decode("utf-8", "replace")

    def error(self, line: str) -> str:
        return self.cmd(line, until=b"\r\n").strip()

    def upload(self, name: str, data: bytes) -> str:
        self.assertEqual(self.cmd(f"AT+UF={name},{len(data)}"), ">\r\n")
        os.write(self.master, data[:-1])
        os.write(self.master, data[-1:])
        return self.read(b"OK\r\n", timeout=5).decode()


class Basics(ProtocolTest):
    def test_connect_sequence(self):
        # single-line queries: the "+TAG:" line only, no OK
        self.assertEqual(self.cmd("AT+GDN"), "+DN:busytag-5100A1\r\n")
        self.assertEqual(self.cmd("AT+GFV"), "+FV:3.0\r\n")
        self.assertEqual(self.cmd("AT+GHV"), "+HV:2.0\r\n")
        self.assertEqual(self.cmd("AT+SP?"), "+SP:def.png\r\n")
        self.assertEqual(self.cmd("AT+SC?"), "+SC:127,990000\r\n")
        self.assertEqual(self.cmd("AT+DB?"), "+DB:100\r\n")
        self.assertEqual(self.cmd("AT+TZ=CET-1CEST,M3.5.0,M10.5.0/3"), "OK\r\n")
        self.assertRegex(self.cmd("AT+GFL", until=b"OK\r\n"), r"^\+FL:def\.png,png,\d+\r\nOK\r\n$")

    def test_dispatcher(self):
        self.assertEqual(self.cmd("at+gdn"), "+DN:busytag-5100A1\r\n")   # upper-cased
        self.assertEqual(self.cmd("AT+GDN?"), "ERROR:1\r\n")              # no args allowed
        self.assertEqual(self.cmd("AT+DB"), "ERROR:1\r\n")                # needs ? or =
        self.assertEqual(self.cmd(""), "ERROR:1\r\n")
        self.assertEqual(self.cmd("AT"), "OK\r\n")
        self.assertEqual(self.cmd("AT+DB=50x"), "OK\r\n")                 # sscanf
        self.assertEqual(self.cmd("AT+GLEC"), "+LEC:1\r\n")

    def test_storage_consistent(self):
        tss = int(self.cmd("AT+GTSS").split(":")[1])
        fss = int(self.cmd("AT+GFSS").split(":")[1])
        size = int(self.cmd("AT+GFL", until=b"OK\r\n").split(",")[2].split()[0])
        self.assertEqual(tss - fss, size)  # the library formats the disk otherwise
        self.assertLess(tss, 3 * 1024 * 1024)

    def test_errors(self):
        self.assertEqual(self.error("AT+NOPE"), "ERROR:1")
        self.assertEqual(self.error("AT+DB=101"), "ERROR:2")
        self.assertEqual(self.error("AT+SC=nonsense"), "ERROR:2")
        self.assertEqual(self.error("AT+UF=x.png,0"), "ERROR:2")
        self.assertEqual(self.error("AT+UF=a,b.png,10"), "ERROR:2")
        self.assertEqual(self.error(f"AT+UF=x.png,{0x100000}"), "ERROR:4")
        self.assertEqual(self.error(f"AT+UF=fw.bin,{0x200000}"), "ERROR:4")  # .bin: 2 MiB
        self.assertEqual(self.error("AT+SP=nope.png"), "ERROR:3")
        self.assertEqual(self.error("AT+SP="), "ERROR:2")
        self.assertEqual(self.error("AT+TZ="), "ERROR:2")
        self.assertEqual(self.error("AT+TBI=3,1,1"), "ERROR:2")
        self.assertEqual(self.error("AT+GCAK"), "ERROR:10")
        self.assertEqual(self.error("AT+UMSA"), "ERROR:1")      # not in firmware 3.0

    def test_no_space(self):
        self.dev.free_space = lambda: 1000
        self.assertEqual(self.cmd("AT+UF=x.png,2000", until=b"ERROR:7\r\n"),
                         "+log:Storage full: 1000/%d bytes free\r\nERROR:7\r\n"
                         % (1000 + self.dev.used_space()))
        # an existing file of the same name counts as reclaimable
        size = (self.dev.files_dir / "def.png").stat().st_size
        self.assertEqual(self.cmd(f"AT+UF=def.png,{size + 900}"), ">\r\n")

    def test_second_instance_refused(self):
        self.proto.lock()
        with self.assertRaises(RuntimeError):
            Protocol(self.dev, self.proto.port).lock()


class Files(ProtocolTest):
    def test_upload_download_show(self):
        data = (self.dev.files_dir / "def.png").read_bytes()
        self.assertEqual(self.upload("t.png", data), "\r\nOK\r\n")  # v3.0: no WIS events
        self.assertEqual((self.dev.files_dir / "t.png").read_bytes(), data)
        os.write(self.master, b"AT+GF=t.png\r\n")
        header = b"+GF:t.png,%d\r\n\r\n" % len(data)
        self.assertEqual(self.read(size=len(header) + len(data)), header + data)
        self.assertEqual(self.cmd("AT+SP=t.png", until=b"SP,t.png\r\n\r\n"),
                         "OK\r\n+evn:SP,t.png\r\n\r\n")
        self.assertEqual(self.dev.snapshot().image, "t.png")

    def test_only_png_and_gif_shown(self):
        self.upload("x.jpg", b"\xff\xd8\xff")
        self.assertEqual(self.error("AT+SP=x.jpg"), "ERROR:3")
        self.assertIn("+PL:def.png,", self.cmd("AT+GPL", until=b"OK\r\n"))
        self.assertNotIn("x.jpg", self.cmd("AT+GPL", until=b"OK\r\n"))

    def test_delete_displayed_file(self):
        self.assertEqual(self.cmd("AT+DF=def.png"), "OK\r\n")
        self.assertFalse((self.dev.files_dir / "def.png").exists())
        self.assertFalse(self.dev.display.is_running())

    def test_overwrite_displayed_file_fails_on_first_chunk(self):
        self.assertEqual(self.cmd("AT+UF=def.png,20"), ">\r\n")         # accepted...
        os.write(self.master, b"0123456789")
        self.assertEqual(self.read(b"ERROR:3\r\n"), b"\r\nERROR:3\r\n")
        time.sleep(0.05)
        os.write(self.master, b"0123456789")       # the rest is parsed as a command
        self.assertEqual(self.read(b"\r\n"), b"ERROR:1\r\n")
        self.assertEqual(self.cmd("AT+GDN"), "+DN:busytag-5100A1\r\n")
        self.assertNotEqual((self.dev.files_dir / "def.png").stat().st_size, 20)

    def test_flash_speed_limits_upload(self):
        self.proto.flash_speed = 20 * 1024  # 10 KiB -> 0.5 s
        t0 = time.monotonic()
        self.assertTrue(self.upload("big.png", bytes(10 * 1024)).endswith("OK\r\n"))
        self.assertGreaterEqual(time.monotonic() - t0, 0.45)

    def test_receiving_status(self):
        self.cmd("AT+SM=1")
        self.proto.flash_speed = 4 * 1024
        self.assertEqual(self.cmd("AT+UF=r.png,4096"), ">\r\n")
        self.assertEqual(self.dev.display.status_line1, "Receive ready: r.png")
        os.write(self.master, bytes(3072))
        time.sleep(0.2)
        self.assertRegex(self.dev.display.status_line1, r"^Receiving: r\.png \(\d+%\)")
        os.write(self.master, bytes(1024))
        self.read(b"OK\r\n", timeout=3)
        self.assertFalse(self.dev.display.has_status_text())


class WisEvents(ProtocolTest):
    wis_events = True

    def test_wis_option(self):
        out = self.upload("w.png", bytes(100))
        out += self.read(b"WIS,0").decode()
        self.assertIn("+evn:WIS,1\r\n", out)
        self.assertIn("+evn:WIS,0", out)


class Display(ProtocolTest):
    def test_fill(self):
        self.assertEqual(self.cmd("AT+DC?"), "+DC:FFFFFF\r\n")
        self.assertEqual(self.cmd("AT+DC=102030"), "OK\r\n")
        self.assertEqual(self.cmd("AT+DC?"), "+DC:102030\r\n")
        lcd = self.dev.display.lcd
        expected = (0x10 * 31 + 127) // 255 << 11 | (0x20 * 63 + 127) // 255 << 5 | (
            0x30 * 31 + 127) // 255
        self.assertEqual(set(lcd), {expected})        # bar and status box overwritten
        self.assertFalse(self.dev.display.is_running())

    def test_qr_needs_ap_mode(self):
        self.assertEqual(self.cmd("AT+QR=1"), "ERROR:0\r\n")
        self.cmd("AT+WM=2")
        self.assertEqual(self.cmd("AT+QR=1", timeout=3), "OK\r\n")
        self.assertEqual(self.cmd("AT+QR?"), "+QR:1\r\n")
        self.assertEqual(self.cmd("AT+QR=0"), "OK\r\n")
        self.assertEqual(self.cmd("AT+QR?"), "+QR:0\r\n")
        self.assertTrue(self.dev.display.is_running())   # image restored

    def test_auto_dim(self):
        self.assertEqual(self.cmd("AT+DDC=1,3"), "OK\r\n")
        self.assertEqual(self.cmd("AT+DDC?"), "+DDC:1,3\r\n")
        self.assertEqual(self.error("AT+DDC=0,3"), "ERROR:2")
        self.assertEqual(self.cmd("AT+DD=1"), "OK\r\n")
        self.assertEqual(self.dev.snapshot().backlight, 100)
        time.sleep(1.1)
        self.assertEqual(self.dev.snapshot().backlight, 3)
        self.cmd("AT+GDN")  # input wakes it
        self.assertEqual(self.dev.snapshot().backlight, 100)

    def test_toolbar_items(self):
        self.assertEqual(self.cmd("AT+TBI?", until=b"OK\r\n"),
                         "+TBI:0,1,0\r\n+TBI:1,0,0\r\n+TBI:2,1,1\r\nOK\r\n")
        self.assertEqual(self.cmd("AT+TBI=1,1,1"), "OK\r\n")
        self.assertEqual(self.dev.display.item_enabled, [True, True, True])

    def test_power_save(self):
        self.assertEqual(self.cmd("AT+PS=1"), "OK\r\n")
        self.assertEqual(self.cmd("AT+PS?"), "+PS:1\r\n")
        self.assertEqual(self.error("AT+PS=2"), "ERROR:2")


class Leds(ProtocolTest):
    def test_solid_events_and_mask(self):
        self.assertEqual(self.cmd("AT+SC=127,000000", until=b"OK\r\n"),
                         "+evn:PP,0\r\n+evn:SC,127,000000\r\nOK\r\n")
        self.cmd("AT+SC=15,0000FF", until=b"OK\r\n")
        self.assertEqual(self.dev.snapshot().leds, [(0, 0, 255)] * 4 + [(0, 0, 0)] * 3)
        self.cmd("AT+SC=130,FF0000", until=b"OK\r\n")  # bit 7: unmasked LEDs off
        self.assertEqual(self.dev.snapshot().leds, [(0, 0, 0), (255, 0, 0)] + [(0, 0, 0)] * 5)

    def test_mixed_colours_at_three_fifths(self):
        self.cmd("AT+SC=127,FFFFFF", until=b"OK\r\n")
        self.assertEqual(self.dev.snapshot().leds[0], (153, 153, 153))
        self.assertEqual(self.cmd("AT+SC?"), "+SC:127,FFFFFF\r\n")  # stored as sent

    def test_pattern_receive_and_play(self):
        self.assertEqual(self.cmd("AT+CP=2", until=b">\r\n"), "+evn:PP,0\r\n>\r\n")
        os.write(self.master, b"+CP:127,FF0000,5,5\n")
        self.assertEqual(self.cmd("+CP:127,00FF00,5,5"), "\r\nOK\r\n")
        self.assertEqual(self.cmd("AT+CP?", until=b"OK\r\n"),
                         "+CP:127,FF0000,5,5\r\n+CP:127,00FF00,5,5\r\nOK\r\n")
        self.assertEqual(self.cmd("AT+PP=1,2", until=b"OK\r\n"),
                         "+evn:SC,127,990000\r\n+evn:PP,1\r\nOK\r\n")
        end = self.read(b"+evn:PP,0\r\n", timeout=2).decode()
        self.assertEqual(end, "+evn:SC,127,990000\r\n+evn:PP,0\r\n")
        time.sleep(0.3)
        self.assertEqual(self.dev.snapshot().leds, [(0x99, 0, 0)] * 7)
        self.assertEqual(self.cmd("AT+PP?"), "+PP:1,2\r\n")   # config, not engine state

    def test_pattern_limits(self):
        self.assertEqual(self.error("AT+CP=40"), "ERROR:4")
        self.assertEqual(self.cmd("AT+CP=39", until=b">\r\n"), "+evn:PP,0\r\n>\r\n")

    def test_pp_needs_pattern(self):
        self.cmd("AT+CP=0", until=b">\r\n")
        self.assertEqual(self.cmd("x"), "\r\nOK\r\n")      # CP=0 completes on any chunk
        self.assertEqual(self.error("AT+PP=0,1"), "ERROR:4")

    def test_presets(self):
        lst = self.cmd("AT+GDPL", until=b"OK\r\n")
        self.assertEqual(lst.count("+DPL:"), 25)
        self.assertIn("+DPL:1,Police 1", lst)
        self.assertEqual(self.cmd("AT+DP=0"), "OK\r\n")
        self.assertIn("+CP:127,080010,120,10", self.cmd("AT+CP?", until=b"OK\r\n"))
        self.assertFalse(self.dev.snapshot().playing)  # DP does not start playback
        self.assertEqual(self.error("AT+DP=25"), "ERROR:2")

    def test_cpd(self):
        self.assertEqual(self.cmd(r"AT+CPD=+CP:1,FF0000,0,100\r+CP:2,00FF00,0,100",
                                  until=b"OK\r\n"), "+evn:PP,0\r\nOK\r\n")
        self.assertEqual(self.cmd("AT+CP?", until=b"OK\r\n"),
                         "+CP:1,FF0000,0,100\r\n+CP:2,00FF00,0,100\r\nOK\r\n")
        self.assertEqual(self.cmd("AT+CPD=junk", until=b"ERROR:2\r\n"), "+evn:PP,0\r\nERROR:2\r\n")


class ReviewFixes(ProtocolTest):
    def test_write_failure_gives_error_0_and_keeps_serial_alive(self):
        self.assertEqual(self.cmd("AT+UF=w.png,10"), ">\r\n")
        import builtins
        real_open = builtins.open

        class Broken:
            def __init__(self, *a, **k):
                pass

            def write(self, data):
                raise OSError("disk error")

            def close(self):
                pass
        builtins.open = lambda path, mode="r", *a, **k: (
            Broken() if str(path).endswith("w.png") and "w" in mode else real_open(path, mode, *a, **k))
        try:
            os.write(self.master, bytes(10))
            self.assertEqual(self.read(b"ERROR:0\r\n"), b"\r\nERROR:0\r\n")
        finally:
            builtins.open = real_open
        self.assertEqual(self.cmd("AT+GDN"), "+DN:busytag-5100A1\r\n")

    def test_cancelled_overwrite_truncates(self):
        (self.dev.files_dir / "o.png").write_bytes(bytes(1000))
        self.assertEqual(self.cmd("AT+UF=o.png,900"), ">\r\n")
        os.write(self.master, bytes(512))
        time.sleep(0.2)
        self.proto.cancel_transfers()           # DTR drop / unmount
        self.assertEqual(self.read(b"ERROR:0\r\n"), b"\r\nERROR:0\r\n")
        self.assertEqual((self.dev.files_dir / "o.png").stat().st_size, 0)  # buffer lost

    def test_cr_terminated_pattern_lines(self):
        self.cmd("AT+CP=1", until=b">\r\n")
        os.write(self.master, b"+CP:1,FF0000,1,0\r")
        self.assertEqual(self.read(b"OK\r\n"), b"\r\nOK\r\n")

    def test_identity_from_one_mac(self):
        self.assertEqual(self.cmd("AT+GID"), "+ID:D4F98D5100A1\r\n")
        again = Device(Path(self.tmp.name), "3.0")
        self.assertEqual(again.config.device_id, self.dev.config.device_id)
        self.assertEqual(again.config.ap_password, self.dev.config.ap_password)
        other = Device(Path(self.tmp.name) / "x", "3.0", mac="00112233AABB")
        self.assertEqual(other.name, "busytag-33AABB")

    def test_sp_accepts_storage_path(self):
        self.assertEqual(self.cmd("AT+SP=/data/def.png", until=b"SP,def.png\r\n\r\n"),
                         "OK\r\n+evn:SP,def.png\r\n\r\n")
        self.assertEqual(self.error("AT+SP=/datadef.png"), "ERROR:3")

    def test_ap_switches_to_ap_mode(self):
        self.assertEqual(self.cmd("AT+AP=lab,abcdefgh"), "OK\r\n")
        self.assertEqual(self.cmd("AT+AP?"), "+AP:lab,0\r\n")
        self.assertEqual(self.cmd("AT+QR=1", timeout=3), "OK\r\n")

    def test_factory_reset_erases_settings(self):
        self.cmd("AT+DB=37")
        self.assertEqual(self.cmd("AT+FR"), "OK\r\n")
        time.sleep(0.3)
        self.assertEqual(self.cmd("AT+DB?"), "+DB:100\r\n")
        self.cmd("AT+DB=37")
        self.assertEqual(self.cmd("AT+RST"), "OK\r\n")
        time.sleep(0.3)
        self.assertEqual(self.cmd("AT+DB?"), "+DB:37\r\n")

    def test_local_server(self):
        self.assertEqual(self.error("AT+LS=1,1"), "ERROR:2")
        self.assertEqual(self.error("AT+LS=1,80,x"), "ERROR:2")
        self.assertEqual(self.cmd("AT+LS=0,8080,demo"), "OK\r\n")
        self.assertEqual(self.cmd("AT+LS?"), "+LS:0,8080,1,STOPPED\r\n")
        self.assertEqual(self.cmd("AT+LT?"), "+LT:demo\r\n")
        self.assertRegex(self.cmd("AT+LT"), r"^\+LT:[A-Za-z0-9]{63}\r\n$")

    def test_failed_cpd_keeps_prefix(self):
        self.assertEqual(self.cmd("AT+CPD=+CP:1,FF0000,0,1\\rbad", until=b"ERROR:2\r\n"),
                         "+evn:PP,0\r\nERROR:2\r\n")
        self.assertEqual(self.cmd("AT+CP?", until=b"OK\r\n"), "+CP:1,FF0000,0,1\r\nOK\r\n")

    def test_colour_parsing_like_sscanf(self):
        self.assertEqual(self.error("AT+DC=ABC"), "ERROR:2")
        self.assertEqual(self.cmd("AT+DC=FF 00 11"), "OK\r\n")
        self.assertEqual(self.cmd("AT+DC?"), "+DC:FF0011\r\n")


if __name__ == "__main__":
    unittest.main()
