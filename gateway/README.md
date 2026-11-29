# gateway: what an API gateway does to one request

The same toy API gateway written twice, in **Java** and in **Go**, and a **Python** load test
that sends both the same traffic and prints one table. It backs the Note
[What an API gateway does to one request](https://najmushsaaquib.com/blog/what-an-api-gateway-does-to-one-request).

Each gateway does four things to every request, in this order:

| Step  | Question                                          | If not          |
| ----- | ------------------------------------------------- | --------------- |
| auth  | Is the bearer token signed by us and not expired? | 401             |
| limit | Has this client used up its requests for now?     | 429             |
| route | Which service owns this path?                     | 404             |
| proxy | Forward it and wait, at most 2 s                  | 504 / 502       |

Every response says how long each step took in a `Server-Timing` header, so the gateway
measures itself and the load test only has to read it.

```
upstream/main.go    the service behind the gateway; ?delay=40 makes it take 40 ms
go/main.go          the Go gateway (net/http)                       :8082
java/Gateway.java   the Java gateway (JDK HttpServer, virtual threads) :8081
loadtest/run.py     builds, starts, loads, prints the table
```

Standard library only, everywhere. No frameworks, nothing to install beyond the toolchains.

## Run it

Needs Go 1.23+, JDK 21+ and Python 3.10+.

```bash
python3 loadtest/run.py                     # 2,000 req/s, 10 s per row (~2.5 min)
python3 loadtest/run.py --rps 500 --seconds 5
```

## What it found

One run on an 8-core M-series laptop, everything on loopback, 2,000 req/s
([full table](results/2000rps.md), [raw](results/2000rps.json)):

| What                                   | Java     | Go       |
| -------------------------------------- | -------- | -------- |
| auth + limit + route, gateway's own    | ~6 µs    | ~6 µs    |
| Added at p50, service takes 0 ms       | +0.24 ms | +0.15 ms |
| Added at p50, service takes 40 ms      | +0.38 ms | +0.05 ms |
| Rejected with 401, p50 at the client   | 0.63 ms  | 0.30 ms  |
| One client at 2,000 req/s, let through | 1,099    | 1,099    |

- **The checks are almost free.** Verifying a signed token, a token bucket and a prefix match
  take microseconds. What costs is the extra network hop to the service.
- **Saying no is cheap.** A 401 or 429 never reaches the service and comes back faster than
  a request that passes.
- **The limiter does exactly its arithmetic.** 100 burst + 100/s × 10 s = 1,100; it let 1,099
  through and turned away the other 18,902.
- **Java and Go land close.** Go is a little quicker on the hop here; both are far below the
  noise of the Python client (~0.5 ms).

## Honest limits

- Loopback only: a real hop between machines costs more than 0.2 ms.
- The load test is Python; it is slow, but equally slow for every target, and the gateways'
  own step timings come from `Server-Timing`, not the client.
- Auth here is a local HMAC check. Gateways that call out to an identity service per request
  pay milliseconds there, which is the case to cache for.
- One process, in-memory limits, no TLS. A toy, on purpose.

## License

MIT
