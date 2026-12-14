package main

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"

	"golang.org/x/net/dns/dnsmessage"
)

type testDoHTransport func(*http.Request) (*http.Response, error)

func (transport testDoHTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	return transport(req)
}

func dnsQuestion(t *testing.T) (dnsmessage.Message, []byte) {
	t.Helper()
	query := dnsmessage.Message{
		Header: dnsmessage.Header{ID: 9427, RecursionDesired: true},
		Questions: []dnsmessage.Question{{
			Name: dnsmessage.MustNewName("example.org."),
			Type: dnsmessage.TypeTXT, Class: dnsmessage.ClassINET,
		}},
	}
	wire, err := query.Pack()
	if err != nil {
		t.Fatal(err)
	}
	return query, wire
}

func testDoHAnswer(t *testing.T, status int, msg dnsmessage.Message) *http.Client {
	t.Helper()
	return &http.Client{Transport: testDoHTransport(func(req *http.Request) (*http.Response, error) {
		if req.URL.String() != dohURL || req.Method != http.MethodPost ||
			req.Header.Get("Content-Type") != dnsContentType {
			t.Fatalf("unexpected DoH request: %s %s", req.Method, req.URL)
		}
		wire, err := msg.Pack()
		if err != nil {
			t.Fatal(err)
		}
		return &http.Response{
			StatusCode: status,
			Header:     http.Header{"Content-Type": []string{dnsContentType}},
			Body:       io.NopCloser(strings.NewReader(string(wire))),
		}, nil
	})}
}

func TestDoHRejectsUnrelatedReplyAndTriesSecondary(t *testing.T) {
	query, wire := dnsQuestion(t)
	answer := query
	answer.Response = true
	wrong := answer
	wrong.ID++
	clients := []*http.Client{testDoHAnswer(t, http.StatusOK, wrong), testDoHAnswer(t, http.StatusOK, answer)}
	var received dnsmessage.Message
	if err := received.Unpack(resolveDoH(context.Background(), clients, wire, true)); err != nil {
		t.Fatal(err)
	}
	if received.ID != query.ID || !received.Response || received.RCode != dnsmessage.RCodeSuccess {
		t.Fatalf("unexpected answer: %v", received.Header)
	}
}

func TestDoHLargeResponseRequiresTCP(t *testing.T) {
	query, wire := dnsQuestion(t)
	answer := query
	answer.Response = true
	answer.Answers = []dnsmessage.Resource{{
		Header: dnsmessage.ResourceHeader{
			Name: query.Questions[0].Name, Type: dnsmessage.TypeTXT, Class: dnsmessage.ClassINET,
		},
		Body: &dnsmessage.TXTResource{TXT: []string{
			strings.Repeat("x", 250), strings.Repeat("y", 250), strings.Repeat("z", 250),
		}},
	}}
	clients := []*http.Client{testDoHAnswer(t, http.StatusOK, answer)}
	for _, udp := range []bool{true, false} {
		var received dnsmessage.Message
		if err := received.Unpack(resolveDoH(context.Background(), clients, wire, udp)); err != nil {
			t.Fatal(err)
		}
		if received.Truncated != udp || (len(received.Answers) == 1) == udp {
			t.Fatalf("unexpected truncation for UDP=%t: %v", udp, received.Header)
		}
	}
}

func TestDoHFailureReturnsDNSFailure(t *testing.T) {
	query, wire := dnsQuestion(t)
	clients := []*http.Client{testDoHAnswer(t, http.StatusBadGateway, query)}
	var received dnsmessage.Message
	if err := received.Unpack(resolveDoH(context.Background(), clients, wire, true)); err != nil {
		t.Fatal(err)
	}
	if received.ID != query.ID || received.RCode != dnsmessage.RCodeServerFailure {
		t.Fatalf("unexpected error reply: %v", received.Header)
	}
}
