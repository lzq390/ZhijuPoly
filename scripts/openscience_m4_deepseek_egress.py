"""Join the private worker socket to the approved DeepSeek endpoint."""
import asyncio
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit


MODEL_ID = "deepseek-v4-flash-agent"
ORIGIN = "http://183.162.245.47:11888/v1"


async def transfer(reader, writer, mark, direction):
    while data := await reader.read(65536):
        mark(direction + "_first")
        writer.write(data)
        await writer.drain()
    mark(direction + "_eof")


def proxy_for_egress(env):
    # A service account may need the host's loopback relay only for model egress.
    # Never silently fall back to a direct connection on a malformed proxy URL.
    value = env.get("OPENSCIENCE_M4_DEEPSEEK_PROXY", env.get("HTTP_PROXY") or env.get("http_proxy") or None)
    if value is None:
        return None
    match = re.fullmatch(r"http://(?:localhost|127\.0\.0\.1|\[::1\]):([0-9]{1,5})/?", value, re.I | re.ASCII)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("The DeepSeek relay requires a loopback HTTP proxy")
    return urlsplit(value)


async def serve(path):
    origin = urlsplit(ORIGIN)
    proxy = proxy_for_egress(os.environ)

    async def handle(reader, writer):
        upstream = None
        tasks = []
        started = time.monotonic_ns()
        stages = {"at_ms": time.time_ns() // 1_000_000}

        def mark(name):
            if name not in stages:
                stages[name] = (time.monotonic_ns() - started) // 1_000_000

        try:
            async with asyncio.timeout(290):
                if proxy is not None:
                    remote, upstream = await asyncio.open_connection(proxy.hostname, proxy.port)
                    mark("socket")
                    upstream.write(f"CONNECT {origin.netloc} HTTP/1.1\r\nHost: {origin.netloc}\r\n\r\n".encode("ascii"))
                    await upstream.drain()
                    response = await remote.readuntil(b"\r\n\r\n")
                    mark("tunnel_response")
                    if response.split(b"\r\n", 1)[0].split()[1:2] != [b"200"]:
                        return
                else:
                    remote, upstream = await asyncio.open_connection(origin.hostname, origin.port)
                mark("connected")
                tasks = [asyncio.create_task(transfer(reader, upstream, mark, "out")),
                         asyncio.create_task(transfer(remote, writer, mark, "in"))]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            stages["failure"] = type(exc).__name__
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if upstream is not None:
                upstream.close()
            writer.close()
            mark("end")
            if proxy is not None:
                print(json.dumps(stages, separators=(",", ":")), flush=True)

    os.umask(0o077)
    async with await asyncio.start_unix_server(handle, path=str(path)) as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1])))
