package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"mime"
	"net"
	"net/http"
	"net/netip"
	"strings"
	"sync"
	"time"

	"github.com/amnezia-vpn/amneziawg-go/v3/tun"
	"github.com/amnezia-vpn/amneziawg-go/v3/tun/netstack"
	"golang.org/x/net/dns/dnsmessage"
)

const (
	dohSetting     = "coldwire_adguard_doh="
	dohURL         = "https://dns.adguard-dns.com/dns-query"
	dnsContentType = "application/dns-message"
	dnsMaxSize     = 65535
	dnsTimeout     = 2 * time.Second
)

type dohTunnel struct {
	tun.Device
	dnsTun  tun.Device
	address [4]byte
	udp     net.PacketConn
	tcp     net.Listener
	cancel  context.CancelFunc
	closed  chan struct{}
	mu      sync.Mutex
}

func coldwireDNSTunnel(device tun.Device, settings string) (tun.Device, string, error) {
	first, remaining, _ := strings.Cut(settings, "\n")
	address, enabled := strings.CutPrefix(first, dohSetting)
	if !enabled {
		return device, settings, nil
	}
	stub, err := netip.ParseAddr(address)
	if err != nil || !stub.Is4() {
		return nil, "", fmt.Errorf("invalid DoH stub address")
	}
	mtu, err := device.MTU()
	if err != nil {
		return nil, "", err
	}
	dnsTun, network, err := netstack.CreateNetTUN([]netip.Addr{stub}, nil, mtu)
	if err != nil {
		return nil, "", err
	}
	endpoint := netip.AddrPortFrom(stub, 53)
	udp, err := network.ListenUDPAddrPort(endpoint)
	if err != nil {
		dnsTun.Close()
		return nil, "", err
	}
	tcp, err := network.ListenTCPAddrPort(endpoint)
	if err != nil {
		udp.Close()
		dnsTun.Close()
		return nil, "", err
	}
	ctx, cancel := context.WithCancel(context.Background())
	d := &dohTunnel{
		Device: device, dnsTun: dnsTun, address: stub.As4(), udp: udp,
		tcp: tcp, cancel: cancel, closed: make(chan struct{}),
	}
	go d.writeDNSPackets()
	go d.serveDNS(ctx)
	return d, remaining, nil
}

func (d *dohTunnel) Read(bufs [][]byte, sizes []int, offset int) (int, error) {
	for {
		count, err := d.Device.Read(bufs, sizes, offset)
		kept := 0
		for i := 0; i < count; i++ {
			packet := bufs[i][offset : offset+sizes[i]]
			if len(packet) >= 20 && packet[0]>>4 == 4 && bytes.Equal(packet[16:20], d.address[:]) {
				d.mu.Lock()
				select {
				case <-d.closed:
				default:
					_, _ = d.dnsTun.Write([][]byte{bytes.Clone(packet)}, 0)
				}
				d.mu.Unlock()
				continue
			}
			if kept != i {
				copy(bufs[kept][offset:], packet)
				sizes[kept] = sizes[i]
			}
			kept++
		}
		if kept != 0 || err != nil {
			return kept, err
		}
	}
}

func (d *dohTunnel) writeDNSPackets() {
	const offset = 16
	buf := make([]byte, offset+dnsMaxSize)
	bufs := [][]byte{buf}
	sizes := make([]int, 1)
	for {
		if _, err := d.dnsTun.Read(bufs, sizes, offset); err != nil {
			return
		}
		_, _ = d.Device.Write([][]byte{buf[:offset+sizes[0]]}, offset)
	}
}

func (d *dohTunnel) Close() error {
	close(d.closed)
	d.cancel()
	err := d.Device.Close()
	d.udp.Close()
	d.tcp.Close()
	d.mu.Lock()
	defer d.mu.Unlock()
	return errors.Join(err, d.dnsTun.Close())
}

