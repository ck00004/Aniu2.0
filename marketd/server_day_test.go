package main

import (
	"errors"
	"testing"

	"github.com/bensema/gotdx/proto"
)

type degradedDay struct {
	sample
	mode string
}

func (f *degradedDay) GetServerHeartbeat() (*proto.HeartBeatReply, error) {
	switch f.mode {
	case "heartbeat_failed":
		return nil, errors.New("must not leak private host")
	case "empty_heartbeat":
		return nil, nil
	case "invalid_heartbeat":
		return &proto.HeartBeatReply{}, nil
	default:
		return &proto.HeartBeatReply{Date: 20261228}, nil
	}
}
func TestServerDayEvidence(t *testing.T) {
	for _, url := range []string{"/v1/overview?symbols=600000", "/v1/indices"} {
		for _, mode := range []string{"heartbeat_failed", "empty_heartbeat", "invalid_heartbeat", "ok"} {
			t.Run(url+"/"+mode, func(t *testing.T) {
				g := &gateway{&degradedDay{mode: mode}, "", make(chan struct{}, 4)}
				doc := get(t, g, url, 200)
				if mode == "ok" {
					if doc["server_day"] != float64(20261228) || doc["day_error"] != nil {
						t.Fatal(doc)
					}
				} else if doc["day_error"] != mode || (doc["server_day"] != nil && doc["server_day"] != float64(0)) {
					t.Fatal(doc)
				}
			})
		}
	}
}
