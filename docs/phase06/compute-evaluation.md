# Phase 06 — cloud compute evaluation and portable deployment assets

**Status: evaluation + offline deployment assets only.** No provider account,
VM, container service, persistent volume, secret, or paid resource was created;
no provider API was called; nothing was deployed, committed, or pushed. All
provider-specific execution is **UNTESTED** until the owner provisions an
account/VM and explicitly approves deployment.

**Access date for all official sources: 2026-12-15.** Free-tier terms change
often; these figures are the current wording found in official documentation
on that date, not stale blog posts. Re-check them in the owner account before
acting; no numbers below authorize a spend.

## 1. Accepted architecture to preserve

The accepted Phase 6 Lite topology (`docs/phase06/qa.md`,
`deploy/cloud/runtime/`, `deploy/cloud/hermes/`) needs all of the following:

1. **Always-on process:** `apps.run_lite` runs SQLite + `InlineQueue` +
   Telegram polling + dispatcher + durable scheduler, with no inbound public
   HTTP port.
2. **Persistent local state:** `/var/lib/sahayak/data` (SQLite DB, memory/RAG,
   outbox, skills, artifacts, rolling budget ledger) and
   `/var/lib/sahayak-backups`; systemd units and `scripts/cloud_ops.py` already
   expect those paths.
3. **Host Docker Engine:** `deploy/phase05-acceptance/run_acceptance.py` runs
   `docker run`, `docker exec`, `docker cp`, `docker rm` on the host to launch a
   disposable non-root Hermes worker (`hermes-worker:zk4417-acceptance`) on the
   internal `sahayak-hermes-internal` network, with internal proxies from
   `deploy/cloud/hermes/compose.yaml`. It is not a Docker-in-Docker design.
4. **Local accepted normal-chat inference:** host Ollama serving
   `ollama_chat/gemma3:4b` (the VPS-only acceptance gate explicitly rejects
   FakeLLM, a different model, or Token Harbor as proof of this path).
5. **Host-held credentials:** Token Harbor/provider key stays in
   `/etc/sahayak/bridge.env`; Telegram/owner/encryption keys stay in
   `/etc/sahayak/sahayak.env`; worker and upstream bridge tokens are distinct
   and stay on the host.

A free host therefore must provide an always-on Linux VM with systemd,
persistent disk, a real Docker daemon, and enough RAM/CPU for the runtime plus
Ollama `gemma3:4b`. Container PaaS free tiers must also be checked for
inactivity sleep, persistent storage, and whether host Docker or
Docker-in-Docker is possible.

## 2. Official findings by provider

### 2.1 Oracle Cloud Always Free

Official sources (accessed 2026-12-15):

- <https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm>
- <https://www.oracle.com/cloud/free/faq/>

Current limits/policy:

- **AMD micro:** "up to two Always Free VM instances using the
  VM.Standard.E2.1.Micro shape" — 1/8 OCPU, **1 GB memory** per instance.
- **Arm Ampere A1.Flex:** "the first **1,500 OCPU hours and 9,000 GB hours per
  month**" free; "For Always Free tenancies, this is equivalent to **2 OCPUs and
  12 GB of memory**" total (flexible; up to two 1-OCPU instances). Supported
  images include Ubuntu and Oracle Linux; Oracle Linux Cloud Developer requires
  at least 8 GB memory.
- **Storage:** **200 GB total Block Volume** across boot + block volumes (boot
  default 50 GB, customizable up to 200 GB) plus five volume backups. Block
  volumes must be in the tenancy home region.
- **Region/capacity:** Always Free compute must be created in the tenancy
  **home region**. "Out of host capacity" is an expected transient condition
  for Always Free shapes; retry another availability domain or later.
- **Outbound:** 10 TB/month listed under Always Free resources.
- **Idle reclamation:** "Idle Always Free compute instances may be reclaimed by
  Oracle" when, during a **7-day period**, 95th-percentile **CPU < 20%**,
  **network < 20%**, and (A1 only) **memory < 20%**. A mostly idle Telegram
  polling bot plus occasional Ollama use is at real risk under this policy.
- **Account requirements:** one Free Trial or Always Free account per person;
  credit/debit card information is required for account setup/identity
  verification (prepaid, virtual, single-use, or PIN debit cards are not
  accepted; temporary authorization holds can occur). Accounts left idle for
  **30 days or more** may be deemed abandoned and become eligible for
  suspension/termination. No SLA for Free Tier; support is community-only for
  Always Free.
