import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.net.http.HttpTimeoutException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;

/**
 * A toy API gateway in Java: the same four steps as go/main.go, in the same order.
 *
 * <pre>
 *   auth   → is the bearer token signed by us and not expired?   no → 401
 *   limit  → has this client used up its requests for now?       yes → 429
 *   route  → which service owns this path?                        none → 404
 *   proxy  → forward it, wait at most 2 s                         timeout → 504, error → 502
 * </pre>
 *
 * Every response carries a Server-Timing header with how long each step took.
 *
 * JDK only (21+): the built-in HttpServer, java.net.http.HttpClient, one virtual thread per
 * request. Not for production: one process, in-memory limits, no TLS.
 *
 *   javac -d bin/java java/Gateway.java && java -cp bin/java Gateway
 */
public final class Gateway {

    record Route(String prefix, String upstream) {}

    static final byte[] SECRET = env("SECRET", "lab-secret").getBytes(StandardCharsets.UTF_8);
    static final double RATE = Double.parseDouble(env("RATE", "100"));   // per second, per client
    static final double BURST = Double.parseDouble(env("BURST", "100")); // at once
    static final List<Route> ROUTES =
            List.of(new Route("/orders", env("UPSTREAM", "http://127.0.0.1:9000")));

    static final ConcurrentHashMap<String, Bucket> BUCKETS = new ConcurrentHashMap<>();
    static final HttpClient CLIENT = HttpClient.newBuilder()
            .version(HttpClient.Version.HTTP_1_1)
            .connectTimeout(Duration.ofSeconds(1))
            .executor(Executors.newVirtualThreadPerTaskExecutor())
            .build();
    static final Mac MAC_PROTOTYPE = hmac();

    public static void main(String[] args) throws IOException {
        int port = Integer.parseInt(env("PORT", "8081"));
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", port), 1024);
        server.createContext("/", Gateway::handle);
        server.setExecutor(Executors.newVirtualThreadPerTaskExecutor());
        server.start();
        System.out.println("java gateway on :" + port);
    }

    static void handle(HttpExchange ex) {
        try (ex) {
            Timing t = new Timing();

            Optional<String> sub = authenticate(ex.getRequestHeaders().getFirst("Authorization"));
            t.mark("auth");
            if (sub.isEmpty()) {
                reply(ex, t, 401, "application/json", "{\"error\":\"unauthorized\"}");
                return;
            }

            boolean allowed = allow(sub.get());
            t.mark("limit");
            if (!allowed) {
                ex.getResponseHeaders().set("Retry-After", "1");
                reply(ex, t, 429, "application/json", "{\"error\":\"slow down\"}");
                return;
            }

            Optional<Route> route = match(ex.getRequestURI().getRawPath());
            t.mark("route");
            if (route.isEmpty()) {
                reply(ex, t, 404, "application/json", "{\"error\":\"no route\"}");
                return;
            }

            Proxied res = proxy(ex, route.get(), sub.get());
            t.mark("upstream");
            reply(ex, t, res.status, res.contentType, res.body);
        } catch (IOException e) {
            // the client went away; nothing left to tell it
        }
    }

    /** A JWT-shaped token: base64url("sub:exp") + "." + base64url(HMAC-SHA256). */
    static Optional<String> authenticate(String header) {
        if (header == null || !header.startsWith("Bearer ")) return Optional.empty();
        String token = header.substring(7);
        int dot = token.indexOf('.');
        if (dot < 0) return Optional.empty();
        String payload = token.substring(0, dot);
        String sig = token.substring(dot + 1);

        Mac mac;
        try {
            mac = (Mac) MAC_PROTOTYPE.clone();
        } catch (CloneNotSupportedException e) {
            mac = hmac();
        }
        byte[] want = Base64.getUrlEncoder().withoutPadding()
                .encode(mac.doFinal(payload.getBytes(StandardCharsets.US_ASCII)));
        if (!MessageDigest.isEqual(want, sig.getBytes(StandardCharsets.US_ASCII))) return Optional.empty();

        try {
            String raw = new String(Base64.getUrlDecoder().decode(payload), StandardCharsets.UTF_8);
            int i = raw.lastIndexOf(':');
            if (i < 0) return Optional.empty();
            long exp = Long.parseLong(raw.substring(i + 1));
            if (exp < System.currentTimeMillis() / 1000) return Optional.empty();
            return Optional.of(raw.substring(0, i));
        } catch (IllegalArgumentException e) { // bad base64 or a bad number
            return Optional.empty();
        }
    }

