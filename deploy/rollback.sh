#!/usr/bin/env bash
# Puts the old capture2/capture3 services back (their scripts are untouched).
sudo systemctl disable --now 'ethogrid@*' 2>/dev/null || true
sudo systemctl stop ethogrid@cam1 ethogrid@cam2 2>/dev/null || true
sudo systemctl disable ethogrid@cam1 ethogrid@cam2 2>/dev/null || true
sleep 5
sudo systemctl enable --now capture2 capture3
systemctl is-active capture2 capture3
