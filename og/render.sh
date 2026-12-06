#!/usr/bin/env bash
# Renders og/og.html to public/og.png (1200x630) with agent-browser.
set -euo pipefail
cd "$(dirname "$0")/.."
AB="agent-browser --session og-render"
$AB open "file://$PWD/og/og.html"
$AB set viewport 1200 630 1
$AB wait --fn "document.fonts.status === 'loaded'"
$AB wait 500
$AB screenshot public/og.png
$AB close
