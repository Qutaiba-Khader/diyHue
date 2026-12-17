"""The priority every frame to a board carries (hue_strips.ddp_header, 2026-12-18): 10, in the DDP timecode.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_hue_strips_frame_prio
"""
import unittest

from test_hue_strips_tv_spec import hs  # noqa: E402


class Sock:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((bytes(data), addr))


def board_reads(packet):
    """What the boards' firmware reads from a DDP packet (UDPReceiver::handleDdp, FrameOwner::fromTimecode):
    (header bytes, data type, data length, priority or None)."""
    hdr = 14 if packet[0] & 0x10 else 10
    prio = None
    if hdr == 14 and packet[10] == ord("P") and packet[13] == ord("R") and packet[11] <= 20 \
            and packet[12] == (~packet[11] & 0xFF):
        prio = packet[11]
    return hdr, packet[2], (packet[8] << 8) | packet[9], prio


class FramePrio(unittest.TestCase):
    def strip(self, leds16, gradient=0):
        s = hs.Strip("Wall", "LCX004", 0, ("127.0.0.1", 9), 3, [[0], [1], [2], [0]])
        s.sock = Sock()
        s.leds16 = leds16
        s.gradient_leds = gradient
        s.points = [[200.0, 100.0, 50.0], [10.0, 20.0, 30.0], [255.0, 255.0, 255.0]]
        s.seen = 3
        return s

    def test_the_number_is_10(self):
        self.assertEqual(hs.FRAME_PRIO, 10)

    def test_16_bit_frame_carries_it(self):
        s = self.strip(True)
        s.push()
        (p, addr), = s.sock.sent
        self.assertEqual(addr, ("127.0.0.1", 9))
        self.assertEqual(board_reads(p), (14, 0x0C, 4 * 6, 10))
        self.assertEqual(p[0] & 0xC1, 0x41)                       # version 1, PUSH: one whole frame
        self.assertEqual(len(p), 14 + 4 * 6)
        self.assertEqual(p[14:20], bytes([0xC8, 0xC8, 0x64, 0x64, 0x32, 0x32]))   # LED 0 = 200, 100, 50 at 16 bits, right after the header

    def test_8_bit_frame_carries_it(self):
        s = self.strip(False)
        s.push()
        (p, _), = s.sock.sent
        self.assertEqual(board_reads(p), (14, 0x01, 4 * 3, 10))
        self.assertEqual(p[14:17], bytes([200, 100, 50]))

    def test_gradient_frame_carries_it(self):
        s = self.strip(True, gradient=5)
        s.push()
        (p, _), = s.sock.sent
        self.assertEqual(board_reads(p), (14, 0x0C, 5 * 6, 10))

    def test_every_frame_has_a_sequence_1_to_15(self):
        s = self.strip(True)
        seqs = []
        for _ in range(40):
            s.push()
            seqs.append(s.sock.sent[-1][0][1])
        self.assertTrue(all(1 <= q <= 15 for q in seqs))
        self.assertEqual(board_reads(s.sock.sent[-1][0])[3], 10)

    def test_header_for_another_number(self):
        h = hs.ddp_header(3, True, 702, prio=20)
        self.assertEqual(board_reads(h + bytes(702)), (14, 0x0C, 702, 20))
        self.assertEqual(h[1], 3)


if __name__ == "__main__":
    unittest.main()
