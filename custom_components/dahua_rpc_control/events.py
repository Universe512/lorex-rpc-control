"""Share the existing CGI stream between output polling and smart sensors."""
import asyncio
import re
import aiohttp


async def pulses(response, detections=None):
    content = response.content
    match = re.search(r'boundary="?([^";\s]+)', response.headers.get("Content-Type", ""), re.I)
    if not match:
        raise ValueError()
    boundary = b"--" + match[1].encode()
    if detections is not None:
        detections.connection(True)
    while True:
        line = await content.readline()
        if not line or line.strip() == boundary + b"--":
            return
        if not line.strip():
            continue
        if line.strip() != boundary:
            raise ValueError()
        size = None
        for _ in range(32):
            header = await content.readline()
            if not header:
                return
            if not header.strip():
                break
            key, _, value = header.partition(b":")
            if key.lower() == b"content-length":
                size = int(value.strip())
        if size is None or not 0 <= size <= 262144:
            raise ValueError()
        body = await content.readexactly(size)
        if detections is not None:
            detections.consume(body)
        if re.search(rb"(?:^|[\r\n;])\s*Code=LeFunctionStatusSync(?:;|\s|$)", body):
            yield True


async def listen(camera, wake, detections=None):
    delay = 2
    while True:
        try:
            auth = aiohttp.DigestAuthMiddleware(camera.username, camera.password)
            async with aiohttp.ClientSession(
                middlewares=(auth,), timeout=aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=18)
            ) as client:
                async with client.get(
                    camera.url + "/cgi-bin/eventManager.cgi?action=attach&codes=[All]&heartbeat=5",
                    allow_redirects=False
                ) as response:
                    if response.status != 200:
                        raise ValueError()
                    wake.set()
                    async for _ in pulses(response, detections):
                        delay = 2
                        wake.set()
        except (aiohttp.ClientError, OSError, ValueError, asyncio.IncompleteReadError):
            pass
        finally:
            if detections is not None:
                detections.connection(False)
        await asyncio.sleep(delay)
        delay = min(120, delay * 2)


async def reconcile(wake, refresh, debounce=0.2):
    while True:
        await wake.wait()
        await asyncio.sleep(debounce)
        wake.clear()
        await refresh()