- **Trial:** US$300 credit for up to 30 days; Always Free resources remain after
  trial expiry (subject to the limits above).

**Compatibility verdict:** closest free-VM candidate, **conditional and
UNTESTED**. A1.Flex is the only free VM shape in this evaluation with enough
documented memory (12 GB) for the accepted runtime + local `gemma3:4b`. Caveats:
card/identity verification and home-region capacity are owner-only; A1 is
ARM64 so the existing `hermes-worker:zk4417-acceptance` image (and local Ollama
setup) must be verified/rebuilt for arm64; idle reclamation can reclaim the
VM; no SLA. The 1 GB E2.1.Micro shapes cannot run the accepted local model and
are too small for the full stack.

### 2.2 Google Cloud Free Tier — e2-micro

Official sources (accessed 2026-12-15):

- <https://docs.cloud.google.com/free/docs/free-cloud-features>
- <https://docs.cloud.google.com/compute/docs/general-purpose-machines>

Current limits/policy:

- **Compute:** "**1 non-preemptible e2-micro VM instance per month**" in one of
  **us-west1 (Oregon), us-central1 (Iowa), or us-east1 (South Carolina)**;
  hours are counted by time across e2-micro instances (total hours in the
  current month), not by instance.
- **Machine size:** e2-micro exposes 2 vCPUs at **0.25 fractional vCPU** (25%
  CPU time; short bursts up to 30 seconds) and **1 GB memory**.
- **Disk:** **30 GB-months standard persistent disk**.
- **Egress:** **1 GB** outbound data transfer from North America to all region
  destinations (excluding China and Australia) per month.
- GPUs/TPUs are not included; allowances are per billing account, monthly, and
  do not roll over.
- **Billing/payment:** "A Google Cloud billing account is required to access
  the Google Cloud Free Tier" (Paid or Free Trial account in good standing).
  Free Trial is 90 days with **$300** Welcome credit; signup requires a credit
  card/valid payment method (temporary $0.00–$1.00 authorization hold). One
  Welcome credit per customer; trial ends after 90 days, $300 spent, or upgrade;
  a 30-day grace period follows closure.
- Free Trial restrictions include no GPU attachment, no Marketplace, no quota
  increases, no Windows Server images; free-tier pricing is per billing account
  and monthly.

**Compatibility verdict:** always-on and persistent-disk capable, but
**incompatible with the accepted local-inference path**. 1 GB RAM / 0.25 vCPU
cannot host the Sahayak runtime + Hermes worker/proxies + Ollama `gemma3:4b`;
it also lacks GPU/Tpu eligibility. It could only be a reduced runtime using a
cloud LLM after an explicit architecture change, which is not accepted here.
Card/billing account required (owner-only).

### 2.3 AWS Free Tier (current model)

Official sources (accessed 2026-12-15):

- <https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier.html>
- <https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html>
- <https://aws.amazon.com/free/>
- <https://aws.amazon.com/free/free-tier-faqs/>

Current model:

- New accounts get **USD $100 in credits** on signup and can earn **up to
  another $100** by completing activities (up to $200 total). The **Free
  account plan** lasts **up to 6 months** or until credits are fully used,
  whichever comes first; no charges accrue on the Free plan.
- Free Tier credits expire **6 months** after account creation (current sign-up
  experience launched October 2026 per the FAQ). When the Free plan expires,
  AWS suspends the account; data is retained **90 days** to allow upgrade to a
  Paid plan, then permanently erased.
- The Free plan is limited to Always Free offerings and select services (no
  Savings Plans/Reserved Instances/marketplace offers that could deplete
  credits). There are 30+ Always Free services with monthly allowances; Paid
  plan gets full catalog plus short-term trials and pay-as-you-go beyond credits.
- **Eligibility/payment:** new customers only (existing/previous AWS account
  holders are ineligible). The FAQ says a payment method is not required to
  sign up for most new customers, though AWS may request additional
  information (including a payment method) to verify identity.
- **EC2:** the Free Tier page lists Amazon EC2 as "Available on both plans",
  but current official pages do **not** document an always-free EC2 hourly
  allowance or the old 12-month 750-hour EC2 offer; EC2 usage on the Free plan
  draws on the credit balance, and the account is not permanent.

