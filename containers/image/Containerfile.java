# The timer, which is the first process of every container. Built static with the
# fixed gcc image, so that it needs nothing from the language image.
FROM docker.io/library/gcc@sha256:60a0af4b79226d7cb062cc18dcb56f91b4385aace8f6d514f114c3f1af363ef1 AS timer
COPY timer/timer.c /src/
RUN gcc -std=c17 -O2 -static -s -Wall -Wextra -Werror -o /sandbox-timer /src/timer.c \
 && chmod 755 /sandbox-timer

# OpenJDK 25 on Debian 13, on the same base image as C++, fixed by digest.
FROM docker.io/library/gcc@sha256:60a0af4b79226d7cb062cc18dcb56f91b4385aace8f6d514f114c3f1af363ef1
COPY java/ /opt/build/
# Copied files keep the mode they have in your clone (private under umask 077), so set it.
# Debian packages come only from the dated snapshot, at the listed versions. The
# build fails if the set of added or changed packages differs from the list.
RUN chmod -R u=rw,go=r,a+X /opt/build \
 && rm -f /etc/apt/sources.list /etc/apt/sources.list.d/* \
 && cp /opt/build/snapshot.sources /etc/apt/sources.list.d/ \
 && dpkg-query -W -f='${Package}=${Version}\n' | LC_ALL=C sort > /tmp/before \
 && apt-get update \
 && apt-get install -y --no-install-recommends $(grep -v '^#' /opt/build/apt-packages.txt) \
 && dpkg-query -W -f='${Package}=${Version}\n' | LC_ALL=C sort > /tmp/after \
 && LC_ALL=C comm -13 /tmp/before /tmp/after > /opt/apt-added.txt \
 && chmod 644 /opt/apt-added.txt \
 && grep -v '^#' /opt/build/apt-packages.txt | LC_ALL=C sort | diff - /opt/apt-added.txt \
 && rm -rf /var/lib/apt/lists/* /tmp/before /tmp/after
ENV HOME=/tmp
COPY --from=timer /sandbox-timer /usr/local/bin/sandbox-timer
WORKDIR /work
