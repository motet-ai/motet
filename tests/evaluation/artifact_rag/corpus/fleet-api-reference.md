# Fleet Tracking API, version 2

The Fleet Tracking API gives partners the live position and status of Harrow & Finch vehicles carrying their consignments. It is read-only. The base URL is `https://fleet.harrowfinch.example/v2`.

## Authentication

Every request carries two headers:

- `X-HF-Key`: the partner's API key, issued by the integrations team.
- `X-HF-Signature`: an HMAC-SHA256 of the request path and the `X-HF-Timestamp` header, keyed with the partner's signing secret, hex encoded.

Requests whose timestamp is more than five minutes from the server's clock are rejected with status 401 and error code `FLEET-401-SKEW`. A missing or wrong signature is `FLEET-401-SIG`.

## Rate limits

Each key is limited to 600 requests a minute, counted per key across every endpoint. The response headers `X-HF-Limit`, `X-HF-Remaining` and `X-HF-Reset` show the limit, what is left in the current window and the window's end as a Unix time. Over the limit, the API answers 429 with error code `FLEET-429` and a `Retry-After` header in seconds.

## Endpoints

### `GET /vehicles/{vehicle_id}/position`

The vehicle's last reported position.

```json
{
  "vehicle_id": "HF-TRK-0412",
  "reported_at": "2026-03-03T08:14:22Z",
  "latitude": 51.4612,
  "longitude": 0.3554,
  "speed_kmh": 62,
  "heading": 274,
  "ignition": true
}
```

Positions are reported every 30 seconds while the ignition is on and every 15 minutes while it is off. A vehicle whose last report is older than two hours answers 404 with `FLEET-404-STALE`.

### `GET /consignments/{consignment_id}/vehicle`

The vehicle currently carrying a consignment, or 404 `FLEET-404-NOTLOADED` when the consignment has not been scanned onto a vehicle yet.

### `GET /vehicles/{vehicle_id}/route`

The planned stops for the vehicle's current trip, in order, with the estimated arrival at each. Estimates are recomputed every five minutes from live traffic.

## Webhooks

Partners may register a webhook URL for consignment events: `loaded`, `out_for_delivery`, `delivered`, `exception`. Each delivery is a POST with the same `X-HF-Signature` scheme over the body. A delivery is retried on any response other than 2xx: after 1 minute, then 5, 15, 60 and 240 minutes, then it is dropped and recorded as `undeliverable` in the partner console. The retry schedule is fixed and cannot be configured per partner.

## Errors

Every error body has `code`, `message` and `request_id`. Quote the `request_id` when writing to the integrations team. Codes:

| Code | Status | Meaning |
|---|---|---|
| `FLEET-401-SIG` | 401 | Signature missing or wrong |
| `FLEET-401-SKEW` | 401 | Timestamp more than five minutes from server time |
| `FLEET-403-SCOPE` | 403 | The key cannot see this vehicle or consignment |
| `FLEET-404-STALE` | 404 | No position in the last two hours |
| `FLEET-404-NOTLOADED` | 404 | Consignment not yet on a vehicle |
| `FLEET-429` | 429 | Over the per-key limit |

## Versioning

Version 1 of the API is retired on 30 September. Version 2 adds the signature header, the route endpoint and the webhook retry schedule described above. Field additions within version 2 are not announced; field removals and renames get a new version with twelve months' notice.
