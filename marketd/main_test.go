package main

import (
	"encoding/json"
	"errors"
	"github.com/bensema/gotdx/proto"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"
)

type sample struct {
	pages   int
	invalid bool
}

func (f *sample) GetSecurityBars(uint16, uint8, string, uint16, uint16) (*proto.GetSecurityBarsReply, error) {
	return nil, errors.New("unexpected security bars request")
}

func (f *sample) Connect() (*proto.Hello1Reply, error) { return nil, nil }

func (f *sample) GetServerHeartbeat() (*proto.HeartBeatReply, error) {
	return &proto.HeartBeatReply{Date: 20260105}, nil
}
func (f *sample) StockIndexInfo(m uint8, code string) (*proto.GetIndexInfoReply, error) {
	return &proto.GetIndexInfoReply{Market: m, Code: code, Close: 3333, PreClose: 3300}, nil
}
func (f *sample) StockQuotesDetail(m []uint8, c []string) ([]proto.SecurityQuote, error) {
	code := c[0]
	if f.invalid {
		code = "600002"
	}
	return []proto.SecurityQuote{{Code: code, Market: m[0], Price: 10, PreClose: 9, ServerTime: "09:22:50"}}, nil
}
func (f *sample) StockAuction(m uint8, c string, start, count uint32) ([]proto.AuctionData, error) {
	return []proto.AuctionData{{Time: "09:22:50", Price: 10, Matched: 120, Unmatched: 30, Flag: -1}, {Time: "09:20:00", Price: 9.5, Matched: 20, Unmatched: 5, Flag: 1}}, nil
}
func (f *sample) StockHistoryKLine(m uint8, c string, period uint16, start, end uint32, days int) ([]proto.HistoryKLineBar, error) {
	f.pages++
	d, _ := time.Parse("20060102", strconv.Itoa(int(start)))
	vol := uint64(1000)
	if f.invalid {
		vol = 10
	}
	return []proto.HistoryKLineBar{{DateTime: d.Add(10 * time.Hour), Close: 10, Low: 9, High: 11, Amount: 10000, Vol: vol}}, nil
}
func get(t *testing.T, g *gateway, url string, status int) obj {
	t.Helper()
	req := httptest.NewRequest("GET", url, nil)
	w := httptest.NewRecorder()
	g.ServeHTTP(w, req)
	if w.Code != status {
		t.Fatalf("http %d %s", w.Code, w.Body)
	}
	var doc obj
	if status == 200 {
		if e := json.Unmarshal(w.Body.Bytes(), &doc); e != nil {
			t.Fatal(e)
		}
	}
	return doc
}
func TestQuoteIdentityAndAuction(t *testing.T) {
	f := &sample{}
	g := &gateway{f, "", make(chan struct{}, 4)}
	doc := get(t, g, "/v1/overview?symbols=600000,000001&auction=1", 200)
	rows := doc["items"].([]any)
	a := rows[0].(obj)["auction"].([]any)
	if len(rows) != 2 || a[0].(obj)["Time"] != "09:20:00" || rows[1].(obj)["error"] != "quote_unavailable" || doc["server_day"] != float64(20260105) {
		t.Fatal(doc)
	}
	f.invalid = true
	get(t, g, "/v1/overview?symbols=600000", 502)
	get(t, g, "/v1/overview?symbols=BAD", 502)
}
func TestReadOnly(t *testing.T) {
	g := &gateway{&sample{}, "", make(chan struct{}, 4)}
	get(t, g, "/v1/indices", 200)
	get(t, g, "/orders", 404)
	w := httptest.NewRecorder()
	g.ServeHTTP(w, httptest.NewRequest("POST", "/v1/overview", nil))
	if w.Code != 405 {
		t.Fatal(w.Code)
	}
	g.token = "sample-token"
	get(t, g, "/v1/overview?symbols=600000", 401)
}
func TestDatesAndShareUnits(t *testing.T) {
	f := &sample{}
	g := &gateway{f, "", make(chan struct{}, 4)}
	url := "/v1/minutes?symbol=600000&start=2026-01-05&end=2026-01-12"
	d := get(t, g, url, 200)
	if f.pages != 2 || d["unit"] != "shares" || len(d["rows"].([]any)) != 2 {
		t.Fatal(d)
	}
	for _, row := range d["rows"].([]any) {
		if row.(obj)["is_closed"] != true || row.(obj)["status"] != "closed" {
			t.Fatal(row)
		}
	}
	f.invalid = true
	get(t, g, url, 502)
}

func TestMinuteReferenceAndTolerance(t *testing.T) {
	at := time.Date(2026, 12, 24, 10, 14, 1, 0, shanghai)
	ref, source := minuteReference(at.UTC(), 20261224, "10:13:59.000")
	if source != "quote" || !ref.Equal(at.Add(-2*time.Second)) {
		t.Fatal(ref, source)
	}
	for _, tc := range []struct {
		day   uint32
		clock string
	}{
		{20261223, "10:13:59"}, {20261224, "10:12:00"}, {20261224, "10:14:07"}, {20261224, "bad"},
	} {
		if r, s := minuteReference(at, tc.day, tc.clock); s != "gateway" || !r.Equal(at) {
			t.Fatal(tc, r, s)
		}
	}
	for _, sec := range []int{-60, 0, 1, 60, 61, 119, 120, 121} {
		if withinMinuteWindow(at, at.Add(time.Duration(sec)*time.Second)) != (sec <= 120) {
			t.Fatal(sec)
		}
	}
	for _, hour := range []int{9, 12, 15} {
		pause := time.Date(2026, 12, 24, hour, 29, 59, 0, shanghai)
		if withinMinuteWindow(pause, pause.Add(time.Second)) {
			t.Fatal(pause)
		}
	}
}

