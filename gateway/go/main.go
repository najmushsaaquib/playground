// A toy API gateway in Go: the same four steps as java/Gateway.java, in the same order.
//
//	auth   → is the bearer token signed by us and not expired?   no → 401
//	limit  → has this client used up its requests for now?       yes → 429
//	route  → which service owns this path?                        none → 404
//	proxy  → forward it, wait at most 2 s                         timeout → 504, error → 502
//
// Every response carries a Server-Timing header with how long each step took, so you can see
// the gateway's own cost in your browser's dev tools or in the load test.
//
// Standard library only. Not for production: one process, in-memory limits, no TLS.
package main

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

type route struct {
	prefix   string
	upstream string
}

var (
	secret = []byte(env("SECRET", "lab-secret"))
	rate   = envFloat("RATE", 100)  // requests per second, per client
	burst  = envFloat("BURST", 100) // how many a client can send at once
	routes = []route{{"/orders", env("UPSTREAM", "http://127.0.0.1:9000")}}

	buckets sync.Map // client id → *bucket
	client  = &http.Client{Transport: &http.Transport{
		MaxIdleConns:        1024,
		MaxIdleConnsPerHost: 1024,
		IdleConnTimeout:     90 * time.Second,
	}}
)

func main() {
	port := env("PORT", "8082")
	log.Printf("go gateway on :%s", port)
	log.Fatal(http.ListenAndServe("127.0.0.1:"+port, http.HandlerFunc(handle)))
}

func handle(w http.ResponseWriter, r *http.Request) {
	t := &timing{last: time.Now()}

	sub, ok := authenticate(r.Header.Get("Authorization"))
	t.mark("auth")
	if !ok {
		reply(w, t, http.StatusUnauthorized, "application/json", []byte(`{"error":"unauthorized"}`))
		return
	}

	allowed := allow(sub)
	t.mark("limit")
	if !allowed {
		w.Header().Set("Retry-After", "1")
		reply(w, t, http.StatusTooManyRequests, "application/json", []byte(`{"error":"slow down"}`))
		return
	}

	rt, found := match(r.URL.Path)
	t.mark("route")
	if !found {
		reply(w, t, http.StatusNotFound, "application/json", []byte(`{"error":"no route"}`))
		return
	}

	status, ctype, body := proxy(r, rt, sub)
	t.mark("upstream")
	reply(w, t, status, ctype, body)
}

// authenticate checks a JWT-shaped token: base64url("sub:exp") + "." + base64url(HMAC-SHA256).
func authenticate(header string) (string, bool) {
	tok, ok := strings.CutPrefix(header, "Bearer ")
	if !ok {
		return "", false
	}
	payload, sig, ok := strings.Cut(tok, ".")
	if !ok {
		return "", false
	}
	mac := hmac.New(sha256.New, secret)
	mac.Write([]byte(payload))
	want := base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
	if !hmac.Equal([]byte(sig), []byte(want)) {
		return "", false
	}
	raw, err := base64.RawURLEncoding.DecodeString(payload)
	if err != nil {
		return "", false
	}
	i := strings.LastIndexByte(string(raw), ':')
	if i < 0 {
		return "", false
	}
	exp, err := strconv.ParseInt(string(raw[i+1:]), 10, 64)
	if err != nil || exp < time.Now().Unix() {
		return "", false
	}
	return string(raw[:i]), true
}

// allow is a token bucket per client: it refills at `rate` per second, up to `burst`.
type bucket struct {
	mu     sync.Mutex
	tokens float64
	last   time.Time
}

func allow(sub string) bool {
	v, _ := buckets.LoadOrStore(sub, &bucket{tokens: burst, last: time.Now()})
	b := v.(*bucket)
	b.mu.Lock()
	defer b.mu.Unlock()
	now := time.Now()
	b.tokens = min(burst, b.tokens+now.Sub(b.last).Seconds()*rate)
	b.last = now
	if b.tokens < 1 {
		return false
	}
	b.tokens--
	return true
}

// match picks the longest route prefix that owns the path.
func match(path string) (route, bool) {
	var best route
	found := false
	for _, rt := range routes {
		if (path == rt.prefix || strings.HasPrefix(path, rt.prefix+"/")) && len(rt.prefix) > len(best.prefix) {
			best, found = rt, true
		}
	}
	return best, found
}

func proxy(r *http.Request, rt route, sub string) (int, string, []byte) {
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, r.Method, rt.upstream+r.URL.RequestURI(), r.Body)
	if err != nil {
		return http.StatusBadGateway, "application/json", []byte(`{"error":"bad gateway"}`)
	}
	for _, h := range []string{"Content-Type", "Accept"} {
		if v := r.Header.Get(h); v != "" {
			req.Header.Set(h, v)
		}
	}
	req.Header.Set("X-Request-Id", requestID())
	req.Header.Set("X-Client-Id", sub)

	resp, err := client.Do(req)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			return http.StatusGatewayTimeout, "application/json", []byte(`{"error":"upstream timed out"}`)
		}
		return http.StatusBadGateway, "application/json", []byte(`{"error":"bad gateway"}`)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return http.StatusBadGateway, "application/json", []byte(`{"error":"bad gateway"}`)
	}
	return resp.StatusCode, resp.Header.Get("Content-Type"), body
}

func reply(w http.ResponseWriter, t *timing, status int, ctype string, body []byte) {
	w.Header().Set("Server-Timing", strings.Join(t.parts, ", "))
	if ctype != "" {
		w.Header().Set("Content-Type", ctype)
	}
	w.WriteHeader(status)
	w.Write(body)
}

// timing records how long each step took, for the Server-Timing header.
type timing struct {
	last  time.Time
	parts []string
}

func (t *timing) mark(name string) {
	now := time.Now()
	t.parts = append(t.parts, fmt.Sprintf("%s;dur=%.3f", name, float64(now.Sub(t.last).Nanoseconds())/1e6))
	t.last = now
}

func requestID() string {
	b := make([]byte, 16)
	rand.Read(b)
	return hex.EncodeToString(b)
}

func env(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

func envFloat(key string, fallback float64) float64 {
	if v, err := strconv.ParseFloat(os.Getenv(key), 64); err == nil {
		return v
	}
	return fallback
}
