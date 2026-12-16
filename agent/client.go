package main

import (
	"bytes"
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"
)

const requestTimeoutSeconds = 10

// VpsNetworkError is a network-level failure (DNS, refused, timeout, TLS).
type VpsNetworkError struct {
	Message string
}

func (e *VpsNetworkError) Error() string { return e.Message }

// Credentials is the stored bearer token pair.
type Credentials struct {
	ServerID string
	Key      string
}

// VPSAPI is the subset of the VPS client used by the loop; tests can wrap it.
type VPSAPI interface {
	SetCredentials(*Credentials)
	Register(payload any) (int, map[string]any, error)
	Heartbeat(payload any) (int, map[string]any, error)
	PostEvents(payload any) (int, map[string]any, error)
	PostOrders(payload any) (int, map[string]any, error)
	PostAcks(payload any) (int, map[string]any, error)
	GetMarket() (int, map[string]any, error)
}

// VpsClient is a minimal JSON client for the VPS agent API.
type VpsClient struct {
	BaseURL     string
	CAFile      string
	Insecure    bool
	Credentials *Credentials
}

// NewVpsClient creates a client for baseURL.
func NewVpsClient(baseURL, caFile string, insecure bool) *VpsClient {
	return &VpsClient{
		BaseURL:  strings.TrimRight(baseURL, "/"),
		CAFile:   caFile,
		Insecure: insecure,
	}
}

func (c *VpsClient) SetCredentials(creds *Credentials) {
	c.Credentials = creds
}

func (c *VpsClient) httpClient() (*http.Client, error) {
	client := &http.Client{Timeout: requestTimeoutSeconds * time.Second}
	if !strings.HasPrefix(c.BaseURL, "https://") {
		return client, nil
	}
	if c.Insecure {
		transport := http.DefaultTransport.(*http.Transport).Clone()
		transport.TLSClientConfig = &tls.Config{InsecureSkipVerify: true}
		client.Transport = transport
		return client, nil
	}
	if c.CAFile == "" {
		return client, nil
	}
	pem, err := os.ReadFile(c.CAFile)
	if err != nil {
		return nil, &VpsNetworkError{Message: fmt.Sprintf("cannot load ca_file %s: %s", c.CAFile, err)}
	}
	pool, err := x509.SystemCertPool()
	if err != nil || pool == nil {
		pool = x509.NewCertPool()
	}
	if !pool.AppendCertsFromPEM(pem) {
		return nil, &VpsNetworkError{Message: fmt.Sprintf("cannot load ca_file %s: no certificates found", c.CAFile)}
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.TLSClientConfig = &tls.Config{RootCAs: pool}
	client.Transport = transport
	return client, nil
}

// Request returns (http_status, parsed_body). A non-nil error is a network
// failure (VpsNetworkError).
func (c *VpsClient) Request(method, path string, body any) (int, map[string]any, error) {
	url := c.BaseURL + path
	var reader io.Reader
	if body != nil {
		raw, err := marshalJSONNoEscape(body)
		if err != nil {
			return 0, nil, &VpsNetworkError{Message: fmt.Sprintf("%s %s: %s", method, path, err)}
		}
		reader = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		return 0, nil, &VpsNetworkError{Message: fmt.Sprintf("%s %s: %s", method, path, err)}
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", "CrossMarketAgent/1.0")
	if body != nil {
		req.Header.Set("Content-Type", "application/json; charset=utf-8")
	}
	if c.Credentials != nil {
		req.Header.Set("Authorization", "Bearer "+c.Credentials.Key)
	}
	client, err := c.httpClient()
	if err != nil {
		if netErr, ok := err.(*VpsNetworkError); ok {
			return 0, nil, netErr
		}
		return 0, nil, &VpsNetworkError{Message: fmt.Sprintf("%s %s: %s", method, path, err)}
	}
	resp, err := client.Do(req)
	if err != nil {
		return 0, nil, &VpsNetworkError{Message: fmt.Sprintf("%s %s: %s", method, path, err)}
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return 0, nil, &VpsNetworkError{Message: fmt.Sprintf("%s %s: %s", method, path, err)}
	}
	return resp.StatusCode, parseJSONBody(raw), nil
}

func (c *VpsClient) Register(payload any) (int, map[string]any, error) {
	return c.Request("POST", "/v1/register", payload)
}

func (c *VpsClient) Heartbeat(payload any) (int, map[string]any, error) {
	return c.Request("POST", "/v1/heartbeat", payload)
}

func (c *VpsClient) PostEvents(payload any) (int, map[string]any, error) {
	return c.Request("POST", "/v1/events", payload)
}

func (c *VpsClient) PostOrders(payload any) (int, map[string]any, error) {
	return c.Request("POST", "/v1/orders", payload)
}

func (c *VpsClient) PostAcks(payload any) (int, map[string]any, error) {
	return c.Request("POST", "/v1/acks", payload)
}

func (c *VpsClient) GetMarket() (int, map[string]any, error) {
	return c.Request("GET", "/v1/market", nil)
}
