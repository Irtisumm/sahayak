# Provider credential onboarding

Credential setup is operator-assisted and terminal-only. There is no public credential portal and raw provider credentials are never accepted by Telegram commands.

## Prerequisites

- Run commands from the Sahayak project root with its Python environment and dependencies available.
- The target owner must already exist in the database with role `owner`; obtain that owner's UUID from the trusted operator workflow.
- `DATABASE_URL` must point to the intended database.
- `MASTER_ENCRYPTION_KEY` must be configured as exactly 32 bytes encoded as 64 hexadecimal characters, and must match the key used by the running Sahayak instance. This CLI does not generate, change, or deploy the master key.
- Use a protected interactive terminal. The credential is read with Python's hidden password prompt; do not pass it as an argument, paste it into chat, or put it in a shell command or script.

## Guided one-shot setup

Run:

```text
python scripts/sahayak_secret.py onboard --owner <owner-uuid> --label <provider-label>
```

Omit `--owner` to be prompted for the owner UUID, or omit `--label` to use `llm-provider`. The tool checks owner role before storing the supplied value in the existing AES-GCM vault, and prints only non-secret metadata with a `vault://<id>` reference. Keep that reference for provider association; it is not the credential itself.

Use the returned reference with the existing owner-only provider command, for example:

```text
/provider add name=<name> provider_type=custom base_url=https://<host>/v1 model=<model> secret_ref=vault://<id>
```

Only metadata and the vault reference go through chat. Provider validation/activation remain separate controlled steps; onboarding does not activate a provider.

## Manage credentials

List the selected owner's provider-credential metadata:

```text
python scripts/sahayak_secret.py list --owner <owner-uuid>
```

Replace a credential while preserving its owner, label, and reference:

```text
python scripts/sahayak_secret.py rotate --owner <owner-uuid> --reference vault://<id>
```

Revoke a credential:

```text
python scripts/sahayak_secret.py revoke --owner <owner-uuid> --reference vault://<id>
```

The `store --owner ... --label ...` command remains available as an operator recovery option. It uses the same hidden input and vault safeguards. List, rotate, and revoke are owner-scoped; unrelated secret purposes are not listed or managed by these commands.
