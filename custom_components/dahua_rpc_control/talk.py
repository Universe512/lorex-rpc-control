"""Local RTSP adapter for cameras that reserve audio output during DESCRIBE."""
import asyncio
from contextlib import suppress
import logging
import re
import secrets
import struct
from time import monotonic
from urllib.parse import urlsplit

from .playback import Backchannel, PlaybackError

_LOGGER = logging.getLogger(__name__)
TALK_TRACK = "trackID=5"
TALK_SDP = ("m=audio 0 RTP/AVP 8\r\na=control:trackID=5\r\n"
            "a=rtpmap:8 PCMA/8000\r\na=sendonly\r\n")


class ReceiveOnly(Backchannel):
    # Even DESCRIBE must omit the ONVIF backchannel requirement.
    requirement = ""

    async def describe(self, subtype):
        self.uri = f"rtsp://{self.host}:554/cam/realmonitor?channel=1&subtype={subtype}"
        self.reader, self.writer = await asyncio.open_connection(self.host, 554)
        self.session = ""
        headers, sdp = await self._send("DESCRIBE", self.uri, "Accept: application/sdp\r\n")
        self.base = headers.get("content-base", self.uri).rstrip("/")
        address = urlsplit(self.base)
        if (address.scheme != "rtsp" or address.hostname != self.host or address.username is not None
                or address.port not in (None,554) or "\r" in self.base or "\n" in self.base):
            raise PlaybackError("Unexpected camera stream address")
        parts = []
        for track in re.split(r"(?m)^m=", sdp)[1:]:
            if not track.startswith(("video ", "audio ")) or "a=sendonly" in track:
                continue
            lines = track.splitlines()
            control = next((s for s in lines if re.fullmatch(r"a=control:trackID=[01]", s)), None)
            if not control:
                continue
            parts.extend(["m=" + lines[0], "c=IN IP4 0.0.0.0", control])
            parts.extend(s for s in lines if s.startswith(("a=rtpmap:", "a=fmtp:", "a=framerate:")))
            parts.append("a=recvonly")
        if not any(line.startswith("m=video ") for line in parts):
            raise PlaybackError("No camera video track")
        return ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Lorex\r\nt=0 0\r\na=control:*\r\n"
                + "\r\n".join(parts) + "\r\n")

    async def setup(self, track, channel):
        headers, _ = await self._send(
            "SETUP", self.base + "/" + track,
            self.session + f"Transport: RTP/AVP/TCP;unicast;interleaved={channel}-{channel+1}\r\n")
        self.session = "Session: " + headers["session"].split(";")[0] + "\r\n"
        return int(re.search(r"interleaved=(\d+)-", headers["transport"])[1])


def pcma(frame):
    """Strip RTP header, optional CSRCs, extension and padding. Accept only G.711 A-law."""
    if len(frame) < 12 or frame[0] >> 6 != 2 or frame[1] & 127 != 8:
        return b""
    pos = 12 + 4 * (frame[0] & 15)
    if frame[0] & 16:
        if len(frame) < pos + 4:
            return b""
        pos += 4 + 4 * int.from_bytes(frame[pos+2:pos+4], "big")
    end = len(frame) - (frame[-1] if frame[0] & 32 else 0)
    return frame[pos:end] if 0 < end - pos <= 4096 else b""


