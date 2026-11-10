#!/bin/bash
cd "$(dirname "$0")"
export CHIRPSTACK_API_KEY="eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJhdWQiOiJjaGlycHN0YWNrIiwiaXNzIjoiY2hpcnBzdGFjayIsInN1YiI6Ijg1M2E0ZTFjLTY1OGEtNDRhNy04MGI4LWJhNjJhZGVhYzJkOCIsInR5cCI6ImtleSJ9.QBJ1ew9RY3syb-jHS2DbzEUXjLu6sHdoLnfulH4EFn8"
echo "Instalando dependencias..."
pip3 install -r requirements.txt -q
echo ""
echo "Iniciando Gateway Monitor en http://localhost:7070"
open "http://localhost:7070" 2>/dev/null &
python3 backend.py
