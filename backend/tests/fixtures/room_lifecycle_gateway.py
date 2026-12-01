"""Disposable gateway with a deterministic admission-before-launch barrier."""

import asyncio

import uvicorn

from agentos import run_manager

start_run = run_manager.start_run


async def admission_barrier(**kwargs):
    if "W3-ADMISSION" in kwargs.get("text", ""):
        await asyncio.Event().wait()
    return await start_run(**kwargs)


run_manager.start_run = admission_barrier

if __name__ == "__main__":
    uvicorn.run("agentos.main:app", host="127.0.0.1", port=18081)
