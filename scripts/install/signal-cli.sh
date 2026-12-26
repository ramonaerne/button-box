#!/bin/sh
# Install the pinned signal-cli release for Signal boxes; setup.sh calls this
# helper only when /etc/messagebox/env sets MSGBOX_TRANSPORT=signal.
# Direct usage on the Pi: ./scripts/install/signal-cli.sh
set -eu

VERSION="0.14.10"
ARCHIVE="signal-cli-${VERSION}.tar.gz"
SHA256="706a57d9faae7525cf732936efdabf210146e3c83f9e8ae7e4e62f5946121c33"
# signal-cli ships its native crypto library for x86_64 only. This aarch64 build
# of the exact libsignal version signal-cli $VERSION requires comes from
# exquo/signal-libs-build (linked from the signal-cli wiki): a third-party
# binary, accepted only with this checksum.
LIBSIGNAL_VERSION="0.106.1"
LIBSIGNAL_ARCHIVE="libsignal_jni.so-v${LIBSIGNAL_VERSION}-aarch64-unknown-linux-gnu.tar.gz"
LIBSIGNAL_SHA256="993a8ff27d4320864f336fe891320bfc3ce39c513a957a3d81b3cd9e426d190e"
JAVA_PACKAGE="openjdk-25-jre-headless"
JAVA_HOME_DIR="/usr/lib/jvm/java-25-openjdk-arm64"
INSTALL_DIR="/opt/signal-cli-${VERSION}"
INSTALL_LINK="/opt/signal-cli"
INSTALL_PATH="/usr/local/bin/signal-cli"

case "$(uname -s):$(uname -m)" in
  Linux:aarch64) ;;
  *)
    echo "signal-cli installation requires Linux arm64." >&2
    exit 1
    ;;
esac

URL="https://github.com/AsamK/signal-cli/releases/download/v${VERSION}/${ARCHIVE}"
LIBSIGNAL_URL="https://github.com/exquo/signal-libs-build/releases/download/libsignal_v${LIBSIGNAL_VERSION}/${LIBSIGNAL_ARCHIVE}"

validate_binary() {
  version_output=$("$INSTALL_PATH" --version)
  if [ "$version_output" != "signal-cli $VERSION" ]; then
    echo "Unexpected signal-cli version: $version_output" >&2
    exit 1
  fi
}

if [ "${MSGBOX_SKIP_APT:-0}" != 1 ]; then
  sudo apt-get install -y --no-install-recommends "$JAVA_PACKAGE"
fi
if [ ! -x "$JAVA_HOME_DIR/bin/java" ]; then
  echo "Java 25 runtime is missing: $JAVA_HOME_DIR" >&2
  exit 1
fi

if [ -x "$INSTALL_PATH" ] && [ -f "$INSTALL_DIR/native/libsignal_jni.so" ] \
  && [ "$("$INSTALL_PATH" --version 2>/dev/null)" = "signal-cli $VERSION" ]; then
  "$INSTALL_PATH" --version
  exit 0
fi

# /tmp is a RAM tmpfs on trixie, too small on a 512 MB board for the ~120 MB archive.
TMP_DIR="$(mktemp -d -p /var/tmp)"
trap 'rm -rf "$TMP_DIR"' EXIT

curl -fL "$URL" -o "$TMP_DIR/$ARCHIVE"
printf '%s  %s\n' "$SHA256" "$TMP_DIR/$ARCHIVE" | sha256sum -c -
curl -fL "$LIBSIGNAL_URL" -o "$TMP_DIR/$LIBSIGNAL_ARCHIVE"
printf '%s  %s\n' "$LIBSIGNAL_SHA256" "$TMP_DIR/$LIBSIGNAL_ARCHIVE" | sha256sum -c -

mkdir "$TMP_DIR/release" "$TMP_DIR/native"
tar -xzf "$TMP_DIR/$ARCHIVE" -C "$TMP_DIR/release"
tar -xzf "$TMP_DIR/$LIBSIGNAL_ARCHIVE" -C "$TMP_DIR/native"
LIBRARY=$(find "$TMP_DIR/native" -type f -name libsignal_jni.so | head -n 1)
if [ -z "$LIBRARY" ] || [ ! -x "$TMP_DIR/release/signal-cli-${VERSION}/bin/signal-cli" ]; then
  echo "Downloaded signal-cli archives have an unexpected layout." >&2
  exit 1
fi

sudo rm -rf "$INSTALL_DIR"
sudo install -d -o root -g root -m 0755 "$INSTALL_DIR" "$INSTALL_DIR/native"
sudo cp -R "$TMP_DIR/release/signal-cli-${VERSION}/." "$INSTALL_DIR/"
sudo install -o root -g root -m 0644 "$LIBRARY" "$INSTALL_DIR/native/libsignal_jni.so"
sudo chown -R root:root "$INSTALL_DIR"
sudo ln -sfn "$INSTALL_DIR" "$INSTALL_LINK"

# A wrapper, so operators and the service both get Java 25 and the arm64 library.
cat >"$TMP_DIR/signal-cli" <<EOF
#!/bin/sh
JAVA_HOME=$JAVA_HOME_DIR
JAVA_OPTS="\${JAVA_OPTS:-} -Djava.library.path=$INSTALL_LINK/native"
export JAVA_HOME JAVA_OPTS
exec $INSTALL_LINK/bin/signal-cli "\$@"
EOF
sudo install -o root -g root -m 0755 "$TMP_DIR/signal-cli" "$INSTALL_PATH"
validate_binary
"$INSTALL_PATH" --version
