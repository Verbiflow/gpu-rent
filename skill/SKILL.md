---
name: gpu-rent
description: Rent, list live availability, SSH/SCP into, and terminate cloud GPUs across Lambda Cloud, RunPod, Vast.ai, and Modal using the gpu-rent CLI. Use whenever you need a cloud GPU for training, Isaac Sim, rendering, or inference.
---

# gpu-rent

Provider-agnostic CLI (`Verbiflow/gpu-rent`) for checking **live** GPU capacity, spinning up a machine, running work over SSH/SCP by name, and tearing it down cleanly.

## Quick workflow

1. **Check configured providers:**
   ```bash
   gpu-rent providers
   ```
   To add a provider (stored in `~/.config/gpu-rent/credentials.json`, chmod 600, verified live):
   ```bash
   gpu-rent setup --provider lambda --apikey <KEY>
   gpu-rent setup --provider runpod --apikey <KEY>
   gpu-rent setup --provider vast   --apikey <KEY>
   gpu-rent setup --provider modal
   ```

2. **Check live GPU availability (cheapest first):**
   ```bash
   gpu-rent list                        # live-verified stock only (Lambda, RunPod, Vast)
   gpu-rent list a10                    # filter by GPU name or region
   gpu-rent list --include-serverless   # also show Modal serverless GPUs
   gpu-rent list --all                  # include sold-out types
   ```

3. **Rent a GPU and wait until SSH is ready:**
   ```bash
   gpu-rent up rtx6000 --name my-job
   gpu-rent up a10 --name sim --region us-west-1
   gpu-rent up modal:L4 --cmd "nvidia-smi"
   ```

4. **Check running GPUs, copy files, and run commands by name:**
   ```bash
   gpu-rent ps
   gpu-rent scp ./local_dir my-job:/tmp/work
   gpu-rent ssh my-job -- "nvidia-smi"
   gpu-rent ssh my-job -L 8801:localhost:8801   # port forward
   gpu-rent scp my-job:/tmp/work/out.mp4 ./out.mp4
   ```

5. **Always terminate as soon as the job finishes:**
   ```bash
   gpu-rent down my-job
   gpu-rent ps   # confirm it is gone
   ```

## Rules for agents

- **Never leave a rented GPU running idle.** Pull outputs locally first, run `gpu-rent down <name>`, and confirm via `gpu-rent ps` before wrapping up.
- **Check `gpu-rent ps` first** before renting a new GPU in case another job is already running (don't accidentally kill a peer's GPU).
- **Never commit API keys or paste them into repo files.** Always configure keys via `gpu-rent setup` or environment variables (`LAMBDA_API_KEY`, `RUNPOD_API_KEY`, `VAST_API_KEY`).
- For **Isaac Sim / Vulkan / OpenGL on Lambda**: Lambda images omit `libnvidia-gl` matching the driver — install the exact `libnvidia-gl-<ver>-server=<version>` matching `nvidia-utils-*` and regenerate `/var/run/cdi/nvidia.yaml` before launching Docker containers.
