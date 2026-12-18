package main

import (
	"crypto/tls"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestHTTPSProxyVerifiesCertificateBeforeConnect(t *testing.T) {
	proxy := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("CONNECT reached an untrusted proxy")
	}))
	defer proxy.Close()
	t.Setenv("HTTPS_PROXY", proxy.URL)
	_, err := dialWS("wss://fixture.invalid/", "", "", "")
	var verification *tls.CertificateVerificationError
	if !errors.As(err, &verification) {
		t.Fatalf("expected proxy certificate verification, got %v", err)
	}
}

func TestCredentialedHTTPProxyRefusedBeforeDial(t *testing.T) {
	t.Setenv("HTTPS_PROXY", "http://fixture:unused@127.0.0.1:0")
	_, err := dialWS("wss://fixture.invalid/", "", "", "")
	if err == nil || !strings.Contains(err.Error(), "credentials require HTTPS") {
		t.Fatalf("expected a local policy refusal, got %v", err)
	}
}