func adGuardClient(ip string) *http.Client {
	dialer := net.Dialer{Timeout: dnsTimeout}
	transport := &http.Transport{
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return dialer.DialContext(ctx, network, net.JoinHostPort(ip, "443"))
		},
		ForceAttemptHTTP2: true,
		IdleConnTimeout:   30 * time.Second,
	}
	return &http.Client{
		Transport: transport, Timeout: dnsTimeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

func (d *dohTunnel) serveDNS(ctx context.Context) {
	clients := []*http.Client{adGuardClient("94.140.14.14"), adGuardClient("94.140.15.15")}
	tcpSlots := make(chan struct{}, 16)
	udpSlots := make(chan struct{}, 32)
	go func() {
		for {
			conn, err := d.tcp.Accept()
			if err != nil {
				return
			}
			select {
			case tcpSlots <- struct{}{}:
				go func() {
					defer func() { <-tcpSlots }()
					serveDNSStream(ctx, conn, clients)
				}()
			default:
				conn.Close()
			}
		}
	}()
	buf := make([]byte, dnsMaxSize)
	for {
		count, from, err := d.udp.ReadFrom(buf)
		if err != nil {
			for _, client := range clients {
				client.CloseIdleConnections()
			}
			return
		}
		select {
		case udpSlots <- struct{}{}:
			go func(query []byte) {
				defer func() { <-udpSlots }()
				if response := resolveDoH(ctx, clients, query, true); len(response) > 0 {
					_, _ = d.udp.WriteTo(response, from)
				}
			}(bytes.Clone(buf[:count]))
		default:
		}
	}
}

func serveDNSStream(ctx context.Context, conn net.Conn, clients []*http.Client) {
	defer conn.Close()
	var size [2]byte
	for ctx.Err() == nil {
		_ = conn.SetDeadline(time.Now().Add(6 * time.Second))
		if _, err := io.ReadFull(conn, size[:]); err != nil {
			return
		}
		query := make([]byte, binary.BigEndian.Uint16(size[:]))
		if _, err := io.ReadFull(conn, query); err != nil {
			return
		}
		response := resolveDoH(ctx, clients, query, false)
		if len(response) == 0 {
			return
		}
		binary.BigEndian.PutUint16(size[:], uint16(len(response)))
		if _, err := conn.Write(append(size[:], response...)); err != nil {
			return
		}
	}
}

func resolveDoH(ctx context.Context, clients []*http.Client, wire []byte, udp bool) []byte {
	var query dnsmessage.Message
	if query.Unpack(wire) != nil || query.Response || query.OpCode != 0 || len(query.Questions) != 1 {
		return nil
	}
	responseHeader := dnsmessage.Header{
		ID: query.ID, Response: true, RecursionDesired: query.RecursionDesired,
		RecursionAvailable: true, RCode: dnsmessage.RCodeServerFailure,
	}
	for _, client := range clients {
		answer, err := exchangeDoH(ctx, client, wire, query)
		if err != nil {
			continue
		}
		if !udp || len(answer) <= dnsUDPLimit(query) {
			return answer
		}
		responseHeader.RCode = dnsmessage.RCodeSuccess
		responseHeader.Truncated = true
		break
	}
	response := dnsmessage.Message{Header: responseHeader, Questions: query.Questions}
	packed, _ := response.Pack()
	return packed
}

func dnsUDPLimit(query dnsmessage.Message) int {
	for _, record := range query.Additionals {
		if record.Header.Type == dnsmessage.TypeOPT {
			return max(512, min(int(record.Header.Class), 1232))
		}
	}
	return 512
}

func exchangeDoH(ctx context.Context, client *http.Client, wire []byte, query dnsmessage.Message) ([]byte, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, dohURL, bytes.NewReader(wire))
	if err != nil {
		return nil, err
	}
	request.Header.Set("Accept", dnsContentType)
	request.Header.Set("Content-Type", dnsContentType)
	result, err := client.Do(request)
	if err != nil {
		return nil, err
	}
	defer result.Body.Close()
	contentType, _, _ := mime.ParseMediaType(result.Header.Get("Content-Type"))
	if result.StatusCode != http.StatusOK || contentType != dnsContentType {
		return nil, fmt.Errorf("invalid DoH response")
	}
	data, err := io.ReadAll(io.LimitReader(result.Body, dnsMaxSize+1))
	if err != nil {
		return nil, err
	}
	var response dnsmessage.Message
	if len(data) > dnsMaxSize || response.Unpack(data) != nil || response.ID != query.ID ||
		!response.Response || response.OpCode != query.OpCode || len(response.Questions) != 1 {
		return nil, fmt.Errorf("invalid DoH DNS message")
	}
	q, a := query.Questions[0], response.Questions[0]
	if q.Type != a.Type || q.Class != a.Class || !strings.EqualFold(q.Name.String(), a.Name.String()) {
		return nil, fmt.Errorf("DoH response question mismatch")
	}
	return data, nil
}
