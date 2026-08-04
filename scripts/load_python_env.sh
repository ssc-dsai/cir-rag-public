#!/bin/sh

echo 'Creating Python virtual environment in .venv...'
python3 -m venv .venv

# Disable --user install which conflicts with virtualenv
export PIP_USER=false

echo 'Installing dependencies from "requirements.txt" into virtual environment (in quiet mode)...'
.venv/bin/python -m pip --quiet --disable-pip-version-check install -e src/backend
.venv/bin/python -m pip --quiet --disable-pip-version-check install -r requirements-dev.txt
