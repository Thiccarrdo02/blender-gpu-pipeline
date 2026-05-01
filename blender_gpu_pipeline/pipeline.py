"""
Blender GPU Pipeline — Job orchestrator.
Author: Raza Ahmed <raza.blend@gmail.com>
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

import boto3
import structlog

log = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class Engine(str, Enum):
    CYCLES = "CYCLES"
    EEVEE  = "EEVEE"


class OutputFormat(str, Enum):
    PNG  = "PNG"
    JPEG = "JPEG"
    EXR  = "EXR"


class JobStatus(str, Enum):
    QUEUED     = "queued"
    RUNNING    = "running"
    COMPLETED  = "completed"
    FAILED     = "failed"


@dataclass
class RenderSettings:
    engine:        Engine       = Engine.CYCLES
    device:        str          = "GPU"
    samples:       int          = 128
    resolution:    tuple        = (1920, 1080)
    frame_start:   int          = 1
    frame_end:     int          = 1
    frame_step:    int          = 1
    output_format: OutputFormat = OutputFormat.PNG
    color_depth:   int          = 8


@dataclass
class FrameResult:
    number: int
    url: str
    render_time_s: float
    file_size_bytes: int


@dataclass
class RenderJob:
    id:              str            = field(default_factory=lambda: str(uuid.uuid4()))
    blend_file:      str            = ""
    settings:        RenderSettings = field(default_factory=RenderSettings)
    status:          JobStatus      = JobStatus.QUEUED
    created_at:      float          = field(default_factory=time.time)
    completed_frames: list[FrameResult] = field(default_factory=list)
    error:           Optional[str]  = None

    @property
    def total_frames(self) -> int:
        return len(
            range(self.settings.frame_start, self.settings.frame_end + 1, self.settings.frame_step)
        )

    @property
    def progress(self) -> float:
        if self.total_frames == 0:
            return 0.0
        return len(self.completed_frames) / self.total_frames


# ---------------------------------------------------------------------------
# Cost Estimator
# ---------------------------------------------------------------------------

# Approximate GPU costs on ECS Fargate (g5.xlarge equivalent)
GPU_COST_PER_HOUR = 0.75

SECONDS_PER_FRAME: dict[str, dict[str, float]] = {
    Engine.CYCLES: {"simple": 12, "medium": 45, "heavy": 180},
    Engine.EEVEE:  {"simple": 2,  "medium": 5,  "heavy": 15},
}


class CostEstimator:
    def estimate(self, job: RenderJob) -> float:
        """Returns estimated cost in USD."""
        engine = job.settings.engine
        complexity = self._complexity(job.settings)
        secs_per_frame = SECONDS_PER_FRAME[engine][complexity]

        # Scale with samples for Cycles
        if engine == Engine.CYCLES:
            secs_per_frame *= job.settings.samples / 128

        total_seconds = secs_per_frame * job.total_frames
        return (total_seconds / 3600) * GPU_COST_PER_HOUR

    def _complexity(self, s: RenderSettings) -> str:
        if s.samples <= 64:
            return "simple"
        if s.samples <= 256:
            return "medium"
        return "heavy"


# ---------------------------------------------------------------------------
# Storage (Cloudflare R2 / S3-compatible)
# ---------------------------------------------------------------------------

class R2Storage:
    def __init__(self, bucket: str, endpoint_url: str, access_key: str, secret_key: str):
        self.bucket = bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
        )

    def upload(self, local_path: Path, key: str) -> str:
        self.client.upload_file(str(local_path), self.bucket, key)
        return f"https://{self.bucket}.r2.cloudflarestorage.com/{key}"

    def presigned_url(self, key: str, expires: int = 3600) -> str:
        return self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=expires,
        )


# ---------------------------------------------------------------------------
# Blender Worker (runs inside ECS container)
# ---------------------------------------------------------------------------

class BlenderWorker:
    """
    Executes Blender renders headlessly.
    Spawns blender as a subprocess with a Python render script injected.
    """

    def __init__(self, blender_bin: str = "/usr/bin/blender"):
        self.blender_bin = blender_bin

    async def render_frame(
        self,
        blend_file: str,
        frame: int,
        settings: RenderSettings,
        output_dir: Path,
    ) -> Path:
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"frame_{frame:04d}"

        script = self._build_render_script(frame, settings, str(output_path))
        script_path = output_dir / f"render_script_{frame}.py"
        script_path.write_text(script)

        cmd = [
            self.blender_bin,
            "--background",
            blend_file,
            "--python", str(script_path),
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            raise RuntimeError(
                f"Blender exited {proc.returncode}: {stderr.decode()[:500]}"
            )

        ext = settings.output_format.lower()
        result = output_path.with_suffix(f".{ext}")
        if not result.exists():
            raise FileNotFoundError(f"Expected render output at {result}")

        return result

    def _build_render_script(
        self, frame: int, s: RenderSettings, output_path: str
    ) -> str:
        return f"""
