---
title: Expired TLS certificate
services: [gateway, api]
tags: [tls, certificate, expiry]
owner: platform
last_reviewed: 2026-11-01
---
# Expired TLS certificate
## Confirm
Check whether the certificate expired using the served certificate chain and expiry date. Compare the hostname and certificate serial with the expected secret.
## Mitigate
Renew the certificate through the approved issuer and update the gateway secret. Verify the full chain and a fresh TLS handshake from outside the cluster.
