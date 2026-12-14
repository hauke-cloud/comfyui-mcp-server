"""Several ComfyUI instances behind one server, e.g. one per GPU.

ComfyUI runs one prompt at a time, so a queue only spreads over several GPUs
when each GPU runs its own ComfyUI. The first backend is the default: jobs go
there unless it is already busy, and only then spill over to the others. Behind
llama-swap that keeps single jobs on the default instance and starts the
overflow instances (and whatever they evict) only for an actual queue.

Each prompt lives on the instance that ran it, so job ids and file references
name their backend: ``<prompt_id>@<backend>`` and ``output@<backend>:<path>``.
The default backend keeps the bare forms, so ids and references from a
single-backend setup stay valid.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field

from .comfyui import ComfyUIClient, ComfyUIError
from .config import DEFAULT_BACKEND

logger = logging.getLogger(__name__)

_RESERVATION = "reservation-"


@dataclass
class Backend:
    name: str
    client: ComfyUIClient
    default: bool = False
    # Jobs (or submissions still in flight) this replica sent here and has not
    # seen finish yet, keyed by prompt id or reservation, valued by start time.
    outstanding: dict[str, float] = field(default_factory=dict)

    def job_id(self, prompt_id: str) -> str:
        return prompt_id if self.default else f"{prompt_id}@{self.name}"

    def ref_type(self, type_: str) -> str:
        """The prefix of a file reference, e.g. output or output@gpu0."""
        return type_ if self.default else f"{type_}@{self.name}"


class BackendPool:
    def __init__(self, backends: list[Backend], outstanding_ttl: float = 3600.0):
        if not backends:
            raise ValueError("at least one ComfyUI backend is required")
        backends[0].default = True
        self.backends = backends
        self.by_name = {backend.name: backend for backend in backends}
        # A job nobody polls to completion would count against its backend
        # forever; after this long it no longer does.
        self.outstanding_ttl = outstanding_ttl

    @property
    def default(self) -> Backend:
        return self.backends[0]

    @property
    def multiple(self) -> bool:
        return len(self.backends) > 1

    def get(self, name: str | None) -> Backend:
        if not name or name == DEFAULT_BACKEND:
            return self.default
        backend = self.by_name.get(name)
        if backend is None:
            raise ComfyUIError(f"unknown ComfyUI backend {name!r}", status=404)
        return backend

    def parse_job_id(self, job_id: str) -> tuple[Backend, str]:
        prompt_id, sep, name = job_id.rpartition("@")
        if not sep:
            return self.default, job_id
        return self.get(name), prompt_id

    def load(self, backend: Backend) -> int:
        now = time.monotonic()
        expired = [key for key, started in backend.outstanding.items() if now - started > self.outstanding_ttl]
        for key in expired:
            del backend.outstanding[key]
        return len(backend.outstanding)

    async def reserve(self) -> tuple[Backend, str]:
        """Pick the backend for the next job and count it there right away.

        The default backend's load is its real ComfyUI queue, which also sees
        jobs from the web UI; asking it is free, since a job is about to land
        there or it is busy and therefore running. The others are never asked:
        behind llama-swap that request alone would start an idle instance. Their
        load is what this replica sent them. Ties go to the earlier backend.

        All loads are counted after the queue request and then reserved with
        no await in between. Otherwise concurrent calls would decide on counts
        taken before each other's reservations and pile onto one backend.
        """
        queued: int | None = None
        if self.multiple:
            try:
                state = await self.default.client.queue()
                queued = len(state.running) + len(state.pending)
            except ComfyUIError as exc:
                logger.warning("could not read the default backend's queue, using local counts: %s", exc)
        loads = [self.load(backend) for backend in self.backends]
        if queued is not None:
            # Submissions still on their way count too; finished jobs nobody
            # polled do not, unlike in the local count.
            loads[0] = queued + sum(key.startswith(_RESERVATION) for key in self.default.outstanding)
        backend = self.backends[loads.index(min(loads))]
        token = f"{_RESERVATION}{uuid.uuid4().hex}"
        backend.outstanding[token] = time.monotonic()
        if self.multiple:
            summary = dict(zip(self.by_name, loads, strict=True))
            logger.info("dispatching to backend %s (loads %s)", backend.name, summary)
        return backend, token

    def assign(self, backend: Backend, token: str, prompt_id: str) -> None:
        backend.outstanding[prompt_id] = backend.outstanding.pop(token, time.monotonic())

    def release(self, backend: Backend, key: str) -> None:
        backend.outstanding.pop(key, None)

    def busy(self) -> list[Backend]:
        """The default backend plus every other one with outstanding jobs."""
        return [b for b in self.backends if b.default or self.load(b) > 0]

    async def aclose(self) -> None:
        for backend in self.backends:
            await backend.client.aclose()