**Compatibility verdict:** **incompatible as a permanent free host**. Even if
credits cover a small EC2 instance for a few months, the account closes after
6 months or credit exhaustion (with 90-day recovery only by upgrading to Paid).
No current always-free EC2 allowance was found in official docs; stale
"750 hours for 12 months" articles do not describe the current new-account
model. Owner eligibility (must be new to AWS) and possible payment method are
owner-only; the owner might already have an AWS account and be ineligible.

### 2.4 Azure free account and Azure for Students

Official sources (accessed 2026-12-15):

- <https://azure.microsoft.com/en-us/free/>
- <https://azure.microsoft.com/en-us/free/students/>
- <https://azure.microsoft.com/en-us/pricing/free-services>

Current terms:

- **Azure free account:** US$200 credit usable within **30 days**; 20+ popular
  services free monthly for **12 months** (new Azure customers only), including
  **750 hours each of B1s, B2pts v2 (Arm-based), and B2ats v2 (AMD-based)
  burstable VMs**; 65+ always-free services. Credit card is required for signup
  verification (temporary $1 authorization hold; spending protection); move to
  pay-as-you-go to continue beyond 30 days or after credit use.
- **Azure for Students:** available only to full-time university students;
  **$100 credit to use within 12 months**; **no credit card required**; annual
  renewal while a student; 20+ popular services 12 months (new Azure customers
  only) and 65+ always-free services, using the same 750 hours each of B1s,
  B2pts v2, B2ats v2 listed on the student free-services page.
- **Always-free VM** is not part of the 65+ always-free list; the VM hours
  are a 12-month new-customer/student offer. B1s (1 GB) is too small for the
  accepted local `gemma3:4b` stack, and the larger burstable variants still
  expire after 12 months; this is not a permanent free host.

**Compatibility verdict:** **not a permanent free host**. Free account is a
30-day credit plus 12-month VM allowance, then paid. Students get $100/12 months
without a card, but eligibility is owner-specific (full-time student) and the
VM offer still expires after 12 months. Useful only as a temporary migration/
experiment host, not for permanent Phase 6 production.

### 2.5 Fly.io (container PaaS / Machines)

Official sources (accessed 2026-12-15):

- <https://docs.fly.io/about/pricing>
- <https://docs.fly.io/about/free-plan>
- <https://docs.fly.io/launch/autostop-autostart>
- <https://docs.fly.io/blueprints/long-running-tasks>
- <https://docs.fly.io/volumes/overview>
- <https://docs.fly.io/blueprints/working-with-docker>
- <https://docs.fly.io/machines/guides-examples/multi-container-machines>

Current terms:

- **Free plan:** every new account starts on it. **$1 credit with no credit
  card** (one-time, expires after 7 days); **$5 of usage every month once a card
  is added**. Free limits: personal organization only, up to **3 Machines** (no
  performance Machines), **3 Sprites**, volumes up to **5 GB each**, 1 member,
  1 Managed Postgres Developer cluster. If monthly usage exceeds $5, the org
  **automatically moves to Pay As You Go** and the whole month is billed at
  standard rates. (Pricing page also says all organizations except Linked
  Organizations require a credit card on file; treat continuous always-on use
  as card-required and verify in the owner account.)
- **Without a card:** "Fly.io stops each Machine after **5 minutes of continuous
  runtime**, even if it's busy or autostop is disabled" (includes workers and
  private Machines). A card is required for long-lived runtime.
- **Always-on prices (lowest regions iad/ewr):** `shared-cpu-1x` 256 MB
  **$2.19/30 days**; 512 MB **$3.69**; 1 GB **$6.70**; `shared-cpu-2x` 2 GB
  **$13.39**. Volumes **$0.15/GB/month**; stopped/suspended rootfs
  **$0.15/GB/month**. Egress $0.02/GB North America/Europe. The $5 monthly
  credit can cover a small always-on 256–512 MB Machine plus a small volume,
  but not the full Sahayak stack/Ollama; a 1 GB Machine alone exceeds $5.
- **Sleep/autostop:** autostop/autostart is driven by **inbound traffic** through
  Fly Proxy. Background work (workers, cron loops) is invisible to the proxy;
  "a Machine running a 20-minute job and a machine doing nothing look
  identical." For continuous work you must disable autostop and pay 24/7, or
  use a worker process group with no HTTP service (which is not started by
  proxy traffic).
