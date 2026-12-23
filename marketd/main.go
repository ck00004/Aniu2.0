// Aniu marketd exposes a fixed, read-only subset of gotdx. No broker credentials.
package main

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"github.com/bensema/gotdx"
	"github.com/bensema/gotdx/proto"
	"github.com/bensema/gotdx/types"
	"log"
	"math"
	"net"
	"net/http"
	"os"
	"os/signal"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type feed interface {
	Connect() (*proto.Hello1Reply, error)
	GetServerHeartbeat() (*proto.HeartBeatReply, error)
	StockIndexInfo(uint8, string) (*proto.GetIndexInfoReply, error)
	StockQuotesDetail([]uint8, []string) ([]proto.SecurityQuote, error)
	StockAuction(uint8, string, uint32, uint32) ([]proto.AuctionData, error)
	StockHistoryKLine(uint8, string, uint16, uint32, uint32, int) ([]proto.HistoryKLineBar, error)
}
type gateway struct {
	client feed
	token  string
	slots  chan struct{}
}
type obj = map[string]any

var symbol = regexp.MustCompile("^[0-9]{6}$")
var shanghai = time.FixedZone("Asia/Shanghai", 8*3600)

func market(code string) (uint8, bool) {
	if !symbol.MatchString(code) {
		return 0, false
	}
	switch code[:2] {
	case "60", "68":
		return types.MarketSH.Uint8(), true
	case "00", "30":
		return types.MarketSZ.Uint8(), true
	case "92", "43", "83", "87", "88":
		return types.MarketBJ.Uint8(), true
	}
	return 0, false
}
func price(f float64) bool { return f > 0 && f < 1e7 && !math.IsNaN(f) }
func (g *gateway) acquire(ctx context.Context) bool {
	select {
	case g.slots <- struct{}{}:
		return true
	case <-ctx.Done():
		return false
	}
}
func (g *gateway) release() { <-g.slots }

// Unlike quote helpers, GetServerHeartbeat requires an established connection.
// Connect reuses the current pool, including on subsequent diagnostic requests.
func (g *gateway) heartbeat() (*proto.HeartBeatReply, error) {
	if _, err := g.client.Connect(); err != nil {
		return nil, err
	}
	return g.client.GetServerHeartbeat()
}

