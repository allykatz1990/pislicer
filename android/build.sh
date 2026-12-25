#!/bin/sh
# Builds android/app/build/outputs/apk/release/app-release.apk with Docker only.
# Signs with your key if android/keystore.properties exists, otherwise with a debug key.
set -e
cd "$(dirname "$0")"
docker build -q -t pislicer-android-builder -f builder.Dockerfile . >/dev/null
mkdir -p "${HOME}/.cache/pislicer-gradle"
docker run --rm -u "$(id -u):$(id -g)" -e GRADLE_USER_HOME=/gradle \
  -v "${HOME}/.cache/pislicer-gradle:/gradle" -v "$PWD:/src" \
  pislicer-android-builder gradle --no-daemon -q assembleRelease
ls -l app/build/outputs/apk/release/app-release.apk