- **Persistent storage:** Fly Volumes are local NVMe, one volume per Machine,
  one region, one-to-one attachment; default 1 GB, max 500 GB; daily snapshots
  (default 5 days, 1–60 configurable) and no cross-volume replication. Volume
  billing applies whether attached or not. Free plan limit is 5 GB per volume.
- **Docker:** Fly turns a Docker image into a lightweight VM. Official doc:
  "**No Docker daemon. No containers.**" Root filesystem is **ephemeral**
  (writes vanish on stop; use a volume). Multi-container Machines exist via the
  Machines API/Pilot with static `containers` config, but there is no Docker
  daemon or general Docker-in-Docker; dynamic `docker run/exec` per task from
  `run_acceptance.py` is not supported as-is.

**Compatibility verdict:** **partial, not accepted as-is**. Always-on is
possible with a card and autostop disabled; a single volume can persist SQLite.
But: no host Docker daemon means host Hermes worker isolation
(`docker run/exec` + internal network + cap-drop) cannot run unchanged; the
$5 free allowance is too small for full runtime + proxy containers + Ollama;
autostop would stop a Telegram-polling background process unless disabled and
paid 24/7. Docker-in-Docker/multi-container adaptation would be new,
untested architecture.

### 2.6 Koyeb (container PaaS)

Official sources (accessed 2026-12-15):

- <https://www.koyeb.com/pricing>
- <https://www.koyeb.com/docs/faqs/pricing>
- <https://www.koyeb.com/docs/run-and-scale/scale-to-zero>
- <https://www.koyeb.com/docs/reference/volumes>

Current terms:

- **Free tier (FAQ):** one **free web Service** in Frankfurt or Washington,
  D.C. with **512 MB RAM, 0.1 vCPU, 2 GB SSD**; one free PostgreSQL database
  limited to **5 hours active time** and 1 GB storage. Pricing page paid plans
  start at Pro $29/month + compute.
- **Account/card:** Koyeb requires a credit card (anti-fraud); FAQ says a **$29
  pre-authorization hold** is placed and cancelled, and signup charges the
  prorated selected plan (Pro) unless the owner downgrades to Starter;
  account validation can take minutes to 3 business days. Owner-only financial
  action.
- **Sleep policy:** Koyeb Free Instance **automatically scales down to zero
  when it receives no traffic for 1 hour**; scale-to-zero **cannot be disabled
  or customized** on the Free Instance. Scale-to-zero (public preview) triggers
  after idle period with "no traffic received from the Internet" and "no held
  connection from the Internet"; inbound request wakes it. Telegram polling is
  outbound and does not provide inbound HTTP traffic, so the free service would
  sleep and stop the bot.
- **Persistent storage:** local instance storage is ephemeral. Volumes are
  public preview, 1–10 GB, only Washington D.C./Frankfurt; **cannot be attached
  to eco-\* or free Instances**; volumes are single-instance/local and require
  snapshots for durability.
- **Docker:** deploys from prebuilt Docker images or Git; no host Docker daemon
  or Docker-in-Docker is documented. Free service is a web service with public
  HTTP ingress, not an always-on background worker.

**Compatibility verdict:** **incompatible on free tier**. Forced 1-hour
scale-to-zero with no inbound traffic breaks Telegram polling; no persistent
volume can attach to the free instance (SQLite/state lost); 512 MB is below the
accepted full stack; no host Docker/DinD; card preauth and possible signup
charge. Paid Standard instances + volumes would incur cost and still lack host
Docker.

### 2.7 Render (container PaaS)

Official sources (accessed 2026-12-15):

- <https://render.com/docs/free>
- <https://render.com/pricing>
- <https://render.com/docs/docker>

Current terms:

- **Free compute:** free web service is **0.1 CPU / 512 MB RAM**; workspace gets
  **750 free instance hours per calendar month**; spun-down services do not
  consume hours; exhausting hours suspends all free web services until next
  month. No rollover.
- **Spin-down:** a free web service spins down after **15 minutes without
  receiving inbound traffic** (HTTP or WebSocket); next request wakes it in
  about **1 minute**. Local data written to the filesystem (including SQLite)
  is **lost every redeploy, restart, or spin-down**; **free web services cannot
  attach a persistent disk**. Only static sites, web services, Postgres, and
  Key Value are free-eligible; other service types (including background
  workers) do not support Free instances. Free Postgres expires after 30 days.