import bpy

scene = bpy.context.scene
scene.render.engine = '{s.engine}'
scene.render.resolution_x = {s.resolution[0]}
scene.render.resolution_y = {s.resolution[1]}
scene.render.image_settings.file_format = '{s.output_format}'
scene.render.filepath = r'{output_path}'
scene.frame_set({frame})

if scene.render.engine == 'CYCLES':
    scene.cycles.samples = {s.samples}
    scene.cycles.device = '{s.device}'

bpy.ops.render.render(write_still=True)
"""


# ---------------------------------------------------------------------------
# Pipeline Orchestrator
# ---------------------------------------------------------------------------

class PipelineOrchestrator:
    """
    Coordinates: upload → queue → ECS dispatch → collect → deliver.
    """

    def __init__(
        self,
        storage: R2Storage,
        worker: BlenderWorker,
        estimator: CostEstimator,
        tmp_dir: Path = Path("/tmp/bgp"),
    ):
        self.storage = storage
        self.worker  = worker
        self.estimator = estimator
        self.tmp_dir = tmp_dir
        self._jobs: dict[str, RenderJob] = {}

    def create_job(self, blend_file: str, settings: RenderSettings) -> RenderJob:
        job = RenderJob(blend_file=blend_file, settings=settings)
        self._jobs[job.id] = job
        estimated = self.estimator.estimate(job)
        log.info("job_created", id=job.id, frames=job.total_frames, estimated_usd=estimated)
        return job

    async def run_job(
        self,
        job: RenderJob,
        on_frame: Optional[Callable[[FrameResult], None]] = None,
        max_concurrent: int = 4,
    ) -> RenderJob:
        job.status = JobStatus.RUNNING
        frames = list(
            range(job.settings.frame_start, job.settings.frame_end + 1, job.settings.frame_step)
        )

        semaphore = asyncio.Semaphore(max_concurrent)

        async def render_one(frame: int) -> None:
            async with semaphore:
                t0 = time.monotonic()
                out_dir = self.tmp_dir / job.id
                local_path = await self.worker.render_frame(
                    job.blend_file, frame, job.settings, out_dir
                )
                elapsed = time.monotonic() - t0
                size = local_path.stat().st_size

                key = f"jobs/{job.id}/{local_path.name}"
                url = self.storage.upload(local_path, key)

                result = FrameResult(
                    number=frame,
                    url=url,
                    render_time_s=elapsed,
                    file_size_bytes=size,
                )
                job.completed_frames.append(result)
                log.info("frame_done", job=job.id, frame=frame, t=elapsed)

                if on_frame:
                    on_frame(result)

        try:
            await asyncio.gather(*[render_one(f) for f in frames])
            job.status = JobStatus.COMPLETED
        except Exception as exc:
            job.status = JobStatus.FAILED
            job.error  = str(exc)
            log.error("job_failed", job=job.id, error=str(exc))

        return job

    def get_job(self, job_id: str) -> Optional[RenderJob]:
        return self._jobs.get(job_id)


# ---------------------------------------------------------------------------
# CLI entry point (simplified)
# ---------------------------------------------------------------------------

async def _cli_submit(blend_file: str, frames: str, engine: str, samples: int) -> None:
    start, end = (int(x) for x in frames.split("-"))

    storage = R2Storage(
        bucket       = os.environ["R2_BUCKET"],
        endpoint_url = os.environ["R2_ENDPOINT"],
        access_key   = os.environ["R2_ACCESS_KEY"],
        secret_key   = os.environ["R2_SECRET_KEY"],
    )
    worker      = BlenderWorker()
    estimator   = CostEstimator()
    orchestrator = PipelineOrchestrator(storage, worker, estimator)

    settings = RenderSettings(
        engine=Engine(engine),
        samples=samples,
        frame_start=start,
        frame_end=end,
    )

    job = orchestrator.create_job(blend_file, settings)
    print(f"Job {job.id} submitted. Estimated cost: ${estimator.estimate(job):.4f}")

    def on_frame(f: FrameResult) -> None:
        print(f"  ✓ Frame {f.number} → {f.url} ({f.render_time_s:.1f}s)")

    await orchestrator.run_job(job, on_frame=on_frame)
    print(f"\nJob complete! {len(job.completed_frames)}/{job.total_frames} frames rendered.")
