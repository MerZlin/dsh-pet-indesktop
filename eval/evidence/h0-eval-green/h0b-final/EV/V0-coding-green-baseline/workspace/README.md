# sensorpipe

Turns an ingest CSV of sensor readings into a per-window and per-sensor report.

    python run_tests.py                     # the project's own test suite
    python -m sensorpipe --data data/readings.csv

Standard library only. The data contract (CSV columns, window semantics, percentile
definition, report layout, exit codes) is `docs/FORMAT.md`; read it before changing
anything.
