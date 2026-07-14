#!/usr/bin/env bash
# Stop the mesh: both vLLM instances, their orphaned engine children, and the shared store.
# Use SIGKILL -- SIGTERM leaves the vLLM API-server process lingering (holds the port/VRAM).
pkill -9 -f "vllm serve Qwen/Qwen2.5-0.5B" 2>/dev/null && echo "stopped vLLM instances" || echo "no vLLM instances"
# vLLM spawns a "VLLM::EngineCore" child that a serve-cmdline pkill misses and that keeps holding VRAM:
pkill -9 "VLLM::EngineCor" 2>/dev/null && echo "reaped orphaned EngineCore(s)" || true
# Optional router in front of the mesh:
pkill -9 -f "scripts/router.py" 2>/dev/null && echo "stopped router" || true
pkill -9 -f "lmcache_server localhost 65432" 2>/dev/null && echo "stopped LMCache store" || echo "no store"