- **Docker:** Render supports custom Dockerfiles for services (BuildKit), but no
  Docker-in-Docker/host Docker daemon is documented. Free web services still
  obey spin-down/no-disk limits. Outbound bandwidth counts against monthly
  included amounts; exceeding it can bill or suspend free services.

**Compatibility verdict:** **incompatible on free tier**. Telegram polling
provides no inbound HTTP/WebSocket traffic, so the service sleeps after 15
minutes; SQLite/state is lost on every restart/spin-down; no persistent disk on
free; background workers are not free; no host Docker for Hermes worker
isolation. A paid instance plus persistent disk could run a web service, but
still lacks host Docker and would cost money.

### 2.8 Beacon Host

Official sources (accessed 2026-12-15):

- <https://beacon.host/>
- <https://beacon.host/pricing>
- <https://beacon.host/llms-full.txt>

Current capability:

- Static hosting for agent-made HTML/files at `<slug>.beacon.host` and
  request-based serverless JavaScript/TypeScript **Cloudflare Workers** at
  `<slug>.worker.beacon.host`; free account (email code, no card) has 10 GB
  file storage, 25 workers, **20,000 worker requests/day**. D1 databases and
  plain-text vars require Beacon Plus ($4/month after first month $1).
- Official docs explicitly exclude this workload: "**Your backend needs a
  long-running process, a container or a TCP database connection**" and
  "**Workers run per request and connect out over HTTP and HTTPS only.**" No
  VMs, containers, Docker, always-on runtime, persistent process, or TCP
  database are offered. Cron triggers are listed but not currently enabled
  (`crons_not_supported` until capability flag; at most once/minute when live);
  workers have 1,000 ms CPU per request (moving to 50 ms).

**Compatibility verdict:** **incompatible / no compute capability**. Beacon is
static file hosting plus request-driven Workers; cannot run the long-lived
Telegram/SQLite/Hermes runtime, Docker, or persistent local state. Could only
host static artifacts/reports if the owner separately wants that.

## 3. Compatibility matrix

Legend: **Yes** = documented capability; **No** = documented absence/forced
behavior; **Partial** = possible only with paid/adapted architecture or owner
conditions; **UNTESTED** = not executed on provider.

| Provider / offer | Always-on process | Persistent disk | Host Docker / worker isolation | Accepted local Ollama `gemma3:4b` fit | Current cost/term | Verdict |
|---|---|---|---|---|---|---|
| Oracle Always Free A1.Flex | Yes (idle reclamation possible) | Yes: 200 GB total block, 50 GB default boot | Yes: Linux VM with host Docker | RAM/CPU fit (2 OCPU/12 GB), ARM64 worker image UNTESTED | Free while in Always Free limits; card + identity + home region; 7-day idle policy | **Closest free candidate; conditional, UNTESTED** |
| Oracle Always Free E2.1.Micro | Yes (idle reclamation possible) | Yes, within 200 GB total | Yes | No: 1/8 OCPU, 1 GB RAM | Free (2 instances) | Not suitable for full accepted path |
| Google Cloud e2-micro | Yes | Yes: 30 GB-months standard PD | Yes: Linux VM with host Docker | No: 0.25 vCPU, 1 GB RAM | Free Forever allowance per billing account; card/billing account required | Incompatible with local-Ollama path; reduced mode only after architecture decision |
| AWS Free Plan | Up to 6 months, then account suspended | EBS only while credits/plan active; no permanent free | Yes (EC2) | Not documented for accepted stack; no current always-free EC2 offer listed | $100 + up to $100 credits; 6 months or credit depletion; data retained 90 days | Not a permanent free host; new customers only |
| Azure Free Account | 30 days credit; 12-month VM allowance | OS disk during term | Yes (B-series VM) | B1s 1 GB too small; B2 burstables are 12-month only | $200/30 days + 750 h/mo per B-size for 12 months; card required | Not permanent; paid after 12 months/credit |
| Azure for Students | 12 months only | Yes during term | Yes (VM) | Same burstable VM limits; 12-month term | $100/12 months; no card; full-time student only | Not permanent; owner student eligibility required |
| Fly.io | Partial: card + autostop disabled; no-card stops after 5 min | Yes: volumes 5 GB max on Free, local single-Machine | **No Docker daemon / no DinD**; static multi-container only | No: $5 allowance covers only 256–512 MB Machine; 1 GB already $6.70 | $1/7-day no-card; $5/mo with card; overage auto-PAYG whole month | Partial only; not accepted as-is |
| Koyeb Free | No: free instance scales to zero after 1 h without inbound traffic | No: volumes cannot attach to free instance; 2 GB local ephemeral | No host Docker/DinD documented | No: 512 MB, 0.1 vCPU | Free web service + 5 h Postgres; card $29 preauth and possible signup charge | Incompatible |
| Render Free | No: web sleeps after 15 min without inbound HTTP/WebSocket | No: free web cannot attach disk; local SQLite lost | No host Docker/DinD documented | No: 512 MB, 0.1 CPU | 750 instance h/month; free only web/static/Postgres/KeyValue | Incompatible |
| Beacon Host | No: request-based Workers only | Static files; D1 only Plus; no local/TCP DB | **No**: no VMs/containers/Docker; long-running backend explicitly unsupported | No | Free static + 20k req/day; Plus $4/mo | No compute capability; incompatible |