func (g *gateway) auction(ctx context.Context, m uint8, code string) ([]proto.AuctionData, string) {
	if !g.acquire(ctx) {
		return nil, "timeout"
	}
	defer g.release()
	// The main feed has no trading date. Never manufacture a date or a share unit.
	data, err := g.client.StockAuction(m, code, 0, 500)
	if err != nil {
		log.Printf("auction feed: %v", err)
		return nil, "upstream"
	}
	if len(data) == 0 {
		return nil, "unavailable"
	}
	if len(data) >= 500 {
		return nil, "truncated"
	}
	sort.SliceStable(data, func(i, j int) bool { return data[i].Time < data[j].Time })
	var last string
	for _, a := range data {
		if _, err := time.Parse("15:04:05", a.Time); err != nil || a.Time == last || !price(a.Price) || (a.Flag != 1 && a.Flag != -1) {
			return nil, "invalid"
		}
		last = a.Time
	}
	return data, "undated"
}
func (g *gateway) overview(ctx context.Context, codes []string, auction bool) (obj, error) {
	if len(codes) == 0 || len(codes) > 50 {
		return nil, errors.New("batch size")
	}
	markets := make([]uint8, len(codes))
	wanted := map[string]bool{}
	for i, c := range codes {
		m, ok := market(c)
		if !ok || wanted[c] {
			return nil, errors.New("invalid symbol")
		}
		markets[i] = m
		wanted[c] = true
	}
	if !g.acquire(ctx) {
		return nil, ctx.Err()
	}
	quotes, err := g.client.StockQuotesDetail(markets, codes)
	g.release()
	if err != nil {
		if !auction {
			return nil, err
		}
		// A pre-open indicative print may be available without a regular quote.
		if g.acquire(ctx) {
			h, heartbeatErr := g.heartbeat()
			g.release()
			if heartbeatErr != nil || h == nil {
				return nil, err
			}
		} else {
			return nil, err
		}
		quotes = nil
	}
	found := map[string]obj{}
	for _, q := range quotes {
		m, ok := market(q.Code)
		if !ok || m != q.Market || !wanted[q.Code] || found[q.Code] != nil {
			return nil, errors.New("identity mismatch")
		}
		if !price(q.PreClose) {
			continue
		}
		item := obj{"symbol": q.Code, "clock": q.ServerTime, "prev_close": q.PreClose, "price": nil}
		if price(q.Price) {
			item["price"] = q.Price
		}
		if price(q.Open) {
			item["open"] = q.Open
		}
		if price(q.High) {
			item["high"] = q.High
		}
		if price(q.Low) {
			item["low"] = q.Low
		}
		found[q.Code] = item
	}
	items := make([]obj, len(codes))
	var workers sync.WaitGroup
	for i, c := range codes {
		item := found[c]
		if item == nil {
			item = obj{"symbol": c, "error": "quote_unavailable"}
		}
		items[i] = item
		if auction {
			workers.Go(func() {
				a, status := g.auction(ctx, markets[i], c)
				item["auction_state"] = status
				if len(a) > 0 {
					item["auction"] = a
				}
			})
		}
	}
	workers.Wait()
	result := obj{"items": items}
	if g.acquire(ctx) {
		if h, err := g.heartbeat(); err == nil && h != nil {
			result["server_day"] = h.Date
		}
		g.release()
	}
	return result, nil
}
func dateNumber(d time.Time) uint32 { n, _ := strconv.Atoi(d.Format("20060102")); return uint32(n) }
func (g *gateway) minutes(ctx context.Context, code, from, to string) (obj, error) {
	m, ok := market(code)
	a, ea := time.ParseInLocation(time.DateOnly, from, shanghai)
	b, eb := time.ParseInLocation(time.DateOnly, to, shanghai)
	if !ok || ea != nil || eb != nil || a.After(b) || b.After(time.Now()) || b.Sub(a) > 7*24*time.Hour {
		return nil, errors.New("range")
	}
	// Split on calendar days as well as the protocol's 1000-record limit.
	var data []obj
	for cursor := a; !cursor.After(b); {
		end := cursor.AddDate(0, 0, 3)
		if end.After(b) {
			end = b
		}
		if !g.acquire(ctx) {
			return nil, ctx.Err()
		}
		rows, err := g.client.StockHistoryKLine(m, code, types.KLINE_TYPE_1MIN, dateNumber(cursor), dateNumber(end), 0)
		g.release()
		if err != nil {
			return nil, fmt.Errorf("minute feed: %w", err)
		}
		if len(rows) >= 1000 {
			return nil, errors.New("unavailable or truncated")
		}
		for _, r := range rows {
			day := dateNumber(r.DateTime)
			if r.Vol > 0 && r.Amount > 0 {
				avg := r.Amount / float64(r.Vol)
				if avg < r.Low*0.97 || avg > r.High*1.03 {
					return nil, errors.New("volume unit conflict")
				}
			}
			if day < dateNumber(cursor) || day > dateNumber(end) || !price(r.Close) || r.DateTime.Second() != 0 {
				return nil, errors.New("invalid bar")
			}
			data = append(data, obj{"time": r.DateTime.Format(time.DateTime), "price": math.Round(r.Close*10000) / 10000, "volume": r.Vol, "amount": r.Amount})
		}
		cursor = end.AddDate(0, 0, 1)
	}
	if len(data) == 0 {
		return nil, errors.New("no bars")
	}
	return obj{"symbol": code, "period": "1m", "adjust": "none", "unit": "shares", "rows": data}, nil
}

