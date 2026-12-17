"""Local recordings and single-use ONVIF backchannel sessions."""
import asyncio
from pathlib import Path
import re
import secrets
import struct
from urllib import request
from urllib.parse import urlsplit

PRESETS = (
    "Audio check", "Delivery", "Private property", "Video recording",
    "Under surveillance", "No trespassing", "Burglar siren", "Fire alarm",
)
MAX_BYTES = 16 * 1024 * 1024
MAX_SECONDS = 60
FORMATS = {".wav": "wav", ".mp3": "mp3", ".ogg": "ogg", ".flac": "flac"}


class PlaybackError(Exception):
    """Safe, credential-free message for the user."""


def recordings(folder):
    files = {name: Path(__file__).parent / "recordings" / (name + ".wav") for name in PRESETS}
    if folder is not None:
        root = Path(folder) / "lorex"
        if root.is_dir() and not root.is_symlink():
            for path in sorted(root.iterdir()):
                if (path.suffix.lower() in FORMATS and not path.name.startswith(".")
                        and not path.is_symlink() and path.is_file()):
                    files[path.name] = path
    return files


def read_clip(folder, name):
    path = recordings(folder).get(name)
    if not path or path.is_symlink():
        raise PlaybackError("Choose a preset or a recording from My media / lorex")
    with path.open("rb") as file:
        data = file.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise PlaybackError("Choose a nonempty recording of up to 16 MB")
    return FORMATS[path.suffix.lower()], data


async def convert(fmt, data, volume):
    """Restrict decoding to the supplied audio bytes. Never open user URLs."""
    if fmt not in FORMATS.values() or not 0 < volume <= 1:
        raise PlaybackError("Choose a supported file and a nonzero volume")
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe",
        "-f", fmt, "-i", "pipe:0", "-map", "0:a:0", "-vn",
        "-t", str(MAX_SECONDS + 1), "-ac", "1", "-ar", "8000",
        "-af", f"volume={volume:.5f}", "-f", "alaw", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(15):
            result, _ = await process.communicate(data)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode or not result:
        raise PlaybackError("Cannot decode this recording")
    if len(result) > MAX_SECONDS * 8000:
        raise PlaybackError("Choose a recording up to 60 seconds long")
    return result


class Backchannel:
    requirement = "Require: www.onvif.org/ver20/backchannel\r\n"

    def __init__(self, camera):
        self.host = urlsplit(camera.url).hostname
        self.uri = (f"rtsp://{self.host}:554/cam/realmonitor?"
                    "channel=1&subtype=0&unicast=true&proto=Onvif")
        self.camera = camera
        self.digest = request.HTTPDigestAuthHandler()
        self.params = None
        self.sequence = 0

    async def _response(self):
        while True:
            lead = await self.reader.readexactly(1)
            if lead != b"$":
                break
            _, size = struct.unpack("!BH", await self.reader.readexactly(3))
            await self.reader.readexactly(size)
        status = (lead + await self.reader.readline()).split()
        if len(status) < 2 or status[0] != b"RTSP/1.0":
            raise PlaybackError("Invalid response from the camera speaker")
        headers = {}
        for _ in range(60):
            line = (await self.reader.readline()).strip()
            if not line:
                break
            key, value = line.decode("latin1").split(":", 1)
            headers[key.lower()] = value.strip()
        size = int(headers.get("content-length", "0"))
        if not 0 <= size <= 65536:
            raise PlaybackError("Invalid camera description")
        body = await self.reader.readexactly(size)
        return int(status[1]), headers, body.decode("utf8", "replace")

    async def _send(self, method, url, extra=""):
        for _ in range(2):
            self.sequence += 1
            auth = ""
            if self.params:
                req = request.Request(url, method=method)
                req.selector = url
                token = self.digest.get_authorization(req, self.params)
                if not token:
                    raise PlaybackError("Camera audio authentication unavailable")
                auth = "Authorization: Digest " + token + "\r\n"
            packet = (f"{method} {url} RTSP/1.0\r\nCSeq: {self.sequence}\r\n"
                      f"{self.requirement}"
                      f"{extra}{auth}\r\n")
            self.writer.write(packet.encode())
            await self.writer.drain()
            code, headers, body = await self._response()
            if code == 200:
                return headers, body
            challenge = headers.get("www-authenticate", "")
            if (method != "DESCRIBE" or code != 401 or self.params
                    or not challenge.lower().startswith("digest ")):
                raise PlaybackError(f"Camera refused speaker connection ({code})")
            self.params = request.parse_keqv_list(request.parse_http_list(challenge[7:]))
            self.digest.add_password(self.params["realm"], self.uri,
                                     self.camera.username, self.camera.password)
        raise PlaybackError("Camera audio authentication failed")

    async def _open(self):
        headers, sdp = await self._send("DESCRIBE", self.uri, "Accept: application/sdp\r\n")
        tracks = [part for part in re.split(r"(?m)^m=", sdp)
                  if part.startswith("audio ") and "a=sendonly" in part
                  and "a=rtpmap:8 PCMA/8000" in part]
        match = re.search(r"a=control:(trackID=\d+)", tracks[0]) if len(tracks) == 1 else None
        base = headers.get("content-base", self.uri).rstrip("/")
        if not match or urlsplit(base).hostname != self.host or "\r" in base or "\n" in base:
            raise PlaybackError("Compatible camera speaker track unavailable")
        headers, _ = await self._send("SETUP", base + "/" + match[1],
                                     "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
        self.session = "Session: " + headers["session"].split(";")[0] + "\r\n"
        channel = int(re.search(r"interleaved=(\d+)-", headers["transport"])[1])
        await self._send("PLAY", self.uri, self.session + "Range: npt=0.000-\r\n")
        return channel

    async def play(self, audio):
        self.session = None
        async with asyncio.timeout(5):
            self.reader, self.writer = await asyncio.open_connection(self.host, 554)
        try:
            async with asyncio.timeout(12):
                channel = await self._open()
            source, stamp = secrets.randbits(32), secrets.randbits(31)
            samples = b"\xd5"*2400 + audio + b"\xd5"*1600
            loop = asyncio.get_running_loop()
            start = loop.time()
            for i in range(0, len(samples), 160):
                header = struct.pack("!BBHII", 128, 136 if not i else 8,
                                     1+i//160, stamp+i, source)
                frame = header + samples[i:i+160].ljust(160, b"\xd5")
                await asyncio.sleep(max(0, start + i/8000 - loop.time()))
                self.writer.write(struct.pack("!BBH", 36, channel, len(frame)) + frame)
                async with asyncio.timeout(2):
                    await self.writer.drain()
            await asyncio.sleep(.45)
        finally:
            try:
                if self.session:
                    async with asyncio.timeout(2):
                        await self._send("TEARDOWN", self.uri, self.session)
            except Exception:
                pass  # Closing this dedicated connection also releases the track.
            finally:
                self.writer.close()
