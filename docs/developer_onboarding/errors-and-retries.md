# Errors and retries

Every failure your app can meet, whether to try again, and what to show.

## One shape

A failed request answers with its real HTTP status and one body:

```json
{
  "detail": "Your workspace is starting up. Try again in a few seconds.",
  "code": "tenant_waking",
  "retryable": true,
  "retry_after_seconds": 10
}
```

`detail` is written for the person: show it as it is. Branch on `code`, which is stable. `retryable` says whether the same request can succeed later, and `retry_after_seconds` when (also sent as a `Retry-After` header).

With the client you do not parse this. A failed turn does not throw: its message has `status: "error"` and `turnErrorOf(message)` gives `code`, `message`, `retryable` and `retryAfterSeconds`. Every other call throws `MotetApiError`, whose `info` has the same fields. `retryAfterHint(error)` words the wait ("Try again in 10 seconds.").

## What to do about each

| `code` | Status | What happened | Your app |
|---|---|---|---|
| `tenant_waking` | 503 | The organization was asleep and is starting | Show "Starting up", wait `retry_after_seconds`, send again. Not an error to the person |
| `no_worker_available`, `service_recovering`, `unavailable` | 503 | Motet cannot take the request right now | Offer **Try again** after the wait |
| `timeout` | 504 | The work ran past its time limit | Offer **Try again**; the person may want to ask for less |
| `rate_limited` | 429 | Too many requests | Wait `retry_after_seconds`, then send again |
| `budget_exceeded` | 429 | A spending limit refused a model call | Show the message, which names the limit and when it resets. Do not retry before then |
| `model_key_needed` | 409 | No key is set for the provider of the model the agent uses, or the organization's allowance for the platform's keys is used up | Show the message, which says which key and where an admin adds it. Retrying does not help |
| `unauthorized` | 401 | The user's token expired or was revoked (`detail` `token revoked`: it was issued before the organization's admin signed the person out or enabled them again), or no enabled provider of the organization verifies it (wrong issuer, audience or key, or the provider is disabled) | Get a new token from your own sign-in and send again. If that fails, your sign-in is not connected to the organization |
| `organization_required` | 400 | The request named no organization | Set `organization` on the access |
| `access_denied` | 403 | A route your users may not call, a page on an origin the provider does not list (a browser reports a blocked cross-origin request), or a person the organization's admin disabled (the message says so) | A fault in your app, not something to show the person. For a disabled person, close the agent for them: a new token does not help until the admin enables them |
| `invalid_request` | 400 | The request cannot run as sent, such as an agent not allowed on the surface | A fault in your app |
| `agent_not_found`, `conversation_not_found` | 404 | An id that does not exist | Start a new conversation, or list the agents again |
| `turn_failed`, `internal_error` | 500 | The work failed | Show the message and offer **Try again** once |

Two more come from the client, not the API:

| `code` | What happened | Your app |
|---|---|---|
| `stream_lost` | The connection dropped and could not be re-established. The turn is still running | Offer to reload the conversation. Never retry: that starts a second turn |
| `network_error` | The request never reached Motet | Offer **Try again** |

## A dropped connection is not a failure

The client reattaches to a running turn after the last event it saw, waiting 1, 2, 4, 8, 15 and 30 seconds between attempts, and the reply carries on where it left off. Only when every attempt fails does the reply end with `stream_lost`.

## A turn can take minutes

An agent that searches, reads and runs code may work for several minutes. The stream stays open and keeps reporting what it is doing ([Draw a turn](./draw-a-turn.md)). Show progress, and keep **Stop** within reach: `stop()` cancels the turn on the server and keeps the text it had.

## The limits

- **There is no published number for the rate limit.** The answer says how long to wait.
- **A spending limit on your sign-in stops every one of your users together** until the period ends or an admin raises it.
- **Nothing in the API or the stream is promised to stay the same between releases.** Motet is pre-1.0.

[API Reference](./api-reference.md#errors) has the codes for routes an app does not usually call.
