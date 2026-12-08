"""宿主资源与采样数据。"""

import platform
import socket
import time
from collections import deque
from pathlib import Path

import psutil
from pydantic import BaseModel

from .contract import ApiError, Context, Empty, Operations, Result, declare_operation

routes = Operations()


class Capacity(BaseModel):
    total: int
    used: int


class Sample(BaseModel):
    time: float
    cpu: float
    memory: float


class RuntimeView(BaseModel):
    host: str
    platform: str
    cores: int
    cpuName: str
    totalMem: int
    usedMem: int
    disk: Capacity | None
    samples: list[Sample]
    log: str


class RuntimeSampler:
    def __init__(self) -> None:
        self.operation_log: deque[str] = deque(maxlen=200)
        self.samples: deque[Sample] = deque(maxlen=30)
        self.last_sample = time.monotonic()
        self.host = socket.gethostname()
        self.platform = platform.platform()
        self.cpu_name = platform.processor() or platform.machine()
        psutil.cpu_percent(interval=None)

    def record_operation(self, operation: str, status: int) -> None:
        self.operation_log.append(f"[{time.strftime('%H:%M:%S')}] {operation} {status}")

    def snapshot(self) -> RuntimeView:
        memory = psutil.virtual_memory()
        now = time.monotonic()
        if now - self.last_sample >= 1:
            self.last_sample = now
            self.samples.append(Sample(time=time.time() * 1000, cpu=psutil.cpu_percent(None), memory=memory.percent))
        try:
            usage = psutil.disk_usage(Path.cwd().anchor)
            disk = Capacity(total=usage.total, used=usage.used)
        except OSError:
            disk = None
        return RuntimeView(
            host=self.host,
            platform=self.platform,
            cpuName=self.cpu_name,
            cores=psutil.cpu_count() or 1,
            totalMem=memory.total,
            usedMem=memory.total - memory.available,
            disk=disk,
            samples=list(self.samples),
            log="\n".join(self.operation_log),
        )


@declare_operation(routes, "runtime.get", "GET", "/runtime", Empty, Empty, RuntimeView, local=True)
async def runtime_get(ctx: Context, _params: Empty, _body: Empty) -> Result[RuntimeView]:
    if ctx.local_service is None:
        raise ApiError(503, "本机面板服务不可用")
    return Result(ctx.local_service.runtime.snapshot())
