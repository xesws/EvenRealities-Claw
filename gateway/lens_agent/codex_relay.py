"""Credentialed Responses endpoint available only over the worker socket volume."""
import asyncio
import json
from pathlib import Path

import aiohttp
from aiohttp import web

SOCKET = Path("/relay/model.sock")


async def serve():
    app = web.Application(client_max_size=16 * 1024**2)
    async with aiohttp.ClientSession(auto_decompress=False, timeout=aiohttp.ClientTimeout(total=600)) as client:
        async def responses(request):
            credentials = json.loads(Path("/credential/upstream.json").read_text())
            subscription = credentials["kind"] == "chatgpt"
            endpoint = ("https://chatgpt.com/backend-api/codex/responses" if subscription else
                        "https://api.openai.com/v1/responses")
            headers = {k: request.headers[k] for k in ("Content-Type", "Content-Encoding",
                       "Accept", "User-Agent", "OpenAI-Beta", "session_id", "originator") if k in request.headers}
            headers["Authorization"] = "Bearer " + credentials["token"]
            if subscription:
                headers["ChatGPT-Account-ID"] = credentials["account"]
            async with client.post(endpoint, data=await request.read(), headers=headers,
                                   allow_redirects=False) as upstream:
                reply = web.StreamResponse(status=upstream.status, headers={
                    k: upstream.headers[k] for k in ("Content-Type", "Content-Encoding") if k in upstream.headers})
                await reply.prepare(request)
                async for chunk in upstream.content.iter_any():
                    await reply.write(chunk)
                return reply

        app.router.add_post("/v1/responses", responses)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        SOCKET.unlink(missing_ok=True)
        await web.UnixSite(runner, str(SOCKET)).start()
        SOCKET.chmod(0o666)
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(serve())
