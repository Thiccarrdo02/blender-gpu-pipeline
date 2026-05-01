# ⚙️ Blender GPU Pipeline

<div align="center">

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Blender](https://img.shields.io/badge/Blender-4.x-E87D0D?style=for-the-badge&logo=blender&logoColor=white)
![AWS](https://img.shields.io/badge/AWS-Lambda_+_ECS-232F3E?style=for-the-badge&logo=amazonaws&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-A78BFA?style=for-the-badge)

**Serverless GPU render orchestration — submit .blend files, get rendered frames back. No render farm required.**

[Features](#features) · [Quickstart](#quickstart) · [Architecture](#architecture) · [Plugin](#blender-plugin)

</div>

---

## What is this?

A full serverless GPU render pipeline built on **AWS ECS Fargate (GPU)** + **Cloudflare R2** storage. Submit any Blender `.blend` file via REST API and get back rendered frames — without managing servers.

Built and battle-tested rendering **500,000+ frames** for production 3D workflows.

---

## Features

- 🚀 **Serverless** — zero idle GPU costs, auto-scales per job
- 🎨 **Blender 4.x** — EEVEE Next & Cycles X, full GPU acceleration
- 📦 **R2 Storage** — rendered frames delivered to Cloudflare R2 (S3-compatible)
- 🔄 **Job Queue** — Redis-backed queue with priority lanes
- 🔌 **Blender Plugin** — submit renders directly from the Blender UI
- 📊 **Progress Webhooks** — real-time frame progress via webhook
- 💰 **Cost Estimation** — upfront GPU cost estimate per job

---

## Quickstart

### CLI

```bash
pip install blender-gpu-pipeline

# Configure once
bgp configure --aws-region us-east-1 --r2-bucket my-renders

# Submit a render job
bgp submit scene.blend \
  --frames 1-250 \
  --engine CYCLES \
  --samples 128 \
  --output-format PNG

# Watch progress
bgp watch job_abc123

# Download results
bgp download job_abc123 ./output/
```

### Python SDK

```python
from blender_gpu_pipeline import PipelineClient

client = PipelineClient(api_key="bgp_...")

job = client.submit(
    blend_file="path/to/scene.blend",
    frames=range(1, 251),
    render_settings={
        "engine": "CYCLES",
        "samples": 128,
        "resolution": (1920, 1080),
        "device": "GPU",
    }
)

# Poll with callback
job.wait(on_frame=lambda f: print(f"Frame {f.number} done → {f.url}"))
print(f"Job complete! Output: {job.output_path}")
```

---

## Architecture

```
  .blend file
      │
      ▼
  ┌──────────────────────────────────────────┐
  │            REST API (FastAPI)             │
  │   • Job validation • Cost estimation     │
  └─────────────────┬────────────────────────┘
                    │
          ┌─────────▼──────────┐
          │   Redis Job Queue   │
          │  (priority lanes)   │
          └─────────┬──────────┘
                    │  spawn
     ┌──────────────▼──────────────────┐
     │     AWS ECS Fargate (GPU)        │
     │  • Blender 4.x headless          │
     │  • NVIDIA CUDA / OptiX           │
     │  • Per-frame parallel workers    │
     └──────────────┬──────────────────┘
                    │ rendered frames
          ┌─────────▼──────────┐
          │  Cloudflare R2      │
          │  (S3-compatible)    │
          └─────────┬──────────┘
                    │ webhook / poll
                  Client
```

---

## Blender Plugin

Install the plugin from `blender_plugin/bgp_addon.zip`:

1. **Edit → Preferences → Add-ons → Install** → select `bgp_addon.zip`
2. Enable **"Render: GPU Pipeline"**
3. Set your API key in the plugin settings
4. In the Render Properties panel → **GPU Pipeline** tab → **Submit to Cloud**

Features:
- One-click cloud render submission
- Real-time progress bar inside Blender
- Auto-download completed frames to your project folder

---

## Render Settings Reference

```yaml
engine: CYCLES        # CYCLES | EEVEE
device: GPU           # GPU | CPU
samples: 128          # Cycles samples
resolution: [1920, 1080]
frame_start: 1
frame_end: 250
frame_step: 1
output_format: PNG    # PNG | EXR | JPEG
color_depth: 16       # 8 | 16 (EXR only)
```

---

## Performance Benchmarks

| Scene | Complexity | Samples | Per-frame (GPU) | Cost/frame |
|---|---|---|---|---|
| Product viz | Simple | 64 | ~12s | $0.002 |
| Arch viz interior | Medium | 256 | ~45s | $0.008 |
| VFX with particles | Heavy | 512 | ~3m | $0.03 |

---

## License

MIT © [Raza Ahmed](https://raza-portfolio-six.vercel.app/)
