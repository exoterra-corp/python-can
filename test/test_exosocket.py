#!/usr/bin/env python

"""
Tests for the exosocket interface's multicast broadcast.

Every frame the bus sends to the emulator, or receives from it, is also broadcast on the multicast group in
the exoserial packet format (0xA or 0xB, then the 13 frame bytes), so the tools that follow the serial traffic
(the test server's CAN log, listener.py, the console's Serial Monitor) see the emulator's traffic too.

A real TCP server stands in for the emulator and a real multicast listener on loopback receives the
broadcast. The ports are chosen by the operating system.
"""

import socket
import struct
import threading
import unittest
from unittest import mock

from can import Message
from can.interfaces.exosocket import exosocket_can

SENT = 0xA
RECEIVED = 0xB
GROUP = exosocket_can.MCAST_GROUP
# A frame as the emulator sends it: header 0xa8 | id bits, id, flags/length, 8 data bytes, crc16
RX_FRAME = bytes([0xA8 | 0x6, 0x01, 0x08]) + bytes(range(8)) + bytes([0x12, 0x34])


class FakeEmulator:
    """Accepts one connection, remembers what it is sent, and sends what it is told to."""

    def __init__(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.received = bytearray()
        self.connection = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self):
        self.connection, _ = self.server.accept()
        self._ready.set()

    def send(self, data):
        self._ready.wait(2)
        self.connection.sendall(data)

    def read(self, count):
        self._ready.wait(2)
        self.connection.settimeout(2)
        while len(self.received) < count:
            self.received.extend(self.connection.recv(count - len(self.received)))
        return bytes(self.received[:count])

    def close(self):
        for s in (self.connection, self.server):
            if s is not None:
                s.close()


def multicast_listener():
    """A UDP socket joined to the group on loopback, on a port chosen by the OS. Returns (socket, port)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("", 0))
    port = sock.getsockname()[1]
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, struct.pack("4s4s", socket.inet_aton(GROUP), socket.inet_aton("127.0.0.1")))
    sock.settimeout(2)
    return sock, port


class ExoSocketBroadcastTest(unittest.TestCase):
    def setUp(self):
        self.emulator = FakeEmulator()
        self.listener, self.mcast_port = multicast_listener()
        patches = [
            mock.patch.object(exosocket_can, "UDP_PORT", self.emulator.port),
            mock.patch.object(exosocket_can, "MCAST_PORT", self.mcast_port),
            mock.patch.object(exosocket_can.time, "sleep"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.bus = exosocket_can.ExoSocketBus("socket")
        self.addCleanup(self.emulator.close)
        self.addCleanup(self.listener.close)
        self.addCleanup(self.bus.sock.close)
        self.addCleanup(self.bus.shutdown)

    def test_a_sent_frame_is_broadcast_as_sent_to_the_device(self):
        self.bus.send(Message(arbitration_id=0x601, data=[1, 2, 3, 4, 5, 6, 7, 8], is_extended_id=False))
        on_the_link = self.emulator.read(13)
        packet, _ = self.listener.recvfrom(64)
        self.assertEqual(packet[0], SENT)
        self.assertEqual(len(packet), 14)
        self.assertEqual(packet[1:], on_the_link, "the broadcast carries the very bytes sent to the emulator")
        self.assertEqual(packet[1] & 0xF8, 0xA8)

    def test_a_received_frame_is_broadcast_as_received_from_the_device(self):
        self.emulator.send(RX_FRAME)
        msg, filtered = self.bus._recv_internal(0.1)
        self.assertFalse(filtered)
        self.assertEqual(msg.arbitration_id, 0x601)
        packet, _ = self.listener.recvfrom(64)
        self.assertEqual(packet[0], RECEIVED)
        self.assertEqual(packet[1:], RX_FRAME)

    def test_the_packets_are_what_the_test_server_log_reads(self):
        """The test server's CAN logger (src/can_log) expects 0xA/0xB + 13 bytes starting 0b10101xxx."""
        self.bus.send(Message(arbitration_id=0x601, data=[0] * 8, is_extended_id=False))
        self.emulator.send(RX_FRAME)
        self.bus._recv_internal(0.1)
        first, _ = self.listener.recvfrom(64)
        second, _ = self.listener.recvfrom(64)
        self.assertEqual([first[0], second[0]], [SENT, RECEIVED])
        for packet in (first, second):
            self.assertGreaterEqual(len(packet), 14)
            self.assertEqual(packet[1] & 0xF8, 0xA8)

    def test_a_broken_multicast_socket_does_not_stop_the_link(self):
        self.bus.mcast_sock.close()  # sendto on a closed socket raises OSError
        self.bus.send(Message(arbitration_id=0x601, data=[9] * 8, is_extended_id=False))
        self.assertEqual(len(self.emulator.read(13)), 13, "the frame still reached the emulator")
        self.assertIsNone(self.bus.mcast_sock, "the broadcast is switched off after the first failure")
        self.bus.send(Message(arbitration_id=0x601, data=[9] * 8, is_extended_id=False))  # no exception
        self.emulator.send(RX_FRAME)
        msg, _ = self.bus._recv_internal(0.1)
        self.assertEqual(msg.arbitration_id, 0x601)

    def test_shutdown_closes_the_broadcast_socket(self):
        self.bus.shutdown()
        self.assertIsNone(self.bus.mcast_sock)


class ExoSocketNoMulticastTest(unittest.TestCase):
    def test_a_machine_that_cannot_set_up_multicast_still_connects(self):
        emulator = FakeEmulator()
        self.addCleanup(emulator.close)
        real_socket = socket.socket

        def refuse_datagrams(family=-1, type=-1, proto=-1, *args, **kwargs):
            if type == socket.SOCK_DGRAM:
                raise OSError("no multicast here")
            return real_socket(family, type, proto, *args, **kwargs)

        with mock.patch.object(exosocket_can, "UDP_PORT", emulator.port), \
                mock.patch.object(exosocket_can.time, "sleep"), \
                mock.patch.object(exosocket_can.socket, "socket", side_effect=refuse_datagrams):
            bus = exosocket_can.ExoSocketBus("socket")
        self.addCleanup(bus.sock.close)
        self.assertIsNone(bus.mcast_sock)
        bus.send(Message(arbitration_id=0x601, data=[1] * 8, is_extended_id=False))
        self.assertEqual(len(emulator.read(13)), 13)


if __name__ == "__main__":
    unittest.main()
