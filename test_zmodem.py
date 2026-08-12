"""Tests for the Zmodem implementation in ssh_client.py.

Loopback tests wire our sender to our receiver in-memory; they verify framing
round-trips but CANNOT catch protocol-convention bugs (both ends would share
the same mistake). The lrzsz integration tests run real `sz`/`rz` inside WSL
and are the authoritative interop check — they are skipped when WSL or lrzsz
is unavailable.

Run:  python -m unittest test_zmodem.py
"""
import hashlib
import os
import queue
import socket
import subprocess
import tempfile
import threading
import unittest

import ssh_client as sc


class _PairChan:
    """In-memory duplex channel; two instances cross-linked via .peer."""

    def __init__(self):
        self.rq = queue.Queue()
        self.peer = None
        self.buf = b""
        self.timeout = None

    def settimeout(self, t):
        self.timeout = t

    def sendall(self, data):
        self.peer.rq.put(bytes(data))

    def recv(self, n):
        if not self.buf:
            try:
                self.buf = self.rq.get(timeout=self.timeout)
            except queue.Empty:
                raise socket.timeout()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv_ready(self):
        return bool(self.buf) or not self.rq.empty()


class _ProcChan:
    """Wrap a subprocess's stdio as a paramiko-channel-like object."""

    def __init__(self, argv):
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0)
        self.rq = queue.Queue()
        self.buf = b""
        self.timeout = None
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        while True:
            data = self.proc.stdout.read(4096)
            if not data:
                self.rq.put(b"")
                return
            self.rq.put(data)

    def settimeout(self, t):
        self.timeout = t

    def sendall(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def recv(self, n):
        if not self.buf:
            try:
                chunk = self.rq.get(timeout=self.timeout)
            except queue.Empty:
                raise socket.timeout()
            if chunk == b"":
                return b""
            self.buf = chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv_ready(self):
        return bool(self.buf) or not self.rq.empty()

    def close(self):
        try:
            self.proc.kill()
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc.wait(timeout=5)
        except Exception:
            pass


def _wsl_has_lrzsz() -> bool:
    try:
        r = subprocess.run(["wsl", "-e", "sh", "-c", "which sz rz"],
                           capture_output=True, timeout=20)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class CrcConventionTest(unittest.TestCase):
    """Pin wire-level CRC values observed from lrzsz 0.12.21."""

    def test_zrqinit_crc(self):
        # sz emits: **\x18B00000000000000
        self.assertEqual(sc._crc16_final(bytes(5)), 0x0000)

    def test_zrinit_crc(self):
        # rz emits: **\x18B0100000023be50
        self.assertEqual(sc._crc16_final(bytes([1, 0, 0, 0, 0x23])), 0xBE50)


class LoopbackTest(unittest.TestCase):

    def _run(self, payload: bytes, crc16: bool = False):
        a, b = _PairChan(), _PairChan()
        a.peer, b.peer = b, a
        src = tempfile.NamedTemporaryFile(delete=False, suffix=".bin")
        src.write(payload)
        src.close()
        dst = os.path.join(tempfile.mkdtemp(), "out.bin")

        rx = sc.Zmodem(a, on_file=lambda name, size: dst)
        if crc16:
            rx._RXFLAGS = bytes([0, 0, 0, sc._CANFDX | sc._CANOVIO])
        tx = sc.Zmodem(b)

        results, errors = {}, []

        def recv_side():
            try:
                results["files"] = rx.receive()
            except Exception as e:
                errors.append(repr(e))

        def send_side():
            try:
                tx.send(src.name)
            except Exception as e:
                errors.append(repr(e))

        t1 = threading.Thread(target=recv_side)
        t2 = threading.Thread(target=send_side)
        t1.start(); t2.start()
        t1.join(30); t2.join(30)

        self.assertEqual(errors, [])
        self.assertEqual(len(results["files"]), 1)
        with open(dst, "rb") as f:
            self.assertEqual(f.read(), payload)
        os.unlink(src.name)
        os.unlink(dst)

    def test_random_crc32(self):
        self._run(os.urandom(300_001))

    def test_empty_file(self):
        self._run(b"")

    def test_multiple_of_1024(self):
        self._run(b"A" * 4096)

    def test_escape_heavy(self):
        self._run(b"\x18\x11\x13\x10\x90\x91\x93@\r" * 5000)

    def test_random_crc16(self):
        self._run(os.urandom(123_457), crc16=True)


@unittest.skipUnless(_wsl_has_lrzsz(), "WSL with lrzsz not available")
class LrzszInteropTest(unittest.TestCase):

    def test_receive_from_real_sz(self):
        subprocess.run(["wsl", "sh", "-c",
                        "head -c 200000 /dev/urandom > /tmp/zmtest_dl.bin"],
                       check=True)
        want = subprocess.run(["wsl", "sh", "-c", "md5sum /tmp/zmtest_dl.bin"],
                              capture_output=True, text=True).stdout.split()[0]
        chan = _ProcChan(["wsl", "sz", "/tmp/zmtest_dl.bin"])
        try:
            dst = os.path.join(tempfile.mkdtemp(), "zmtest_dl.bin")
            zm = sc.Zmodem(chan, on_file=lambda name, size: dst)
            files = zm.receive()
            self.assertEqual(len(files), 1)
            with open(dst, "rb") as f:
                self.assertEqual(hashlib.md5(f.read()).hexdigest(), want)
        finally:
            chan.close()

    def test_send_to_real_rz(self):
        payload = os.urandom(150_000)
        src = tempfile.NamedTemporaryFile(delete=False, suffix=".bin")
        src.write(payload)
        src.close()
        subprocess.run(["wsl", "sh", "-c",
                        "rm -rf /tmp/zmrx && mkdir -p /tmp/zmrx"], check=True)
        chan = _ProcChan(["wsl", "sh", "-c", "cd /tmp/zmrx && rz"])
        try:
            zm = sc.Zmodem(chan)
            name, size = zm.send(src.name)
            self.assertEqual(size, len(payload))
            got = subprocess.run(
                ["wsl", "sh", "-c", f"md5sum /tmp/zmrx/{name}"],
                capture_output=True, text=True).stdout.split()
            self.assertTrue(got)
            self.assertEqual(got[0], hashlib.md5(payload).hexdigest())
        finally:
            chan.close()
            os.unlink(src.name)


if __name__ == "__main__":
    unittest.main()
