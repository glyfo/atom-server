# Atom Server jobs API (API_VERSION 1)

Long work (image generation, HyperFrames render) runs as a **job**. The request returns at once; the client polls and downloads.

| Call | Meaning |
| --- | --- |
| `POST /jobs` | Body `{kind: "image"\|"render", input: {...}, idempotency_key?: "1-128 chars"}`. `202` with `created: true` for a new job, `200` with `created: false` when the same `(kind, key)` already has a live or succeeded job. A failed or cancelled job does not hold its key. |
| `GET /jobs/<id>` | State (`queued`, `running`, `succeeded`, `failed`, `cancelled`), progress, ETA, error. |
| `GET /jobs/<id>/result` | The artifact, with `Content-Length`, `ETag`, `X-Content-SHA256` and single `Range` support (206, 416). |
| `DELETE /jobs/<id>` | Cancel. |

Every request may carry `X-Request-Id`; the server echoes it and writes it in the log lines.

## Health

* `/health` needs the token and says the server is up (`api_version` included).
* `/ready` says `{ready, bootstrap, capabilities_ready}`: whether work can be admitted.
* `/status` adds `activity`: active jobs and the GPU holders (kind, owner, held and remaining seconds).

## Safety nets

The GPU is held through a **lease** with an expiry; a watchdog frees expired leases and cancels the owning job. Jobs time out at their deadline, are marked stalled after 30 min without progress, and are removed one hour after finishing.
