# SPDX-License-Identifier: AGPL-3.0-only
FROM alpine:3.24.2
RUN apk add --no-cache 'asterisk~22'
ENTRYPOINT ["/usr/sbin/asterisk", "-f", "-n", "-C", "/etc/asterisk/asterisk.conf"]
