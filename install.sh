#!/bin/bash
set -e
echo "Setting up WorkTime Tracker..."
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
chmod +x start_tracker.command
echo "✅ Setup complete! Double-click 'start_tracker.command' to launch."
