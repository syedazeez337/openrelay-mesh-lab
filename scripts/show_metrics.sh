#!/usr/bin/env bash
# Show the prefix-cache counters (measured in TOKENS) and KV-cache usage.
#   prefix_cache_queries_total = tokens looked up in the prefix cache
#   prefix_cache_hits_total    = tokens found + reused (skipped prefill)
#   hit rate = hits / queries
#   kv_cache_usage_perc        = how full the KV cache is (1.0 == 100%)
curl -s http://localhost:8000/metrics \
  | grep -E 'vllm:(prefix_cache_(queries|hits)_total|kv_cache_usage_perc)\{'
