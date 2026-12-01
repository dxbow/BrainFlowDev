"""BLE transport to the official BrainFlow Cyton Daisy Wi-Fi decoder.

No EEG values are decoded or scaled here. Complete OpenBCI packet pairs are
validated and forwarded unchanged over loopback TCP. HTTP listens on 127.0.0.1
port 80 because BrainFlow 5.23.0 hardcodes that control port.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import queue
import socket
import threading
import time

SERVICE_UUID = "ad0e0001-8b3d-4f54-a687-18e445aa0010"
CONTROL_UUID = "ad0e0002-8b3d-4f54-a687-18e445aa0010"
DATA_UUID = "ad0e0003-8b3d-4f54-a687-18e445aa0010"
DEVICE_NAME = "EEG_BrainFlow_BLE"
PAIR_BYTES = 66
MAX_PAIRS_PER_NOTIFY = 3


class BLETransportError(RuntimeError):
    pass


class _LoopbackServer(ThreadingHTTPServer):
    # Windows SO_REUSEADDR can permit two listening HTTP servers on the same
    # address. Explicit exclusive binding prevents commands reaching the wrong
    # session and ensures an occupied port is a visible startup failure.
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class PairValidator:
    """Validate transport framing/continuity without interpreting ADC values."""
    def __init__(self):
        self.previous = None

    def check(self, value):
        value = bytes(value)
        if not 1 <= len(value) // PAIR_BYTES <= MAX_PAIRS_PER_NOTIFY or len(value) % PAIR_BYTES:
            raise BLETransportError("invalid BLE OpenBCI notification length")
        previous = self.previous
        for offset in range(0, len(value), PAIR_BYTES):
            if (value[offset] != 0xa0 or value[offset + 33] != 0xa0
                    or value[offset + 32] != 0xc0 or value[offset + 65] != 0xc0
                    or value[offset + 1] != value[offset + 34]):
                raise BLETransportError("invalid BLE OpenBCI 16-channel packet pair")
            current = value[offset + 1]
            if previous is None:
                if current != 0:
                    raise BLETransportError("BLE stream did not start at sample ID zero")
            elif (current - previous) % 256 != 1:
                raise BLETransportError("BLE sample ID gap, duplicate or reordered notification")
            previous = current
        self.previous = previous
        return value


class BLEBridge:
    def __init__(self, address, *, timeout=15, queue_capacity=250,
                 _client_factory=None):
        if not address:
            raise ValueError("ble_address is required; use tools/connection.py scan-ble")
        self.address = address
        self.timeout = timeout
        self._client_factory = _client_factory
        self._loop = None
        self._client = None
        self._command_lock = None
        self._sequence = 0
        self._queue = queue.Queue(maxsize=queue_capacity)
        self._validator = PairValidator()
        self._forwarding = threading.Event()
        self._closed = threading.Event()
        self._error_lock = threading.Lock()
        self._error = None
        self._tcp = None
        self._http = None
        self._http_thread = self._radio_thread = self._writer_thread = None
        self._closing = False
        self.last_device_status = None
        self.sample_rate_hz = None
        self.forwarded_pairs = 0
        self.tcp_port = None

    @property
    def error(self):
        with self._error_lock:
            return self._error

    def _fail(self, error):
        with self._error_lock:
            if self._error is None:
                self._error = BLETransportError(str(error))
        self._forwarding.clear()

    def check(self):
        if self.error is not None:
            raise self.error

    def _call(self, coroutine, timeout=8):
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError as error:
            future.cancel()
            self._fail("BLE command timed out")
            raise BLETransportError("BLE command timed out") from error

    async def _connect(self):
        if self._client_factory is None:
            from bleak import BleakClient
            factory = BleakClient
        else:
            factory = self._client_factory
        self._command_lock = asyncio.Lock()
        self._client = factory(self.address, timeout=self.timeout,
                               disconnected_callback=self._disconnected)
        await self._client.connect()
        await self._client.start_notify(DATA_UUID, self._notification)
        reply = await self._command("?")
        status = reply["status"]
        if status.get("ble_protocol") != 1:
            raise BLETransportError("board does not run the three-transport BLE firmware")
        if status.get("ble_mtu", 0) < 69:
            raise BLETransportError("BLE negotiated MTU must be >=69; update adapter/driver")
        if status.get("active_link") != "idle":
            raise BLETransportError("board already streaming; stop its current owner first")
        if status.get("fault_latched") or not status.get("hardware_ready"):
            raise BLETransportError("board not ready; inspect status before deliberately resetting: "
                                    + json.dumps(status))
        rate = status.get("ble_effective_rate_hz")
        if type(rate) is not int or rate not in (125, 250):
            raise BLETransportError(f"invalid BLE effective sample rate: {rate!r}")
        self.sample_rate_hz = rate

    def _disconnected(self, _client):
        if not self._closing:
            self._fail("BLE disconnected; session stopped, no automatic data filling")

    async def _command(self, command):
        async with self._command_lock:
            self._sequence = self._sequence % 999999 + 1
            request_id = str(self._sequence)
            await self._client.write_gatt_char(
                CONTROL_UUID, f"{request_id}|{command}".encode("ascii"), response=True)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                raw = await self._client.read_gatt_char(CONTROL_UUID, use_cached=False)
                try:
                    reply = json.loads(bytes(raw))
                except (ValueError, UnicodeDecodeError):
                    reply = {}
                if reply.get("id") == request_id:
                    if "status" in reply:
                        self.last_device_status = reply["status"]
                    if not reply.get("ok"):
                        raise BLETransportError("board rejected BLE command: " + str(reply))
                    return reply
                await asyncio.sleep(0.01)
            raise BLETransportError("board did not acknowledge BLE command " + command)

    def _notification(self, _sender, value):
        if not self._forwarding.is_set() or self.error is not None:
            return
        try:
            payload = self._validator.check(value)
            self._queue.put_nowait((time.monotonic(), payload))
        except (BLETransportError, queue.Full) as error:
            self._fail(error if not isinstance(error, queue.Full) else "BLE receive queue full")

    def _write_loop(self):
        while not self._closed.is_set():
            try:
                created, payload = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                if self.error is not None:
                    continue
                if time.monotonic() - created > 1:
                    raise BLETransportError("BLE-to-BrainFlow forwarding backlog exceeds 1 second")
                if self._tcp is None:
                    raise BLETransportError("BrainFlow TCP connection missing")
                self._tcp.sendall(payload)
                self.forwarded_pairs += len(payload) // PAIR_BYTES
            except Exception as error:
                self._fail(error)
            finally:
                self._queue.task_done()

    def _start_stream(self):
        self.check()
        if self._forwarding.is_set():
            raise BLETransportError("BLE stream already running")
        if self._tcp is None:
            raise BLETransportError("BrainFlow TCP connection not configured")
        if not self._queue.empty():
            raise BLETransportError("previous BLE queue not drained")
        self._validator = PairValidator()
        self._forwarding.set()
        try:
            self._call(self._command("b"))
        except Exception:
            self._forwarding.clear()
            raise

    def _stop_stream(self):
        # Stop on the board before gating callbacks; acknowledgements arrive
        # after generation changes. Radio notifications already in flight may
        # still arrive at the boundary; timestamps are never reconstructed.
        try:
            self._call(self._command("s"))
        finally:
            self._forwarding.clear()
        deadline = time.monotonic() + 2
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.005)
        if self._queue.unfinished_tasks:
            self._fail("BLE queue did not drain on stop")
        self.check()

    def start(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def reply(self, value, code=200):
                payload = json.dumps(value).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                try:
                    if self.path == "/board":
                        owner.check()
                        self.reply({"board_connected": True, "num_channels": 16,
                                    "board_type": "daisy"})
                    elif self.path == "/stream/start":
                        owner._start_stream()
                        self.reply({"streaming": True})
                    elif self.path == "/stream/stop":
                        owner._stop_stream()
                        self.reply({"streaming": False})
                    else:
                        self.reply({"error": "unknown endpoint"}, 404)
                except Exception as error:
                    owner._fail(error)
                    self.reply({"error": str(error)}, 503)

            def do_POST(self):
                try:
                    owner.check()
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 1024:
                        raise BLETransportError("invalid HTTP body size")
                    body = json.loads(self.rfile.read(length))
                    if self.path == "/tcp":
                        if body.get("ip") != "127.0.0.1" or body.get("output") != "raw":
                            raise BLETransportError("bridge accepts loopback raw TCP only")
                        if owner._tcp is not None:
                            raise BLETransportError("TCP already connected")
                        owner._tcp = socket.create_connection(
                            ("127.0.0.1", int(body["port"])), timeout=2)
                        owner._tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        owner._tcp.settimeout(0.5)
                        self.reply({"connected": True})
                    elif self.path == "/command":
                        if body.get("command") not in ("d", "~4", "~6", "~~", "v"):
                            raise BLETransportError("unsupported BrainFlow bridge command")
                        self.reply(owner._call(owner._command(body["command"])))
                    else:
                        self.reply({"error": "unknown endpoint"}, 404)
                except Exception as error:
                    owner._fail(error)
                    self.reply({"error": str(error)}, 503)

        try:
            self._http = _LoopbackServer(("127.0.0.1", 80), Handler)
            self._http.daemon_threads = True
            # Reserve an available native-driver TCP port. The native driver
            # binds it after this temporary socket closes; a race fails clearly.
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                self.tcp_port = sock.getsockname()[1]
            self._loop = asyncio.new_event_loop()
            self._radio_thread = threading.Thread(target=self._loop.run_forever,
                                                   name="EEG-BLE-radio", daemon=True)
            self._radio_thread.start()
            self._call(self._connect(), self.timeout + 8)
            self._http_thread = threading.Thread(target=self._http.serve_forever,
                                                  name="EEG-BLE-http", daemon=True)
            self._writer_thread = threading.Thread(target=self._write_loop,
                                                    name="EEG-BLE-forward", daemon=True)
            self._http_thread.start()
            self._writer_thread.start()
            return self
        except Exception:
            self.close()
            raise

    async def _disconnect(self):
        if self._client is not None and self._client.is_connected:
            try:
                await self._command("s")
            finally:
                await self._client.disconnect()

    def close(self):
        if self._closed.is_set():
            return
        self._closing = True
        cleanup_errors = []
        if self._loop is not None and self._loop.is_running():
            try:
                self._call(self._disconnect(), 7)
            except Exception as error:
                cleanup_errors.append(str(error))
        self._forwarding.clear()
        self._closed.set()
        if self._http is not None:
            if self._http_thread is not None:
                self._http.shutdown()
                self._http_thread.join(2)
            self._http.server_close()
        if self._writer_thread is not None:
            self._writer_thread.join(2)
        if self._tcp is not None:
            self._tcp.close()
        if self._loop is not None:
            if self._loop.is_running():
                self._loop.call_soon_threadsafe(self._loop.stop)
                self._radio_thread.join(2)
            self._loop.close()
        if cleanup_errors:
            self._fail("BLE cleanup: " + "; ".join(cleanup_errors))