async def send_voice(bridge, queue):
    """Consume short-lived audio from one local talk session. Never record or replay."""
    camera = bridge.camera
    speaker = Backchannel(camera)
    bridge.report("Microphone packets received")
    try:
        async with asyncio.timeout(8):
            speaker.reader, speaker.writer = await asyncio.open_connection(speaker.host, 554)
            channel = await speaker._open()
        start, seq, stamp, source = monotonic(), 0, secrets.randbits(31), secrets.randbits(32)
        buf = bytearray()
        signal = False
        while True:
            try:
                data = await asyncio.wait_for(queue.get(), timeout=1.5)
            except TimeoutError:
                bridge.report("Talk ended, voice sent" if signal else "No voice level detected")
                return
            buf.extend(data)
            while len(buf) >= 160:
                chunk = bytes(buf[:160])
                del buf[:160]
                if not signal and any(((b ^ 0x55) & 127) > 28 for b in chunk):
                    signal = True
                # Reframe as the same 20 ms packets used by direct warning playback.
                due = start + seq * .02
                if monotonic() - due > .1:
                    start = monotonic() - seq * .02
                await asyncio.sleep(max(0, due - monotonic()))
                header = struct.pack("!BBHII", 128, 136 if not seq else 8,
                                     (seq + 1) & 65535, (stamp + seq*160) & 0xffffffff, source)
                speaker.writer.write(struct.pack("!BBH", 36, channel, 172) + header + chunk)
                async with asyncio.timeout(2):
                    await speaker.writer.drain()
                bridge.report("Voice sent to camera" if signal else "Audio arriving, no voice level")
                seq += 1
    except Exception as exc:
        if hasattr(speaker, "writer"):
            speaker.writer.close()
            speaker.session = None
        bridge.report("Speaker connection failed")
        _LOGGER.warning("Direct talk failed (%s)", type(exc).__name__)
        # Do not loop through authentication attempts while the microphone stays open.
        while True:
            try:
                await asyncio.wait_for(queue.get(), timeout=1.5)
            except TimeoutError:
                return
    finally:
        if hasattr(speaker, "writer"):
            if getattr(speaker, "session", None):
                with suppress(Exception):
                    async with asyncio.timeout(1):
                        await speaker._send("TEARDOWN", speaker.uri, speaker.session)
            speaker.writer.close()


class SplitTalk:
    """One credential-free, token-protected loopback source per opted-in camera."""
    def __init__(self, camera, subtype, report):
        self.camera = camera
        self.subtype = subtype
        self.report = report
        self.clients = set()
        self.server = None
        self.source = None
        self.talker = None
        self.description = None
        self.description_time = 0

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=16384)
        port = self.server.sockets[0].getsockname()[1]
        self.source = f"rtsp://127.0.0.1:{port}/{secrets.token_urlsafe(32)}"

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        clients = list(self.clients)
        for task in clients:
            task.cancel()
        await asyncio.gather(*clients, return_exceptions=True)

    async def _client(self, reader, writer):
        if len(self.clients) >= 8 or not self.server.is_serving():
            writer.close()
            return
        task = asyncio.current_task()
        self.clients.add(task)
        session = Session(self, reader, writer)
        try:
            await session.run()
        except (OSError, EOFError, TimeoutError, ValueError, asyncio.LimitOverrunError):
            pass
        except Exception as exc:
            _LOGGER.warning("Local camera connection failed (%s)", type(exc).__name__)
        finally:
            await session.close()
            self.clients.discard(task)


