// The service behind the gateway. It waits ?delay= milliseconds, then answers with a little
// JSON, so the load test can pretend to be a fast or a slow backend.
package main

import (
	"fmt"
	"log"
	"net/http"
	"os"
	"strconv"
	"time"
)

func main() {
	port := os.Getenv("PORT")
	if port == "" {
		port = "9000"
	}
	http.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if ms, err := strconv.Atoi(r.URL.Query().Get("delay")); err == nil && ms > 0 {
			time.Sleep(time.Duration(ms) * time.Millisecond)
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"ok":true,"path":%q,"client":%q}`, r.URL.Path, r.Header.Get("X-Client-Id"))
	})
	log.Printf("upstream on :%s", port)
	log.Fatal(http.ListenAndServe("127.0.0.1:"+port, nil))
}