type currentSample struct{ *sample }

func (f currentSample) GetServerHeartbeat() (*proto.HeartBeatReply, error) {
	return &proto.HeartBeatReply{Date: dateNumber(time.Now().In(shanghai))}, nil
}

func (f currentSample) StockQuotesDetail(m []uint8, codes []string) ([]proto.SecurityQuote, error) {
	var quotes []proto.SecurityQuote
	for i, code := range codes {
		quotes = append(quotes, proto.SecurityQuote{Market: m[i], Code: code, Price: 10, PreClose: 9, ServerTime: time.Now().In(shanghai).Format(time.TimeOnly)})
	}
	return quotes, nil
}

func (f currentSample) StockHistoryKLine(m uint8, c string, period uint16, start, end uint32, days int) ([]proto.HistoryKLineBar, error) {
	if c == "600000" {
		return nil, errors.New("minutes unavailable")
	}
	now := time.Now().In(shanghai).Truncate(time.Minute)
	var rows []proto.HistoryKLineBar
	for _, delta := range []int{-4, -3, -2, -1, 0, 1, 2, 3} {
		ts := now.Add(time.Duration(delta) * time.Minute)
		if dateNumber(ts) == start {
			rows = append(rows, proto.HistoryKLineBar{DateTime: ts, Close: 10, Low: 9, High: 11, Vol: 100, Amount: 1000})
		}
	}
	return rows, nil
}

func TestLiveMinuteBatchIsOptionalAndIndependent(t *testing.T) {
	g := &gateway{currentSample{&sample{}}, "", make(chan struct{}, 4)}
	url := "/v1/overview?symbols=600988,600000"
	plain := get(t, g, url, 200)["items"].([]any)
	if _, present := plain[0].(obj)["minutes"]; present {
		t.Fatal("unexpected minute request")
	}
	live := get(t, g, url+"&minutes=1", 200)["items"].([]any)
	if live[1].(obj)["minute_error"] != "upstream_unavailable" || live[1].(obj)["price"] != float64(10) {
		t.Fatal(live[1])
	}
	doc := live[0].(obj)["minutes"].(obj)
	rows := doc["rows"].([]any)
	if doc["symbol"] != "600988" || len(rows) > 3 || len(rows) == 0 {
		t.Fatal(doc)
	}
	ref, err := time.Parse(time.RFC3339, doc["as_of"].(string))
	if err != nil {
		t.Fatal(err)
	}
	for _, row := range rows {
		b := row.(obj)
		end, err := time.ParseInLocation(time.DateTime, b["time"].(string), shanghai)
		if err != nil || b["is_closed"] != !end.After(ref) || end.Sub(ref) > 120*time.Second {
			t.Fatal(b)
		}
	}
}

type disconnected struct{ *sample }

func (f disconnected) Connect() (*proto.Hello1Reply, error) {
	return nil, errors.New("no connection to any candidate")
}

func TestHeartbeatDistinguishesLocalAndUpstream(t *testing.T) {
	g := &gateway{&sample{}, "", make(chan struct{}, 1)}
	if get(t, g, "/v1/heartbeat", 200)["server_day"] != float64(20260105) {
		t.Fatal("missing upstream date")
	}
	g.client = disconnected{&sample{}}
	get(t, g, "/health", 200)
	w := httptest.NewRecorder()
	g.ServeHTTP(w, httptest.NewRequest("GET", "/v1/heartbeat", nil))
	if w.Code != 502 || strings.TrimSpace(w.Body.String()) != "upstream_connect_failed" {
		t.Fatalf("status %d %s", w.Code, w.Body)
	}
}

func TestClosedSessionVWAPRequiresAllDueClosedMinutes(t *testing.T) {
	at := time.Date(2026, 12, 24, 9, 32, 35, 0, shanghai)
	rows := []obj{
		{"time": "2026-12-24 09:31:00", "volume": uint64(100), "amount": float64(1000), "is_closed": true},
		{"time": "2026-12-24 09:32:00", "volume": uint64(300), "amount": float64(3300), "is_closed": true},
		{"time": "2026-12-24 09:33:00", "volume": uint64(999), "amount": float64(99999), "is_closed": false},
	}
	metric := closedSessionVWAP(rows, at)
	if metric == nil || metric["price"] != 10.75 || metric["closed_minutes"] != 2 {
		t.Fatal(metric)
	}
	if closedSessionVWAP(rows[1:], at) != nil {
		t.Fatal("missing minute accepted")
	}
	rows[0]["is_closed"] = false
	if closedSessionVWAP(rows, at) != nil {
		t.Fatal("forming bar accepted as closed")
	}
	rows[0]["is_closed"] = true
	rows[0]["amount"] = float64(0)
	if closedSessionVWAP(rows, at) != nil {
		t.Fatal("invalid units accepted")
	}
}