## 4. Conclusion

**No free container PaaS in this evaluation can run the accepted architecture
unchanged.** They either sleep/scale to zero without inbound traffic (Koyeb
1 hour, Render 15 minutes), lack attachable persistent storage on the free
tier (Koyeb/Render), and/or have no host Docker daemon for the accepted
disposable Hermes worker. Docker-in-Docker or mounting a Docker socket would be
an unverified architecture change and is not accepted here. Beacon has no
compute product at all.

**The only permanent-free VM candidate documented with enough RAM for the
full accepted runtime + local `gemma3:4b` is Oracle Cloud Always Free A1.Flex
(2 OCPU / 12 GB, ARM64).** It is still conditional:

- owner must create the Oracle account (credit/debit card identity verification,
  one account per person) and select a home region with A1 capacity;
- "out of host capacity" can block launch;
- idle reclamation can remove an Always Free instance if CPU/network/memory stay
  below the 7-day thresholds; no SLA;
- the existing worker image and local Ollama setup must be verified/rebuilt on
  arm64 (UNTESTED);
- it requires the owner's decision to accept these provider risks.

**Google Cloud e2-micro** is the next most stable always-free compute shape
(always-on monthly allowance + 30 GB persistent disk), but its 1 GB RAM / 0.25
vCPU cannot run the accepted local `gemma3:4b` + runtime + worker. It would only
make sense if the owner explicitly changes the architecture to cloud inference
and accepts a reduced-memory host — not current accepted readiness.

**AWS Free Plan and Azure free/student VMs are not permanent free hosts**:
AWS credits/Free Plan end at 6 months (then suspension/deletion), Azure free
credits expire in 30 days and 12-month VM allowances end after 12 months;
students only get $100/12 months. They are migration/experiment options, not a
Phase 6 production target without a paid plan.

**Recommended portable path:** Linux VM with systemd (currently the Oracle
A1.Flex candidate after owner approval), with `/var/lib/sahayak` on persistent
disk, host Docker Engine for the internal proxies + disposable Hermes worker,
and host Ollama `gemma3:4b`. Deployment assets are in
`deploy/cloud/compute/` (see `deploy/cloud/compute/README.md`):

- `vm/bootstrap.sh` — provider-agnostic root preparation/activation reusing the
  existing accepted systemd units unchanged; refuses activation until restored
  state/files/secrets exist; never mints or edits budget/authorization state.
- `vm/cloud-init.yaml` — generic Ubuntu 24.04 prerequisite template (Docker,
  Compose v2, Python 3.12) — no secrets, no app start.
- `providers/oracle/cloud-init.yaml` — optional Oracle Always Free A1 template
  with verified limits/caveats; UNTESTED.

All provider-specific operations (account signup, VM launch, persistent volume,
Docker/Compose install, systemd enable/start, Ollama install/model pull,
arm64 worker image build, real Telegram + real inference) remain **UNTESTED**
until performed with owner account access and approval.

## 5. Owner-only blockers (not performed)

