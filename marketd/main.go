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
	GetSecurityBars(uint16, uint8, string, uint16, uint16) (*proto.GetSecurityBarsReply, error)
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

// Record the upstream day or a bounded diagnostic. Never substitute the local date.
func (g *gateway) attachServerDay(result obj) {
	h, err := g.heartbeat()
	switch {
	case err != nil:
		result["day_error"] = "heartbeat_failed"
	case h == nil:
		result["day_error"] = "empty_heartbeat"
	case h.Date == 0:
		result["server_day"] = h.Date
		result["day_error"] = "invalid_heartbeat"
	default:
		result["server_day"] = h.Date
	}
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
		g.attachServerDay(result)
		g.release()
	} else {
		result["day_error"] = "busy"
	}
	return result, nil
}
func dateNumber(d time.Time) uint32 { n, _ := strconv.Atoi(d.Format("20060102")); return uint32(n) }

const minuteTolerance = 120 * time.Second

// Use a verified same-symbol snapshot taken BEFORE the K-line request. An HTTP
// response received across a minute boundary cannot finalize an earlier sample.
func minuteReference(now time.Time, day uint32, clock string) (time.Time, string) {
	now = now.In(shanghai).Truncate(time.Second)
	if day == dateNumber(now) {
		at, err := time.ParseInLocation(time.DateTime, now.Format(time.DateOnly)+" "+clock, shanghai)
		if err == nil && now.Sub(at) <= minuteTolerance && at.Sub(now) <= 5*time.Second {
			return at, "quote"
		}
	}
	return now, "gateway"
}

func withinMinuteWindow(at, end time.Time) bool {
	if !end.After(at) {
		return true
	}
	if end.Sub(at) > minuteTolerance || dateNumber(at) != dateNumber(end) {
		return false
	}
	startHM, endHM := at.Hour()*100+at.Minute(), end.Hour()*100+end.Minute()
	return (startHM >= 930 && endHM <= 1130) || (startHM >= 1300 && endHM <= 1500)
}

func (g *gateway) minutes(ctx context.Context, code, from, to string, snapshot obj) (obj, error) {
	m, ok := market(code)
	a, ea := time.ParseInLocation(time.DateOnly, from, shanghai)
	b, eb := time.ParseInLocation(time.DateOnly, to, shanghai)
	if !ok || ea != nil || eb != nil || a.After(b) || b.After(time.Now()) || b.Sub(a) > 7*24*time.Hour {
		return nil, errors.New("range")
	}
	if snapshot == nil && dateNumber(b) == dateNumber(time.Now().In(shanghai)) {
		// A quote outage must not prevent independent historical reads.
		if overview, err := g.overview(ctx, []string{code}, false); err == nil {
			snapshot = overview["items"].([]obj)[0]
			snapshot["server_day"] = overview["server_day"]
		}
	}
	day, _ := snapshot["server_day"].(uint32)
	clock, _ := snapshot["clock"].(string)
	asOf, source := minuteReference(time.Now(), day, clock)
	return g.minuteSeries(ctx, m, code, a, b, asOf, source)
}

