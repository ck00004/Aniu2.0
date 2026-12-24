package main

import (
	"context"
	"errors"
	"fmt"
	"math"

	"github.com/bensema/gotdx/proto"
	"github.com/bensema/gotdx/types"
)

const minuteCapability = "history+security_bars"

var errNoBarsBoth = errors.New("no bars in history or security bars")

// recentMinutes reads unadjusted, native one-minute bars by offset. The date
// query already connected this client. GetSecurityBars (unlike StockKLine)
// doesn't synthesize an opening bar. gotdx removes its extra previous-close row.
func (g *gateway) recentMinutes(ctx context.Context, market uint8, code string, start, end, today uint32) ([]proto.HistoryKLineBar, error) {
	const maxPages = 4 // covers at most eight calendar days, even at 240 bars/day
	size := uint16(600)
	if start == today {
		size = 240
	}
	var rows []proto.HistoryKLineBar
	for page := uint16(0); page < maxPages; page++ {
		if ctx.Err() != nil || !g.acquire(ctx) {
			return nil, ctx.Err()
		}
		reply, err := g.client.GetSecurityBars(types.KLINE_TYPE_1MIN, market, code, page*size, size)
		g.release()
		if err != nil {
			return nil, fmt.Errorf("security bars: %w", err)
		}
		if reply == nil || int(reply.Count) != len(reply.List) || reply.Count > size {
			return nil, errors.New("invalid bar")
		}
		if reply.Count == 0 {
			break
		}
		// Offset pages run newest to oldest, each page in ascending order.
		// Reject an overlap or a reversal instead of sorting it away.
		batch := make([]proto.HistoryKLineBar, 0, reply.Count)
		for i, r := range reply.List {
			day := dateNumber(r.DateTime)
			if day > today || (i > 0 && !r.DateTime.After(reply.List[i-1].DateTime)) {
				return nil, errors.New("invalid bar")
			}
			if day < start || day > end {
				continue
			}
			if r.Vol < 0 || r.Vol > 1e12 || math.Trunc(r.Vol) != r.Vol ||
				!price(r.Open) || !price(r.Low) || !price(r.High) ||
				r.Open < r.Low || r.Open > r.High || r.Close < r.Low || r.Close > r.High ||
				(r.Vol == 0) != (r.Amount == 0) {
				return nil, errors.New("invalid bar")
			}
			batch = append(batch, proto.HistoryKLineBar{
				DateTime: r.DateTime, Open: r.Open, High: r.High, Low: r.Low, Close: r.Close,
				Vol: uint64(r.Vol), Amount: r.Amount,
			})
		}
		rows = append(batch, rows...)
		first := reply.List[0].DateTime
		if start == today || reply.Count < size || dateNumber(first) < start ||
			(dateNumber(first) == start && first.Hour()*100+first.Minute() <= 931) {
			break
		}
		if page == maxPages-1 {
			return nil, errors.New("unavailable or truncated")
		}
	}
	return rows, nil
}