    /** A token bucket per client: it refills at RATE per second, up to BURST. */
    static final class Bucket {
        double tokens = BURST;
        long last = System.nanoTime();
    }

    static boolean allow(String sub) {
        Bucket b = BUCKETS.computeIfAbsent(sub, k -> new Bucket());
        synchronized (b) {
            long now = System.nanoTime();
            b.tokens = Math.min(BURST, b.tokens + (now - b.last) / 1e9 * RATE);
            b.last = now;
            if (b.tokens < 1) return false;
            b.tokens -= 1;
            return true;
        }
    }

    /** The longest route prefix that owns the path. */
    static Optional<Route> match(String path) {
        Route best = null;
        for (Route r : ROUTES) {
            boolean owns = path.equals(r.prefix()) || path.startsWith(r.prefix() + "/");
            if (owns && (best == null || r.prefix().length() > best.prefix().length())) best = r;
        }
        return Optional.ofNullable(best);
    }

    record Proxied(int status, String contentType, String body) {}

    static Proxied proxy(HttpExchange ex, Route route, String sub) throws IOException {
        URI in = ex.getRequestURI();
        String target = route.upstream() + in.getRawPath() + (in.getRawQuery() == null ? "" : "?" + in.getRawQuery());
        byte[] body = ex.getRequestBody().readAllBytes();

        HttpRequest.Builder req = HttpRequest.newBuilder(URI.create(target))
                .timeout(Duration.ofSeconds(2))
                .method(ex.getRequestMethod(), body.length == 0
                        ? HttpRequest.BodyPublishers.noBody()
                        : HttpRequest.BodyPublishers.ofByteArray(body))
                .header("X-Request-Id", UUID.randomUUID().toString())
                .header("X-Client-Id", sub);
        for (String h : List.of("Content-Type", "Accept")) {
            String v = ex.getRequestHeaders().getFirst(h);
            if (v != null) req.header(h, v);
        }

        try {
            HttpResponse<String> res = CLIENT.send(req.build(), HttpResponse.BodyHandlers.ofString());
            return new Proxied(res.statusCode(), res.headers().firstValue("Content-Type").orElse(null), res.body());
        } catch (HttpTimeoutException e) {
            return new Proxied(504, "application/json", "{\"error\":\"upstream timed out\"}");
        } catch (IOException e) {
            return new Proxied(502, "application/json", "{\"error\":\"bad gateway\"}");
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return new Proxied(502, "application/json", "{\"error\":\"bad gateway\"}");
        }
    }

    static void reply(HttpExchange ex, Timing t, int status, String contentType, String body) throws IOException {
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        ex.getResponseHeaders().set("Server-Timing", t.header());
        if (contentType != null) ex.getResponseHeaders().set("Content-Type", contentType);
        ex.sendResponseHeaders(status, bytes.length == 0 ? -1 : bytes.length);
        if (bytes.length > 0) ex.getResponseBody().write(bytes);
    }

    /** How long each step took, for the Server-Timing header. */
    static final class Timing {
        private long last = System.nanoTime();
        private final List<String> parts = new ArrayList<>(4);

        void mark(String name) {
            long now = System.nanoTime();
            parts.add(String.format("%s;dur=%.3f", name, (now - last) / 1e6));
            last = now;
        }

        String header() {
            return String.join(", ", parts);
        }
    }

    static Mac hmac() {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(SECRET, "HmacSHA256"));
            return mac;
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    static String env(String key, String fallback) {
        String v = System.getenv(key);
        return v == null || v.isEmpty() ? fallback : v;
    }
}