func (g *gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != "GET" {
		http.Error(w, "read only", 405)
		return
	}
	if g.token != "" && subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), []byte("Bearer "+g.token)) != 1 {
		http.Error(w, "unauthorized", 401)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 18*time.Second)
	defer cancel()
	q := r.URL.Query()
	var result obj
	var err error
	switch r.URL.Path {
	case "/health":
		result = obj{"service": "aniu-marketd", "version": 1}
	case "/v1/heartbeat":
		if !g.acquire(ctx) {
			http.Error(w, "busy", 503)
			return
		}
		var h *proto.HeartBeatReply
		h, err = g.heartbeat()
		g.release()
		if err == nil {
			if h == nil || h.Date == 0 {
				err = errors.New("invalid heartbeat")
			} else {
				result = obj{"server_day": h.Date}
			}
		}
	case "/v1/indices":
		if !g.acquire(ctx) {
			http.Error(w, "busy", 503)
			return
		}
		defer g.release()
		indices := map[string]obj{}
		for _, i := range []struct {
			m    uint8
			code string
		}{{1, "000001"}, {0, "399001"}, {0, "399006"}} {
			q, e := g.client.StockIndexInfo(i.m, i.code)
			if e != nil || q == nil || q.Market != i.m || q.Code != i.code || !price(q.Close) || !price(q.PreClose) {
				continue
			}
			indices[i.code] = obj{"price": q.Close, "prev_close": q.PreClose, "clock": q.ServerTime, "up": q.UpCount, "down": q.DownCount}
		}
		result = obj{"indices": indices}
		if h, err := g.heartbeat(); err == nil && h != nil {
			result["server_day"] = h.Date
		}
	case "/v1/overview":
		result, err = g.overview(ctx, strings.Split(q.Get("symbols"), ","), q.Get("auction") == "1")
	case "/v1/minutes":
		result, err = g.minutes(ctx, q.Get("symbol"), q.Get("start"), q.Get("end"))
	default:
		http.NotFound(w, r)
		return
	}
	if err != nil {
		log.Printf("%s: %v", r.URL.Path, err)
		reason := "upstream_unavailable"
		if errors.Is(err, gotdx.ErrNoReachableHosts) || strings.Contains(err.Error(), "no connection to any candidate") {
			reason = "upstream_connect_failed"
		} else if errors.Is(err, context.DeadlineExceeded) || os.IsTimeout(err) {
			reason = "upstream_timeout"
		}
		switch err.Error() {
		case "no bars":
			reason = "no_bars"
		case "unavailable or truncated":
			reason = "truncated"
		case "identity mismatch", "invalid heartbeat", "invalid bar", "volume unit conflict", "range", "batch size", "invalid symbol":
			reason = "invalid_data"
		}
		http.Error(w, reason, 502)
		return
	}
	result["source"] = "gotdx"
	result["received_at"] = time.Now().In(shanghai).Format(time.RFC3339)
	data, err := json.Marshal(result)
	if err != nil {
		http.Error(w, "encoding failed", 502)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write(data)
}
func main() {
	addr := flag.String("listen", "127.0.0.1:8765", "private listen address")
	flag.Parse()
	token := os.Getenv("ANIU_GOTDX_TOKEN")
	host, _, err := net.SplitHostPort(*addr)
	if err != nil || (!net.ParseIP(host).IsLoopback() && len(token) < 24) {
		log.Fatal("non-loopback requires ANIU_GOTDX_TOKEN (at least 24 chars)")
	}
	time.Local = shanghai
	hosts := gotdx.MainHostAddresses()
	if v := os.Getenv("ANIU_TDX_HOSTS"); v != "" {
		hosts = strings.Split(v, ",")
	}
	client := gotdx.New(gotdx.WithTCPAddress(hosts[0]), gotdx.WithTCPAddressPool(hosts[1:]...), gotdx.WithTimeoutSec(4), gotdx.WithPoolSize(4))
	defer client.Disconnect()
	srv := &http.Server{Addr: *addr, Handler: &gateway{client, token, make(chan struct{}, 4)}, ReadHeaderTimeout: 5 * time.Second, WriteTimeout: 24 * time.Second, IdleTimeout: 45 * time.Second}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	go func() {
		<-ctx.Done()
		timeout, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(timeout)
	}()
	fmt.Println("Aniu read-only market gateway", *addr)
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Print(err)
	}
}
