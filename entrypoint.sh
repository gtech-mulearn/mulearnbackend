#!/bin/bash
python manage.py collectstatic --noinput
# Refuses to start with SCHEMA_CHECK=enforce when an alter in schema/REQUIRED is missing (issue 0052).
python manage.py schema_check || exit 1
daphne -b 0.0.0.0 -p 8000 mulearnbackend.asgi:application