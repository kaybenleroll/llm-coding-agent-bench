# The timer, which is the first process of every container. Built static with the
# fixed gcc image, so that it needs nothing from the language image.
FROM docker.io/library/gcc@sha256:60a0af4b79226d7cb062cc18dcb56f91b4385aace8f6d514f114c3f1af363ef1 AS timer
COPY timer/timer.c /src/
RUN gcc -std=c17 -O2 -static -s -Wall -Wextra -Werror -o /sandbox-timer /src/timer.c \
 && chmod 755 /sandbox-timer

# Go 1.27.4 on Debian 12. The base image is fixed by digest.
FROM docker.io/library/golang@sha256:4fa7c968ba93f1635670522dbb01a2c78150443e1385746924566079f36570ea
ENV GOPATH=/opt/gopath GOTOOLCHAIN=local CGO_ENABLED=0 GOCACHE=/tmp/gocache HOME=/tmp GOFLAGS=-mod=readonly
COPY go/ /opt/gomod/
# Copied files keep the mode they have in your clone (private under umask 077), so set it.
# Only this step uses the network. go.sum fixes the content of every module, and
# the build of libs.go (with the network off for Go) proves that nothing is missing.
RUN chmod -R u=rw,go=r,a+X /opt/gomod \
 && cd /opt/gomod && cp go.mod /opt/go.mod.orig && cp go.sum /opt/go.sum.orig \
 && GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org go mod download \
 && go mod verify \
 && cmp go.mod /opt/go.mod.orig && cmp go.sum /opt/go.sum.orig \
 && GOPROXY=off go build -p 2 ./ \
 && rm -rf /tmp/gocache /opt/go.mod.orig /opt/go.sum.orig \
 && chmod -R a+rX /opt/gopath
ENV GOPROXY=off GOSUMDB=off
COPY --from=timer /sandbox-timer /usr/local/bin/sandbox-timer
WORKDIR /work
