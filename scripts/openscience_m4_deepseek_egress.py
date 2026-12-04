"""Join the private worker socket to the approved DeepSeek endpoint."""
import asyncio
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit


MODEL_ID = "deepseek-v4-flash-agent"
ORIGIN = "http://183.162.245.47:11888/v1"


async def transfer(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def serve(path):
    origin = urlsplit(ORIGIN)
    proxy = urlsplit(os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "")
    if proxy.netloc and (proxy.scheme != "http" or proxy.hostname not in {"localhost", "127.0.0.1", "::1"}
                         or proxy.username or proxy.password or not proxy.port):
        raise ValueError("The DeepSeek relay requires a loopback HTTP proxy")
    async def handle(reader, writer):
        upstream = None
        tasks = []
        try:
            async with asyncio.timeout(290):
                if proxy.netloc:
                    remote, upstream = await asyncio.open_connection(proxy.hostname, proxy.port)
                    upstream.write(f"CONNECT {origin.netloc} HTTP/1.1\r\nHost: {origin.netloc}\r\n\r\n".encode("ascii"))
                    await upstream.drain()
                    response = await remote.readuntil(b"\r\n\r\n")
                    if response.split(b"\r\n", 1)[0].split()[1:2] != [b"200"]:
                        return
                else:
                    remote, upstream = await asyncio.open_connection(origin.hostname, origin.port)
                tasks = [asyncio.create_task(transfer(reader, upstream)),
                         asyncio.create_task(transfer(remote, writer))]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if upstream is not None:
                upstream.close()
            writer.close()

    os.umask(0o077)
    async with await asyncio.start_unix_server(handle, path=str(path)) as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1])))