1. **Provider account/billing decisions:** Oracle signup + card/identity
   verification + home-region/capacity selection; GCP billing account/card;
   Azure free/student eligibility or card; AWS new-customer eligibility;
   Fly/Koyeb/Render accounts and cards (Koyeb $29 preauth/possible signup
   charge; Fly $5 overage converts to PAYG). No accounts or credentials were
   created/read by this workstream.
2. **Persistent state migration/restore:** production SQLite + budget/
   authorization ledger must be restored from a verified owner backup into
   `/var/lib/sahayak/data` before activation. This workstream did not touch
   production data, ledgers, or backups and does not mint/renew/delete the
   rolling authorization ledger.
3. **Host secrets:** owner enters real values only on the VM in `/etc/sahayak`
   (`sahayak.env`, `bridge.env`, `hermes-proxy.env`, optional `docker.env`/
   `r2.env`) and creates `/etc/sahayak/hermes-worker.token` matching
   `WORKER_TOKEN` (0640 root:sahayak); never in chat or repo.
4. **Local model + worker image:** owner installs host Ollama and pulls
   `gemma3:4b`, and supplies/rebuilds the accepted `hermes-worker:zk4417`
   base/acceptance image for the target CPU architecture (Oracle A1 is ARM64;
   base image provenance/build is outside this repo). Real VPS-only inference
   acceptance (`ollama_chat/gemma3:4b`) remains UNTESTED.
5. **Execution approval:** no deploy, service enable/start, account creation,
   paid resource, or production change until the owner explicitly approves a
   provider/VM and deployment window.

## 6. Offline validation

Tests in `tests/test_phase06_cloud_compute.py` parse the docs and deployment
assets without network, provider calls, account access, or secret reads:
official URLs and key limits/dates are present, compatibility conclusions are
covered, bootstrap script is syntax-checked (when bash is available) and
statically verified for safe/idempotent behavior (no ledger creation/deletion,
no service start without `--activate`, existing config preservation, no
provider API calls), and cloud-init YAML is valid with no secrets.

```bash
"C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" \
  -m pytest -q tests/test_phase06_cloud_compute.py -p no:cacheprovider
```

Explicit status after this workstream: **local asset validation only; provider
provisioning/deployment UNTESTED; no real provider/network call made.**

## 7. Sources checked (accessed 2026-12-15)

- Oracle Always Free Resources: <https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm>
- Oracle Cloud Free Tier FAQ: <https://www.oracle.com/cloud/free/faq/>
- Google Cloud Free Tier features: <https://docs.cloud.google.com/free/docs/free-cloud-features>
- Google Compute Engine machine families: <https://docs.cloud.google.com/compute/docs/general-purpose-machines>
- AWS Free Tier overview: <https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier.html>
- AWS choosing a plan: <https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html>
- AWS Free page: <https://aws.amazon.com/free/>
- AWS Free Tier FAQs: <https://aws.amazon.com/free/free-tier-faqs/>
- Azure free account: <https://azure.microsoft.com/en-us/free/>
- Azure for Students: <https://azure.microsoft.com/en-us/free/students/>
- Azure free services: <https://azure.microsoft.com/en-us/pricing/free-services>
- Fly.io pricing: <https://docs.fly.io/about/pricing>
- Fly.io Free plan: <https://docs.fly.io/about/free-plan>
- Fly.io autostop/autostart: <https://docs.fly.io/launch/autostop-autostart>
- Fly.io long-running tasks/lifecycle: <https://docs.fly.io/blueprints/long-running-tasks>
- Fly.io volumes: <https://docs.fly.io/volumes/overview>
- Fly.io working with Docker: <https://docs.fly.io/blueprints/working-with-docker>
- Fly.io multi-container Machines: <https://docs.fly.io/machines/guides-examples/multi-container-machines>
- Koyeb pricing: <https://www.koyeb.com/pricing>
- Koyeb pricing FAQ: <https://www.koyeb.com/docs/faqs/pricing>
- Koyeb scale-to-zero: <https://www.koyeb.com/docs/run-and-scale/scale-to-zero>
- Koyeb volumes: <https://www.koyeb.com/docs/reference/volumes>
- Render free tier: <https://render.com/docs/free>
- Render pricing: <https://render.com/pricing>
- Render Docker: <https://render.com/docs/docker>
- Beacon Host: <https://beacon.host/>
- Beacon pricing: <https://beacon.host/pricing>
- Beacon full reference: <https://beacon.host/llms-full.txt>
