"""The objects shared by the MCP and REST surfaces."""

from __future__ import annotations

from dataclasses import dataclass

import httpx2

from .backends import Backend, BackendPool
from .comfyui import ComfyUIClient
from .config import DEFAULT_BACKEND, Settings
from .runner import Runner
from .uploads import UploadSigner
from .workflows import WorkflowRegistry


@dataclass
class Services:
    settings: Settings
    backends: BackendPool
    registry: WorkflowRegistry
    runner: Runner
    uploads: UploadSigner

    @property
    def client(self) -> ComfyUIClient:
        """The default backend's client, which also receives uploads."""
        return self.backends.default.client

    @classmethod
    def create(cls, settings: Settings, transport: httpx2.AsyncBaseTransport | None = None) -> Services:
        def client(url: str) -> ComfyUIClient:
            return ComfyUIClient(
                url,
                api_key=settings.comfyui_api_key,
                timeout=settings.comfyui_request_timeout,
                transport=transport,
            )

        pool = BackendPool(
            [Backend(DEFAULT_BACKEND, client(settings.comfyui_url))]
            + [Backend(name, client(url)) for name, url in settings.comfyui_overflow],
            outstanding_ttl=settings.backend_job_ttl,
        )
        return cls(
            settings,
            pool,
            WorkflowRegistry(settings.workflows_dirs),
            Runner(settings, pool),
            UploadSigner(settings.upload_secret or settings.api_token, settings.upload_url_ttl),
        )

    async def aclose(self) -> None:
        await self.backends.aclose()
