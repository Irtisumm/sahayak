# Disposable proxy canary

Credential-free QA for the Phase 6 bridge and research proxies. The canary runs
the real `bridge_proxy.py` and `research_proxy.py` child processes with synthetic
tokens and a local mock model endpoint. It never uses a provider credential,
the production tree, or an authorization ledger.

```bash
"C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" -I \
  deploy/cloud/qa/proxy-canary/run_canary.py \
  --output "%TEMP%/sahayak-proxy-canary-report.json"
```

Direct result on 2026-12-15 local Windows host: `34 passed, 0 failed`, including
authenticated GET/POST forwarding, worker/upstream token separation, traversal
and method refusal, request/response bounds, private/metadata/multicast refusal,
public `example.com` HTTP and CONNECT access, and public response-size refusal.

Explicit limits of this run:

- It is not a Docker-network isolation test. Docker Desktop's Linux engine was
  not running on the host, so the exact Linux `172.30.0.1:8791` host-gateway
  bind and container-only internal-network reachability remain VPS checks.
- The research CONNECT handler is a bounded arbitrary-byte relay to public port
  443 after destination validation; it is not TLS content inspection.
- Reports are synthetic QA output and are written outside the release tree.
