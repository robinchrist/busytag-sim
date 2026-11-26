"""LED controller port (busytag_sim.led), timed tick by tick."""
import unittest

from busytag_sim.led import LED_TICK, PATTERN, SOLID, LedController, Solid, Step, scale_output


class Harness:
    def __init__(self, solid=Solid(127, (0, 0, 0))):
        self.events: list[str] = []
        self.c = LedController(lambda e: self.events.append(f"PP,{e}"),
                               lambda s: self.events.append("SC,%d,%02X%02X%02X"
                                                            % (s.led_mask, *s.color)))
        self.solid = solid
        self.c.set_solid_color_immediate(solid)

    def play(self, steps, repeat):
        """AT+PP=1,<repeat> (handle_spp)"""
        c = self.c
        c.set_pattern(steps)
        c.set_solid_color(self.solid)
        c.set_mode(PATTERN)
        c.step_index = 0
        c.period_ms = 1
        c.set_repeat(repeat)
        c.enable_led_mode(True)

    def run_until(self, t):
        self.c.advance(t)


class Output(unittest.TestCase):
    def test_three_fifths_rule(self):
        self.assertEqual(scale_output((255, 0, 0)), (255, 0, 0))
        self.assertEqual(scale_output((255, 255, 255)), (153, 153, 153))
        self.assertEqual(scale_output((10, 1, 0)), (6, 0, 0))


class Timing(unittest.TestCase):
    def test_fade_rate(self):
        h = Harness()
        # speed 3: one action per 4 ticks (1 ms), 5 levels each
        h.play([Step(0x7F, (255, 0, 0), 3, 0), Step(0x7F, (255, 0, 0), 3, 0)], 0xFF)
        h.run_until(0.0006)          # two ticks: settle, then load step 0
        self.assertEqual(h.c.target[0], [255, 0, 0])
        h.run_until(0.0006 + 0.010)  # 10 actions
        self.assertEqual(h.c.current[0][0], 50)

    def test_last_step_of_last_pass_never_shows(self):
        h = Harness(Solid(127, (0, 0, 9)))
        h.play([Step(0x7F, (255, 0, 0), 0, 0), Step(0x7F, (0, 255, 0), 0, 0)], 1)
        h.run_until(1.0)
        self.assertEqual(h.c.mode, SOLID)
        self.assertEqual(h.c.current, [[0, 0, 9]] * 7)
        # green was loaded and immediately replaced by the solid colour
        self.assertEqual(h.events, ["SC,127,000009", "PP,1", "SC,127,000009", "PP,0"])

    def test_led_outside_solid_mask_keeps_pattern_colour(self):
        h = Harness(Solid(0x01, (0, 0, 9)))
        h.play([Step(0x7F, (255, 0, 0), 0, 0)], 2)
        h.run_until(1.0)
        self.assertEqual(h.c.current[0], [0, 0, 9])
        self.assertEqual(h.c.current[1], [255, 0, 0])

    def test_end_fades_back(self):
        h = Harness(Solid(127, (0, 0, 0)))
        h.play([Step(0x7F, (250, 0, 0), 0, 0), Step(0x7F, (250, 0, 0), 0, 0)], 1)
        h.run_until(0.0008)               # settle, load step 0 (red)
        h.run_until(0.0008 + 50 * LED_TICK)
        red = h.c.current[0][0]
        self.assertGreater(red, 200)
        h.run_until(1.0)
        self.assertEqual(h.c.current[0], [0, 0, 0])

    def test_delay_overlaps_fade(self):
        h = Harness()
        h.play([Step(0x7F, (5, 0, 0), 0, 100), Step(0x7F, (0, 0, 5), 0, 100)], 0xFF)
        h.run_until(0.050)
        self.assertEqual(h.c.target[0], [5, 0, 0])   # still holding step 0
        h.run_until(0.105)
        self.assertEqual(h.c.target[0], [0, 0, 5])

    def test_delay_timer_catches_up_after_stall(self):
        h = Harness()
        h.play([Step(0x7F, (0, 0, 0), 0, 1500), Step(0x7F, (0, 0, 0), 0, 1500)], 0xFF)
        h.run_until(0.001)
        self.assertGreater(h.c.step_delay, 1490)
        h.run_until(2.001)                  # one call two seconds later
        self.assertLess(h.c.step_delay, 1500)
        self.assertEqual(h.c.step_index, 0)  # step 1 loaded and finished delay -> wrapped

    def test_repeat_zero_ends_at_once(self):
        h = Harness()
        h.play([Step(0x7F, (255, 0, 0), 0, 0), Step(0x7F, (0, 255, 0), 0, 0)], 0)
        h.run_until(0.002)
        self.assertEqual(h.c.mode, SOLID)
        self.assertEqual(h.events[-1], "PP,0")

    def test_exclusive_bit_returns_to_saved_solid(self):
        h = Harness(Solid(127, (0, 0, 9)))
        h.play([Step(0x01, (0, 0, 0), 0, 0), Step(0x82, (255, 0, 0), 0, 1000)], 0xFF)
        h.run_until(0.5)
        self.assertEqual(h.c.target[1], [255, 0, 0])
        self.assertEqual(h.c.target[0], [0, 0, 9])   # unmasked -> saved solid, not off


if __name__ == "__main__":
    unittest.main()