func (g *gateway) minuteSeries(ctx context.Context, m uint8, code string, a, b, asOf time.Time, source string) (obj, error) {
	// Split on calendar days as well as the protocol's 1000-record limit.
	var bars []proto.HistoryKLineBar
	today := dateNumber(asOf)
	hasToday := false
	for cursor := a; !cursor.After(b); {
		end := cursor.AddDate(0, 0, 3)
		if end.After(b) {
			end = b
		}
		if ctx.Err() != nil || !g.acquire(ctx) {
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
			if day < dateNumber(cursor) || day > dateNumber(end) {
				return nil, errors.New("invalid bar")
			}
			hasToday = hasToday || day == today
		}
		bars = append(bars, rows...)
		cursor = end.AddDate(0, 0, 1)
	}

	// Only fill an empty recent interval or a completely absent current day.
	// Never replace a non-empty day or retry a rejected payload as empty.
	path := "history"
	recent := dateNumber(a) >= dateNumber(asOf.AddDate(0, 0, -7))
	missingToday := dateNumber(b) == today && !hasToday
	if recent && (len(bars) == 0 || missingToday) {
		start := dateNumber(a)
		if len(bars) > 0 {
			start = today
		}
		extra, err := g.recentMinutes(ctx, m, code, start, dateNumber(b), today)
		log.Printf("minutes symbol=%s start=%s end=%s history_rows=%d security_start=%d security_rows=%d error=%v",
			code, a.Format(time.DateOnly), b.Format(time.DateOnly), len(bars), start, len(extra), err)
		if err != nil {
			return nil, err
		}
		if len(bars) == 0 && len(extra) == 0 {
			return nil, errNoBarsBoth
		}
		if len(extra) > 0 {
			path = "security_bars"
			if len(bars) > 0 {
				path = minuteCapability
			}
			bars = append(bars, extra...)
		}
	}

	var data []obj
	var previous time.Time
	quarantined := 0
	for _, r := range bars {
		if r.Vol > 1e12 || math.IsNaN(r.Amount) || math.IsInf(r.Amount, 0) || r.Amount < 0 {
			return nil, errors.New("invalid bar")
		}
		if r.Vol > 0 && r.Amount > 0 {
			avg := r.Amount / float64(r.Vol)
			if avg < r.Low*0.97 || avg > r.High*1.03 {
				return nil, errors.New("volume unit conflict")
			}
		}
		if !price(r.Close) || r.DateTime.Second() != 0 {
			return nil, errors.New("invalid bar")
		}
		// gotdx provides exchange wall time. Keep the same label on the wire.
		label := r.DateTime.Format(time.DateTime)
		endTime, err := time.ParseInLocation(time.DateTime, label, shanghai)
		if err != nil || !endTime.After(previous) {
			return nil, errors.New("invalid bar")
		}
		previous = endTime
		if !withinMinuteWindow(asOf, endTime) {
			quarantined++
			continue
		}
		closed, state := !endTime.After(asOf), "closed"
		if !closed {
			state = "forming"
		}
		data = append(data, obj{
			"time": label, "price": math.Round(r.Close*10000) / 10000,
			"volume": r.Vol, "amount": r.Amount, "is_closed": closed, "status": state,
		})
	}
	if len(data) == 0 && quarantined != 0 {
		return nil, errors.New("invalid bar")
	}
	if len(data) == 0 {
		return nil, errors.New("no bars")
	}
	return obj{"symbol": code, "period": "1m", "adjust": "none", "unit": "shares",
		"minute_path": path, "as_of": asOf.Format(time.RFC3339), "clock_source": source, "quarantined": quarantined, "rows": data}, nil
}

// closedSessionVWAP is not exchange cumulative VWAP. It is the weighted
// mean across ALL completed regular-session end-labelled minutes through asOf.
// Reject ambiguous nonzero opening-boundary rows, missing minutes, or invalid units.
func closedSessionVWAP(rows []obj, asOf time.Time) obj {
	day := asOf.Format(time.DateOnly)
	expected := map[string]bool{}
	for _, opening := range []string{"09:30:00", "13:00:00"} {
		start, err := time.ParseInLocation(time.DateTime, day+" "+opening, shanghai)
		if err != nil {
			return nil
		}
		for i := 1; i <= 120; i++ {
			label := start.Add(time.Duration(i) * time.Minute)
			if !label.After(asOf) {
				expected[label.Format(time.DateTime)] = true
			}
		}
	}
	if len(expected) == 0 {
		return nil
	}
	count := len(expected)
	var volume uint64
	var amount float64
	for _, row := range rows {
		label, ok := row["time"].(string)
		if !ok || !strings.HasPrefix(label, day+" ") {
			return nil
		}
		if row["is_closed"] != true {
			continue
		}
		v, vok := row["volume"].(uint64)
		a, aok := row["amount"].(float64)
		if !vok || !aok || !isFiniteAmount(a) || (v == 0) != (a == 0) {
			return nil
		}
		if !expected[label] {
			if (label == day+" 09:30:00" || label == day+" 13:00:00") && v == 0 {
				continue
			}
			return nil
		}
		delete(expected, label)
		if v > 1e12 || volume > ^uint64(0)-v {
			return nil
		}
		volume += v
		amount += a
	}
	if len(expected) != 0 || volume == 0 || !isFiniteAmount(amount) || !price(amount/float64(volume)) {
		return nil
	}
	return obj{"scope": "closed_regular_session_minutes", "as_of": asOf.Format(time.RFC3339),
		"closed_minutes": count, "expected_minutes": count, "volume_shares": volume, "amount_yuan": amount,
		"price": amount / float64(volume)}
}