class Session:
    def __init__(self, bridge, reader, writer):
        self.bridge = bridge
        self.reader, self.writer = reader, writer
        self.session = secrets.token_hex(8)
        self.channels = {}
        self.mic = None
        self.stream = None
        self.pump = None
        self.voice = None
        self.queue = asyncio.Queue(maxsize=25)
        self.playing = False
        self.described = False
        self.can_talk = False

    async def close(self):
        self.writer.close()
        if self.stream and hasattr(self.stream,"writer"):
            self.stream.writer.close()
        for task in (self.voice, self.pump):
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        if self.bridge.talker is self:
            self.bridge.talker = None

    async def _receive(self):
        if self.stream is None:
            self.stream = ReceiveOnly(self.bridge.camera)
            async with asyncio.timeout(8):
                self.bridge.description = await self.stream.describe(self.bridge.subtype)
            self.bridge.description_time = monotonic()

    async def _forward(self):
        """Map the camera's negotiated interleaved channels to the requested ones."""
        r = self.stream.reader
        try:
            while True:
                async with asyncio.timeout(15):
                    if await r.readexactly(1) != b"$":
                        headers = await r.readuntil(b"\r\n\r\n")
                        size = re.search(rb"(?i)Content-Length:\s*(\d+)", headers)
                        if size:
                            n = int(size[1])
                            if n > 65536:
                                return
                            await r.readexactly(n)
                        continue
                    ch, size = struct.unpack("!BH", await r.readexactly(3))
                    frame = await r.readexactly(size)
                    if ch in self.channels:
                        self.writer.write(struct.pack("!BBH", 36, self.channels[ch], size) + frame)
                        await self.writer.drain()
        finally:
            self.writer.close()

    async def _reply(self, seq, extra="", body="", status="200 OK"):
        packet = (f"RTSP/1.0 {status}\r\nCSeq: {seq}\r\n{extra}"
                  f"Content-Length: {len(body.encode())}\r\n\r\n{body}")
        self.writer.write(packet.encode())
        await self.writer.drain()

    def _talk(self, frame):
        data = pcma(frame)
        if not data:
            self.bridge.report("Unsupported microphone packet")
            return
        if not self.voice or self.voice.done():
            if self.bridge.talker not in (None, self) and self.bridge.talker.voice and not self.bridge.talker.voice.done():
                return
            self.bridge.talker = self
            self.voice = asyncio.create_task(send_voice(self.bridge, self.queue))
        if self.queue.full():
            self.queue.get_nowait()
        self.queue.put_nowait(data)

    async def run(self):
        root = self.bridge.source
        sess = f"Session: {self.session};timeout=60\r\n"
        while True:
            async with asyncio.timeout(75 if self.playing else 12):
                first = await self.reader.readexactly(1)
                if first == b"$":
                    channel, n = struct.unpack("!BH", await self.reader.readexactly(3))
                    payload = await self.reader.readexactly(n)
                    if self.playing and channel == self.mic:
                        self._talk(payload)
                    continue
                data = first + await self.reader.readuntil(b"\r\n\r\n")
                line, *fields = data.decode("latin1").split("\r\n")
                method, url, _ = line.split()
                headers = {k.lower():v.strip() for k,v in
                           (f.split(":",1) for f in fields if ":" in f)}
                seq = int(headers["cseq"])
                n = int(headers.get("content-length",0))
                if n < 0 or n > 16384:
                    return
                await self.reader.readexactly(n)
            if method == "OPTIONS" and url == "*":
                url = root
            if url.rstrip("/") != root and not (method == "SETUP" and url.startswith(root + "/")):
                await self._reply(seq, status="404 Not Found")
                return
            if method == "DESCRIBE" and not self.described:
                self.can_talk = "backchannel" in headers.get("require","").lower()
                if not self.bridge.description or monotonic() - self.bridge.description_time > 300:
                    await self._receive()
                body = self.bridge.description + (TALK_SDP if self.can_talk else "")
                await self._reply(seq, f"Content-Base: {root}/\r\nContent-Type: application/sdp\r\n",body)
                self.described = True
            elif method == "SETUP" and self.described and not self.playing:
                track = url[len(root)+1:]
                transport = headers.get("transport","")
                match = re.search(r"interleaved=(\d+)-(\d+)", transport)
                if not match or "TCP" not in transport.upper() or int(match[2]) > 255 or int(match[2]) != int(match[1])+1:
                    await self._reply(seq,status="461 Unsupported Transport")
                    return
                ch = int(match[1])
                if track == TALK_TRACK and self.can_talk:
                    self.mic = ch
                elif track in ("trackID=0","trackID=1"):
                    await self._receive()
                    async with asyncio.timeout(6):
                        actual = await self.stream.setup(track,ch)
                    self.channels.update({actual:ch, actual+1:ch+1})
                else:
                    await self._reply(seq,status="404 Not Found")
                    return
                await self._reply(seq,sess+f"Transport: RTP/AVP/TCP;unicast;interleaved={ch}-{ch+1}\r\n")
            elif method == "PLAY" and (self.channels or self.mic is not None):
                if self.channels and not self.pump:
                    async with asyncio.timeout(6):
                        await self.stream._send("PLAY",self.stream.uri,self.stream.session+"Range: npt=0.000-\r\n")
                if self.mic is not None:
                    self.bridge.report("Talk connected, waiting for microphone")
                self.playing = True
                await self._reply(seq,sess)
                if self.channels and not self.pump:
                    self.pump = asyncio.create_task(self._forward())
            elif method in ("OPTIONS","GET_PARAMETER"):
                if self.pump and not self.pump.done():
                    self.stream.sequence += 1
                    self.stream.writer.write((f"OPTIONS {self.stream.uri} RTSP/1.0\r\n"
                                              f"CSeq: {self.stream.sequence}\r\n{self.stream.session}\r\n").encode())
                    await self.stream.writer.drain()
                await self._reply(seq,sess+"Public: DESCRIBE, SETUP, PLAY, GET_PARAMETER, OPTIONS, TEARDOWN\r\n")
            elif method == "TEARDOWN":
                await self._reply(seq,sess)
                return
            else:
                await self._reply(seq,status="405 Method Not Allowed")
                return
