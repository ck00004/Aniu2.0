package main

import (
	"context"
	"errors"
	"math"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/bensema/gotdx/proto"
	"github.com/bensema/gotdx/types"
)

type minuteFeed struct {
	currentSample
	history    []proto.HistoryKLineBar
	historyErr error
	bars       []proto.SecurityBar
	offsets    []uint16
}

func (f *minuteFeed) StockHistoryKLine(_ uint8, _ string, _ uint16, start, end uint32, _ int) ([]proto.HistoryKLineBar, error) {
	var result []proto.HistoryKLineBar
	for _, bar := range f.history {
		if day := dateNumber(bar.DateTime); start <= day && day <= end {
			result = append(result, bar)
		}
	}
	return result, f.historyErr
}

func (f *minuteFeed) GetSecurityBars(period uint16, m uint8, code string, start, count uint16) (*proto.GetSecurityBarsReply, error) {
	if period != types.KLINE_TYPE_1MIN || m != types.MarketSH.Uint8() || code != "600988" {
		return nil, errors.New("unexpected request")
	}
	f.offsets = append(f.offsets, start)
	end := max(0, len(f.bars)-int(start))
	rows := f.bars[max(0, end-int(count)):end]
	return &proto.GetSecurityBarsReply{Count: uint16(len(rows)), List: rows}, nil
}

func securityBar(ts time.Time) proto.SecurityBar {
	return proto.SecurityBar{DateTime: ts, Open: 10, Low: 9, High: 11, Close: 10, Vol: 100400, Amount: 1004000}
}

func series(f *minuteFeed, from, to, ref time.Time) (obj, error) {
	g := &gateway{f, "", make(chan struct{}, 1)}
	return g.minuteSeries(context.Background(), types.MarketSH.Uint8(), "600988", from, to, ref, "quote")
}

func TestRecentMinutePagesAndClosure(t *testing.T) {
	today := time.Date(2026, 12, 24, 0, 0, 0, 0, shanghai)
	f := &minuteFeed{}
	for _, d := range []int{-6, -3, -2, -1, 0} {
		for _, start := range []int{570, 780} {
			for i := 1; i <= 120; i++ {
				if d == 0 && start+i > 863 {
					break
				}
				f.bars = append(f.bars, securityBar(today.AddDate(0, 0, d).Add(time.Duration(start+i)*time.Minute)))
			}
		}
	}
	doc, err := series(f, today.AddDate(0, 0, -5), today, today.Add(860*time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	rows := doc["rows"].([]obj)
	if doc["minute_path"] != "security_bars" || len(f.offsets) != 2 || f.offsets[0] != 0 || f.offsets[1] != 600 ||
		len(rows) != 922 || rows[0]["time"] != "2026-12-21 09:31:00" || rows[0]["volume"] != uint64(100400) ||
		rows[919]["is_closed"] != true || rows[920]["is_closed"] != false || rows[921]["status"] != "forming" || doc["quarantined"] != 1 {
		t.Fatal(len(rows), f.offsets, doc["quarantined"])
	}
}

func TestMinuteFallbackDoesNotReplaceHistory(t *testing.T) {
	d := time.Date(2026, 12, 24, 0, 0, 0, 0, shanghai)
	yesterday := d.AddDate(0, 0, -1)
	ref := d.Add(14 * time.Hour)
	before := proto.HistoryKLineBar{DateTime: yesterday.Add(10 * time.Hour), Close: 12, Low: 12, High: 12, Vol: 200, Amount: 2400}
	f := &minuteFeed{history: []proto.HistoryKLineBar{before}, bars: []proto.SecurityBar{securityBar(before.DateTime), securityBar(ref.Add(time.Minute))}}
	doc, err := series(f, yesterday, d, ref)
	if err != nil {
		t.Fatal(err)
	}
	rows := doc["rows"].([]obj)
	if doc["minute_path"] != "history+security_bars" || len(rows) != 2 || rows[0]["price"] != 12.0 || rows[1]["is_closed"] != false {
		t.Fatal(doc)
	}
	f.offsets = nil
	before.DateTime = ref
	f.history = append(f.history, before)
	doc, err = series(f, yesterday, d, ref)
	if err != nil || len(f.offsets) != 0 || doc["minute_path"] != "history" {
		t.Fatal(doc, err)
	}
	f.history[1].Close = 0
	if _, err = series(f, yesterday, d, ref); err == nil || len(f.offsets) != 0 {
		t.Fatal("invalid primary was replaced")
	}
	f.historyErr = context.DeadlineExceeded
	if _, err = series(f, yesterday, d, ref); err == nil || failureReason(err) != "upstream_timeout" || len(f.offsets) != 0 {
		t.Fatal(err)
	}
	f.history = nil
	f.historyErr = nil
	old := d.AddDate(0, 0, -9)
	if _, err = series(f, old, old, ref); err == nil || failureReason(err) != "no_bars" || len(f.offsets) != 0 {
		t.Fatal(err)
	}
}

func TestInvalidRecentBarsFailClosed(t *testing.T) {
	d := time.Date(2026, 12, 24, 0, 0, 0, 0, shanghai)
	ref := d.Add(14 * time.Hour)
	for name, change := range map[string]func(*proto.SecurityBar){
		"fractional shares": func(b *proto.SecurityBar) { b.Vol = 100.1 },
		"lots":              func(b *proto.SecurityBar) { b.Vol /= 100 },
		"negative":          func(b *proto.SecurityBar) { b.Vol = -1 },
		"not finite":        func(b *proto.SecurityBar) { b.Vol = math.NaN() },
		"bad amount":        func(b *proto.SecurityBar) { b.Amount = math.Inf(1) },
		"zero price":        func(b *proto.SecurityBar) { b.Close = 0 },
		"duplicate":         func(b *proto.SecurityBar) { b.DateTime = ref },
		"reverse":           func(b *proto.SecurityBar) { b.DateTime = ref.Add(-time.Minute) },
	} {
		t.Run(name, func(t *testing.T) {
			f := &minuteFeed{bars: []proto.SecurityBar{securityBar(ref), securityBar(ref.Add(time.Minute))}}
			change(&f.bars[1])
			if _, err := series(f, d, d, ref); err == nil || failureReason(err) != "invalid_data" {
				t.Fatal(err)
			}
		})
	}
}

func TestEmptyMinuteProtocolsKeepQuoteAndFailHistory(t *testing.T) {
	f := &minuteFeed{}
	g := &gateway{f, "", make(chan struct{}, 1)}
	if get(t, g, "/health", 200)["minute_capability"] != "history+security_bars" {
		t.Fatal("missing capability")
	}
	item := get(t, g, "/v1/overview?symbols=600988&minutes=1", 200)["items"].([]any)[0].(obj)
	if item["price"] != 10.0 || item["minute_error"] != "no_bars_both" || item["minutes"] != nil {
		t.Fatal(item)
	}
	date := time.Now().In(shanghai).Format(time.DateOnly)
	w := httptest.NewRecorder()
	g.ServeHTTP(w, httptest.NewRequest("GET", "/v1/minutes?symbol=600988&start="+date+"&end="+date, nil))
	if w.Code != 502 || strings.TrimSpace(w.Body.String()) != "no_bars_both" {
		t.Fatal(w.Code, w.Body)
	}
}