func isFiniteAmount(a float64) bool { return !math.IsNaN(a) && !math.IsInf(a, 0) && a >= 0 }

// Optional live context reuses verified batch quotes and the existing four slots.
// A failed minute request is independent of quote coverage.
func (g *gateway) attachMinutes(ctx context.Context, overview obj) {
	now := time.Now().In(shanghai)
	day, ok := overview["server_day"].(uint32)
	if !ok || day != dateNumber(now) {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, 7*time.Second)
	defer cancel()
	date := now.Format(time.DateOnly)
	var wg sync.WaitGroup
	for _, item := range overview["items"].([]obj) {
		if item["price"] == nil {
			continue
		}
		wg.Go(func() {
			ref := obj{"server_day": day, "clock": item["clock"]}
			doc, err := g.minutes(ctx, item["symbol"].(string), date, date, ref)
			if err != nil {
				item["minute_error"] = failureReason(err)
				log.Printf("overview minutes symbol=%s date=%s: %v", item["symbol"], date, err)
				return
			}
			rows := doc["rows"].([]obj)
			// Compute only from the complete validated closed regular-session
			// minute set; never infer a day VWAP from the three-bar wire sample.
			if ref, err := time.Parse(time.RFC3339, doc["as_of"].(string)); err == nil && doc["quarantined"] == 0 {
				if metric := closedSessionVWAP(rows, ref.In(shanghai)); metric != nil {
					doc["closed_session_vwap"] = metric
				}
			}
			// At most two unclosed bars plus the latest closed bar.
			doc["rows"] = rows[max(0, len(rows)-3):]
			item["minutes"] = doc
		})
	}
	wg.Wait()
}

func failureReason(err error) string {
	reason := "upstream_unavailable"
	if errors.Is(err, gotdx.ErrNoReachableHosts) || strings.Contains(err.Error(), "no connection to any candidate") {
		reason = "upstream_connect_failed"
	} else if errors.Is(err, context.DeadlineExceeded) || os.IsTimeout(err) {
		reason = "upstream_timeout"
	}
	if errors.Is(err, errNoBarsBoth) {
		return "no_bars_both"
	}
	switch err.Error() {
	case "no bars":
		reason = "no_bars"
	case "unavailable or truncated":
		reason = "truncated"
	case "identity mismatch", "invalid heartbeat", "invalid bar", "volume unit conflict", "range", "batch size", "invalid symbol":
		reason = "invalid_data"
	}
	return reason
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
		result = obj{"service": "aniu-marketd", "version": 1, "minute_capability": minuteCapability}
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
		g.attachServerDay(result)
	case "/v1/overview":
		result, err = g.overview(ctx, strings.Split(q.Get("symbols"), ","), q.Get("auction") == "1")
		if err == nil && q.Get("minutes") == "1" {
			g.attachMinutes(ctx, result)
		}
	case "/v1/minutes":
		result, err = g.minutes(ctx, q.Get("symbol"), q.Get("start"), q.Get("end"), nil)
	default:
		http.NotFound(w, r)
		return
	}
	if err != nil {
		log.Printf("%s: %v", r.URL.Path, err)
		http.Error(w, failureReason(err), 502)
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
