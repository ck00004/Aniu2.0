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
	f.invalid = true
	get(t, g, url, 502)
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
